"""Stage and switch Linux systemd releases while retaining both team databases."""

import argparse
import json
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
from contextlib import contextmanager
from http.client import HTTPConnection, HTTPException
from pathlib import Path
from sqlite3 import Error as DatabaseError
from tempfile import TemporaryDirectory
from time import monotonic, sleep, time
from uuid import uuid4
from zipfile import BadZipFile

from .maintenance import backup_database, restore_database, verify_snapshot
from .release_archive import DATA_CONTRACT, MANIFEST, VERSION, digest, normalize_architecture, read_package

UNIT = "opsdesk.service"
SHA256 = re.compile(r"[a-fA-F0-9]{64}")
SLOT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}--[a-f0-9]{12}")
BACKUP_ID = re.compile(r"[a-f0-9]{32}")
READY_MARKER = ".opsdesk-release.json"
STAGING_MARKER = ".opsdesk-stage-in-progress.json"
DATABASES = {"events": ("incidents.sqlite3", "TRIAGE_DB"),
             "enrollments": ("enrollments.sqlite3", "TRIAGE_CATALOG_ENROLLMENTS")}


def root_owned_directory(path):
    if path.is_symlink() or not path.is_dir():
        return False
    metadata = path.stat()
    return metadata.st_uid == 0 and not metadata.st_mode & 0o022


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def replace_json(path, payload):
    temporary = path.with_name("." + uuid4().hex)
    try:
        with os.fdopen(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        sync_directory(path.parent)
    finally:
        temporary.unlink(missing_ok=True)


def systemctl(*args, timeout=75):
    result = subprocess.run(["systemctl", *args, UNIT], capture_output=True, text=True, timeout=timeout)
    if result.returncode:
        raise RuntimeError(f"{UNIT} 的 {args[0]} 操作失败。请查看 systemctl status {UNIT} 和系统日志。")
    return result.stdout


def service_state(*, timeout=75):
    output = systemctl("show", "--property=LoadState,ActiveState,SubState,MainPID,UnitFileState,Result,NRestarts", timeout=timeout)
    return dict(line.split("=", 1) for line in output.splitlines() if "=" in line)


def check_database_paths(state, environment):
    for filename, name in DATABASES.values():
        expected = state / filename
        value = environment.get(name)
        if not value:
            raise ValueError(f"服务缺少持久化路径。{name}")
        actual = Path(value)
        if expected.is_symlink() or not actual.is_absolute() or actual.resolve() != expected.resolve():
            raise ValueError(f"服务 {name} 与部署指定的持久化目录不一致。")


def check_service_config(state):
    from .oidc import https_url
    from .pilot import base_catalog

    check_database_paths(state, os.environ)
    if not state.is_dir() or not os.access(state, os.W_OK | os.X_OK):
        raise ValueError("服务账号无法写入持久化目录。")
    for filename, _ in DATABASES.values():
        file = state / filename
        if file.exists() and (not file.is_file() or not os.access(file, os.R_OK | os.W_OK)):
            raise ValueError(f"服务账号无法读写数据库。{filename}")
    try:
        catalog = base_catalog()
    except (OSError, ValueError) as error:
        raise ValueError("团队目录无法读取或格式有误，请核对 TRIAGE_CATALOG 指向的 JSON 和访问权限。") from error
    if not catalog:
        raise ValueError("团队服务缺少有效的服务目录。")
    if not https_url(os.getenv("TRIAGE_OIDC_ISSUER", "").strip(), issuer=True) or not os.getenv("TRIAGE_OIDC_AUDIENCE", "").strip():
        raise ValueError("团队服务需要有效的 HTTPS 身份发行方和 API Audience。")


class Deployment:
    def __init__(self, root, state, port):
        self.root = root.resolve()
        self.state = state.resolve()
        self.port = port
        self.slots = self.root / "releases"
        self.journal = self.root / "activation.json"

    @contextmanager
    def locked(self):
        import fcntl

        self.root.mkdir(parents=True, exist_ok=True)
        if not root_owned_directory(self.root):
            raise ValueError("部署目录须由 root 持有，且组和其他用户无写权限。")
        fd = os.open(self.root / ".deploy.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "r+") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise ValueError("已有另一个 OpsDesk 部署操作在运行。") from error
            yield lock.fileno()

    @contextmanager
    def inspect_lock(self):
        import fcntl

        if self.root.exists() and not root_owned_directory(self.root):
            raise ValueError("部署目录须由 root 持有，且组和其他用户无写权限。")
        try:
            fd = os.open(self.root / ".deploy.lock", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            yield False
            return
        with os.fdopen(fd, "rb") as lock:
            if not stat.S_ISREG(os.fstat(lock.fileno()).st_mode):
                raise ValueError("部署锁必须是普通文件。")
            try:
                fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
                running = False
            except BlockingIOError:
                running = True
            yield running

    def current_record(self):
        return json.loads(self.journal.read_text(encoding="utf-8")) if self.journal.is_file() else None

    def link(self, name):
        path = self.root / name
        if not path.is_symlink():
            if path.exists():
                raise ValueError(f"{path} 已存在并且不是受管理的发布链接。")
            return None
        target = path.resolve(strict=True)
        if target.parent != self.slots or not SLOT.fullmatch(target.name):
            raise ValueError(f"{path} 指向受管理发布目录之外。")
        return target.name

    def set_link(self, name, value):
        self.link(name)
        path = self.root / name
        if value is None:
            path.unlink(missing_ok=True)
        else:
            if not SLOT.fullmatch(value) or not (self.slots / value).is_dir():
                raise ValueError("发布槽位不存在。")
            temporary = self.root / ("." + uuid4().hex)
            try:
                temporary.symlink_to(Path("releases") / value, target_is_directory=True)
                os.replace(temporary, path)
            finally:
                temporary.unlink(missing_ok=True)
        sync_directory(self.root)

    def release(self, slot, *, check_files=False, expected_package=None, staged_marker=None):
        if not SLOT.fullmatch(slot):
            raise ValueError("发布槽位格式有误，请使用 stage 返回的槽位。")
        path = self.slots / slot
        if path.is_symlink() or path.resolve().parent != self.slots:
            raise ValueError("发布槽位须位于受管理的目录。")
        marker = staged_marker if staged_marker is not None else json.loads((path / READY_MARKER).read_text(encoding="utf-8"))
        manifest = path / MANIFEST
        if expected_package and marker.get("package_sha256") != expected_package:
            raise ValueError("同名暂存槽位属于另一发布包。")
        if digest(manifest) != marker.get("manifest_sha256"):
            raise ValueError("发布清单暂存后发生变化，请重新暂存。")
        data = json.loads(manifest.read_text(encoding="utf-8"))
        if data.get("data_contract") != DATA_CONTRACT:
            raise ValueError("发布版本的事件存储协议与当前部署工具不兼容。")
        if not (path / ".venv/bin/python").is_file():
            raise ValueError("发布槽位缺少已准备的 Python 环境。")
        if check_files:
            for name, expected in data["files"].items():
                file = path / name
                if file.is_symlink() or not file.resolve().is_relative_to(path) or digest(file) != expected:
                    raise ValueError(f"暂存文件已变化，请重新暂存。{name}")
        return data

    def stage(self, package, expected, lock_fd):
        if not SHA256.fullmatch(expected):
            raise ValueError("请提供 64 位 SHA-256。")
        if not package.is_file():
            raise ValueError("请选择普通的发布包文件。")
        with TemporaryDirectory(prefix=".staging-", dir=self.root) as staging:
            verified = Path(staging) / "release.zip"
            shutil.copyfile(package, verified)
            return self.stage_verified(verified, expected.lower(), lock_fd)

    def stage_verified(self, package, expected, lock_fd):
        if digest(package) != expected:
            raise ValueError("发布包与指定 SHA-256 不符。")
        manifest = read_package(package)
        version = manifest.get("version", "")
        runtime = manifest.get("runtime")
        if not VERSION.fullmatch(version) or not isinstance(runtime, list) or runtime[:1] != ["linux"]:
            raise ValueError("请选择有效的 Linux 发布包。")
        if manifest.get("architecture") != normalize_architecture(platform.machine()):
            raise ValueError("发布包架构与当前 Linux 主机不符，或发布包未声明目标架构。")
        if manifest.get("data_contract") != DATA_CONTRACT:
            raise ValueError("发布包未声明兼容的事件存储协议。请使用支持受管理切换的版本。")
        if "start.sh" not in manifest["files"] or "triage/release_bootstrap.py" not in manifest["files"]:
            raise ValueError("发布包缺少 Linux 启动文件。")
        slot = version + "--" + expected[:12]
        self.slots.mkdir(exist_ok=True)
        if not root_owned_directory(self.slots):
            raise ValueError("发布槽位目录须由 root 持有，且组和其他用户无写权限。")
        target = self.slots / slot
        if target.is_symlink():
            raise ValueError("发布槽位须为受管理的普通目录。")
        retried = False
        if target.exists():
            if not root_owned_directory(target):
                raise ValueError("发布槽位须由 root 持有，且组和其他用户无写权限。")
            if (target / READY_MARKER).is_file():
                self.release(slot, check_files=True, expected_package=expected)
                return {"status": "staged", "slot": slot, "version": version}
            self.discard_incomplete_slot(slot, expected)
            retried = True
        with TemporaryDirectory(prefix=".prepare-", dir=self.slots) as reservation:
            seed = Path(reservation) / "slot"
            seed.mkdir(mode=0o755)
            replace_json(seed / STAGING_MARKER, {"package_sha256": expected})
            seed.rename(target)
            sync_directory(self.slots)
        read_package(package, target)
        environment = {key: val for key, val in os.environ.items() if not key.startswith(("TRIAGE_", "PYTHON"))}
        # Keep the deployment lock held while the setup process survives an interrupted CLI.
        subprocess.run(["sh", "./start.sh", "setup"], cwd=target, env=environment, check=True, timeout=900,
                       pass_fds=(lock_fd,))
        marker = {"manifest_sha256": digest(target / MANIFEST), "package_sha256": expected}
        self.release(slot, check_files=True, staged_marker=marker)
        replace_json(target / READY_MARKER, marker)
        (target / STAGING_MARKER).unlink()
        return {"status": "staged", "slot": slot, "version": version, "recreated_incomplete": retried}

    def discard_incomplete_slot(self, slot, expected):
        target = self.slots / slot
        checkpoint = target / STAGING_MARKER
        if (not SLOT.fullmatch(slot) or not root_owned_directory(target) or target.resolve().parent != self.slots
                or checkpoint.is_symlink() or not checkpoint.is_file()
                or json.loads(checkpoint.read_text(encoding="utf-8")) != {"package_sha256": expected}):
            raise ValueError("发现来源未确认的暂存目录，请由管理员核对该槽位后再继续。")
        if (target / READY_MARKER).exists() or slot in (self.link("current"), self.link("previous")):
            raise ValueError("槽位已就绪或被当前版本引用，无法重新暂存。")
        pending = self.current_record() or {}
        if pending.get("phase") not in (None, "committed", "recovered") and slot in (
                pending.get("from"), pending.get("to"), pending.get("previous")):
            raise ValueError("槽位有未完成的切换记录，请先执行 recover。")
        shutil.rmtree(target)
        sync_directory(self.slots)

    def check_pid(self, process, slot, *, check_databases=True):
        process_path = Path("/proc") / str(int(process))
        path = self.slots / slot
        if (process_path / "cwd").resolve(strict=True) != path:
            raise ValueError("systemd 运行目录与活动发布槽位不一致。")
        if not check_databases:
            return
        keys = {name.encode(): name for _, name in DATABASES.values()}
        values = {}
        for field in (process_path / "environ").read_bytes().split(b"\0"):
            name, separator, value = field.partition(b"=")
            if separator and name in keys:
                values[keys[name]] = os.fsdecode(value)
        check_database_paths(self.state, values)

    def read_health(self):
        for endpoint in ("/readyz", "/healthz"):
            connection = HTTPConnection("127.0.0.1", self.port, timeout=2)
            try:
                connection.request("GET", endpoint)
                response = connection.getresponse()
                if endpoint == "/readyz" and response.status == 404:
                    continue
                body = json.loads(response.read(65536))
            except (OSError, HTTPException):
                return {"status": "unreachable"}
            except ValueError:
                return {"status": "invalid_response"}
            finally:
                connection.close()
            return self.describe_health(endpoint, response.status, body)

    @staticmethod
    def describe_health(endpoint, http_status, body):
        if isinstance(body, dict):
            result = {"probe": endpoint}
            queue = body.get("queue")
            if queue in ("starting", "idle", "dispatching", "busy", "stalled", "claim_failed", "not_running"):
                result["queue"] = queue
            if http_status == 503 and body.get("status") == "not_ready":
                check = body.get("check")
                return {**result, "status": "not_ready", "check": check if check in (
                    "frontend", "database", "catalog", "release", "worker") else None}
            version, mode, schema = (body.get(key) for key in ("release", "mode", "schema"))
            if (http_status == 200 and body.get("status") == "ready" and isinstance(version, str)
                    and VERSION.fullmatch(version) and mode in ("team", "local") and type(schema) is int):
                return {**result, "status": "ready", "release": version, "mode": mode, "schema": schema}
        return {"status": "invalid_response", "http_status": http_status}

    def status(self):
        current, previous = self.link("current"), self.link("previous")
        activation = self.current_record()
        try:
            service = service_state(timeout=5)
        except (OSError, RuntimeError, subprocess.SubprocessError):
            service = None
        unit = service or {}
        unit_file_state = unit.get("UnitFileState") or None
        pending = bool(activation and activation.get("phase") not in ("committed", "recovered"))
        report = {"current": current, "previous": previous, "activation": activation, "service": unit,
                  "activation_pending": pending, "boot": {"state": unit_file_state, "enabled": unit_file_state == "enabled"},
                  "expected_release": None}
        if not current:
            return {**report, "readiness": {"status": "no_active_release"}}
        try:
            manifest = self.release(current)
            report["expected_release"] = manifest["version"]
        except (OSError, ValueError, KeyError):
            return {**report, "readiness": {"status": "release_invalid"}}
        if service is None:
            return {**report, "readiness": {"status": "service_status_unavailable"}}
        if service.get("ActiveState") != "active" or not int(service.get("MainPID", 0)):
            return {**report, "readiness": {"status": "service_inactive"}}
        try:
            self.check_pid(service["MainPID"], current)
        except OSError:
            return {**report, "readiness": {"status": "process_unavailable"}}
        except ValueError as error:
            return {**report, "readiness": {"status": "process_configuration_mismatch", "detail": str(error)}}
        health = self.read_health()
        if health["status"] == "ready":
            if health["release"] != report["expected_release"]:
                health["status"] = "release_mismatch"
            elif health["mode"] != "team":
                health["status"] = "mode_mismatch"
            elif manifest.get("readiness_endpoint") and health.get("probe") != manifest["readiness_endpoint"]:
                health["status"] = "readiness_probe_mismatch"
            elif pending:
                health["status"] = "activation_incomplete"
        return {**report, "readiness": health}

    def inspect_status(self):
        with self.inspect_lock() as running:
            report = self.status()
            report["deployment_operation_running"] = running
            if running:
                report["observed_readiness"] = report["readiness"]
                report["readiness"] = {"status": "deployment_in_progress"}
                report["next_action"] = "wait_for_operation"
            elif report["activation_pending"]:
                report["next_action"] = "recover"
            return report

    def backup_inventory(self, limit):
        root = self.root / "backups"
        with self.inspect_lock() as running:
            items = []
            if os.path.lexists(root):
                if not root_owned_directory(root):
                    raise ValueError("备份目录须由 root 持有，且组和其他用户无写权限。")
                for directory in root.iterdir():
                    try:
                        if BACKUP_ID.fullmatch(directory.name) and root_owned_directory(directory):
                            items.append(inspect_backup_directory(directory))
                    except FileNotFoundError:
                        continue
        items.sort(key=lambda item: (item["created"] or item["directory_modified_at"], item["id"]), reverse=True)
        return {"operation_running": running, "total": len(items), "items": items[:limit]}

    def wait_ready(self, slot, version):
        deadline = monotonic() + 45
        readiness_endpoint = self.release(slot).get("readiness_endpoint")
        while monotonic() < deadline:
            health = self.read_health()
            if (health["status"] == "ready" and health["release"] == version
                    and (not readiness_endpoint or health.get("probe") == readiness_endpoint)):
                if health["mode"] != "team":
                    raise RuntimeError("健康检查显示服务未加载团队目录。")
                status = service_state()
                if status.get("ActiveState") == "active" and int(status.get("MainPID", 0)):
                    self.check_pid(status["MainPID"], slot)
                    return
            sleep(0.5)
        raise RuntimeError(f"未在规定时间内确认 {version} 已加载团队目录并就绪。")

    def capture(self, record):
        directory = self.root / "backups" / record["id"]
        directory.mkdir(parents=True, mode=0o700, exist_ok=True)
        copies = {}
        for kind, (file, _) in DATABASES.items():
            source = self.state / file
            if source.is_file():
                if source.is_symlink():
                    raise ValueError(f"{file} 应为持久化目录中的普通文件。")
                report = backup_database(source, directory / file, kind=kind)
                copies[kind] = {"file": file, "sha256": report["sha256"], "rows": report["rows"]}
            elif source.exists():
                raise ValueError(f"数据库路径无效。{file}")
        replace_json(directory / "backup.json", {"created": time(), "activation": record["id"],
                                                 "operation": record.get("operation", "switch"),
                                                 "from": record["from"], "to": record["to"], "data_contract": DATA_CONTRACT,
                                                 "absent_databases": sorted(DATABASES.keys() - copies.keys()), "databases": copies})
        return directory

    def recover(self):
        record = self.current_record()
        if not record or record.get("phase") in ("committed", "recovered"):
            return {"status": "no_pending_activation"}
        previous = record["from"]
        current = self.link("current")
        if current not in (previous, record["to"]):
            raise ValueError("当前槽位已被其他操作改动，请核对切换记录。")
        original = self.release(previous) if previous else None
        status = service_state()
        if int(status.get("MainPID", 0)):
            if not current:
                raise ValueError("服务运行在受管理的发布槽位之外。")
            self.check_pid(status["MainPID"], current, check_databases=False)
        if (record["phase"] in ("prepared", "backup_captured") and current == previous and record["was_active"]
                and status.get("ActiveState") == "active"):
            self.wait_ready(previous, original["version"])
            replace_json(self.journal, {**record, "phase": "recovered"})
            return {"status": "recovered", "slot": previous}
        systemctl("stop")
        self.set_link("current", previous)
        self.set_link("previous", record["previous"])
        if record["was_active"]:
            systemctl("start")
            self.wait_ready(previous, original["version"])
        replace_json(self.journal, {**record, "phase": "recovered"})
        return {"status": "recovered", "slot": previous}

    def require_no_pending_activation(self):
        pending = self.current_record()
        if pending and pending.get("phase") not in ("committed", "recovered"):
            raise ValueError("发现上次未完成的部署或备份操作。先执行 recover 恢复服务。")

    def managed_service_active(self, current):
        status = service_state()
        if status.get("LoadState") != "loaded" or status.get("ActiveState") not in ("active", "inactive", "failed"):
            raise ValueError(f"请先安装 {UNIT}，并等待现有服务状态稳定。")
        active = status.get("ActiveState") == "active"
        if active:
            if not current or not int(status.get("MainPID", 0)):
                raise ValueError("当前运行的服务缺少可识别的受管理发布槽位。")
            self.check_pid(status["MainPID"], current)
        return active

    def backup(self):
        self.require_no_pending_activation()
        current = self.link("current")
        if not current:
            raise ValueError("尚无已激活的 OpsDesk 版本。")
        version = self.release(current, check_files=True)["version"]
        active = self.managed_service_active(current)
        if not (self.state / DATABASES["events"][0]).is_file():
            raise ValueError("未找到可备份的事件数据库。")
        record = {"id": uuid4().hex, "operation": "backup", "from": current, "to": current,
                  "previous": self.link("previous"), "was_active": active, "phase": "prepared", "started_at": time()}
        replace_json(self.journal, record)
        try:
            systemctl("stop")
            receipt = self.capture(record) / "backup.json"
            record.update(phase="backup_captured", backup=str(receipt))
            replace_json(self.journal, record)
            if active:
                systemctl("start")
                self.wait_ready(current, version)
            replace_json(self.journal, {**record, "phase": "committed"})
        except (OSError, RuntimeError, ValueError, DatabaseError, subprocess.SubprocessError) as error:
            try:
                self.recover()
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
                raise RuntimeError("备份中断，服务恢复检查失败。运行 recover 继续排查。") from error
            raise RuntimeError(f"备份操作未完成，已恢复备份前的服务状态。{error}") from error
        return {"status": "backed_up", "slot": current, "backup": str(receipt), "service_restarted": active}

    def switch(self, slot):
        self.require_no_pending_activation()
        target = self.release(slot, check_files=True)
        current = self.link("current")
        if current == slot:
            raise ValueError("目标版本已是活动版本。")
        if current:
            self.release(current, check_files=True)
        active = self.managed_service_active(current)
        record = {"id": uuid4().hex, "from": current, "to": slot, "previous": self.link("previous"),
                  "was_active": active, "phase": "prepared", "started_at": time()}
        replace_json(self.journal, record)
        try:
            systemctl("stop")
            directory = self.capture(record)
            record.update(phase="switching", backup=str(directory / "backup.json"))
            replace_json(self.journal, record)
            self.set_link("current", slot)
            systemctl("start")
            self.wait_ready(slot, target["version"])
            self.set_link("previous", current)
            replace_json(self.journal, {**record, "phase": "committed"})
        except (OSError, RuntimeError, ValueError, DatabaseError, subprocess.SubprocessError) as error:
            try:
                self.recover()
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
                raise RuntimeError("切换失败，旧版也未通过恢复检查。切换记录已保留，可运行 recover 继续排查。") from error
            raise RuntimeError(f"切换失败，已恢复切换前的槽位。{error}") from error
        return {"status": "activated", "version": target["version"], "slot": slot, "previous": current,
                "backup": record["backup"]}


def read_backup_receipt(receipt):
    receipt = receipt.resolve(strict=True)
    document = json.loads(receipt.read_text(encoding="utf-8"))
    entries = document.get("databases") if isinstance(document, dict) else None
    if not isinstance(entries, dict) or entries.keys() - DATABASES.keys():
        raise ValueError("备份清单中的数据库条目无效。")
    contract = document.get("data_contract")
    if contract is not None and contract != DATA_CONTRACT:
        raise ValueError("备份使用不同的事件存储协议，请用匹配版本的部署工具核对。")
    absent = document.get("absent_databases", [])
    if (not isinstance(absent, list) or any(not isinstance(kind, str) or kind not in DATABASES for kind in absent)
            or len(set(absent)) != len(absent) or entries.keys() & set(absent)
            or ("absent_databases" in document and (entries.keys() | set(absent)) != DATABASES.keys())):
        raise ValueError("备份清单中的数据库范围互相冲突或记录不全。")
    return receipt, document


def backup_entry(receipt, kind, entry):
    file, _ = DATABASES[kind]
    if (not isinstance(entry, dict) or entry.get("file", file) != file
            or not isinstance(entry.get("sha256"), str) or not SHA256.fullmatch(entry["sha256"])):
        raise ValueError(f"{file} 的文件名或 SHA-256 无效。")
    return receipt.parent / file, entry["sha256"]


def inspect_backup_directory(directory):
    receipt = directory / "backup.json"
    report = {"id": directory.name, "receipt": str(receipt), "created": None,
              "directory_modified_at": directory.stat().st_mtime}
    try:
        metadata = receipt.lstat()
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_size > 65_536:
            raise ValueError("备份清单须为大小正常的普通文件。")
        receipt, document = read_backup_receipt(receipt)
        created = document.get("created")
        if document.get("activation") != directory.name or not (
            type(created) in (int, float) and 0 < created < float("inf")
        ):
            raise ValueError("备份编号或生成时间与目录记录不符。")
    except FileNotFoundError:
        return {**report, "status": "receipt_missing"}
    except (OSError, ValueError) as error:
        return {**report, "status": "receipt_invalid", "detail": str(error)}

    entries = document["databases"]
    absent = document.get("absent_databases", ())
    databases = {}
    for kind, (file, _) in DATABASES.items():
        item = {"file": file, "status": "absent_at_backup" if kind in absent else "not_recorded"}
        if kind in entries:
            try:
                snapshot, _ = backup_entry(receipt, kind, entries[kind])
                metadata = snapshot.lstat()
                if not stat.S_ISREG(metadata.st_mode) or not metadata.st_size:
                    raise ValueError("快照须为非空的普通文件。")
                item.update(status="present", bytes=metadata.st_size)
            except FileNotFoundError:
                item["status"] = "missing"
            except (OSError, ValueError) as error:
                item.update(status="invalid", detail=str(error))
        databases[kind] = item
    if not entries:
        status = "no_snapshots"
    elif databases["events"]["status"] != "present" or any(databases[kind]["status"] != "present" for kind in entries):
        status = "incomplete"
    elif databases["enrollments"]["status"] == "not_recorded":
        status = "coverage_unknown"
    else:
        status = "files_present"
    return {**report, "status": status, "created": created, "operation": document.get("operation"),
            "from_slot": document.get("from"), "databases": databases}


def verify_backup(receipt):
    receipt, document = read_backup_receipt(receipt)
    entries = document["databases"]
    reports = {}
    for kind, (file, _) in DATABASES.items():
        if kind not in entries:
            status = "absent_at_backup" if kind in document.get("absent_databases", ()) else "not_recorded"
            reports[kind] = {"file": file, "status": status}
            continue
        try:
            snapshot, checksum = backup_entry(receipt, kind, entries[kind])
            verified = verify_snapshot(snapshot, checksum, kind=kind)
            reports[kind] = {"file": file, **verified}
        except FileNotFoundError:
            reports[kind] = {"file": file, "status": "missing", "detail": "备份目录中缺少清单列出的文件。"}
        except (OSError, ValueError, DatabaseError) as error:
            reports[kind] = {"file": file, "status": "invalid", "detail": str(error)}
    status = "no_snapshots" if not entries else (
        "verified" if all(reports[kind]["status"] == "verified" for kind in entries) else "incomplete")
    return {"status": status, "receipt": str(receipt), "created": document.get("created"), "from_slot": document.get("from"),
            "operation": document.get("operation"), "data_contract": document.get("data_contract"), "databases": reports}


def restore_pair(receipt, destination):
    receipt, document = read_backup_receipt(receipt)
    entries = document["databases"]
    if not entries:
        raise ValueError("备份清单没有可恢复的团队数据。")
    requested = {}
    for kind, entry in entries.items():
        requested[kind] = backup_entry(receipt, kind, entry)
    destination.mkdir(mode=0o700)
    try:
        reports = {kind: restore_database(snapshot, destination / snapshot.name, expected_sha256=checksum, kind=kind)
                   for kind, (snapshot, checksum) in requested.items()}
    except BaseException:
        shutil.rmtree(destination)
        raise
    return {"status": "restored_copy", "databases": reports}


def main():
    parser = argparse.ArgumentParser(description="Manage a Linux systemd deployment of OpsDesk.")
    parser.add_argument("--root", type=Path, default=Path("/opt/opsdesk"))
    parser.add_argument("--state-dir", type=Path, default=Path("/var/lib/opsdesk"))
    parser.add_argument("--port", type=int, default=9417)
    commands = parser.add_subparsers(dest="command", required=True)
    stage = commands.add_parser("stage")
    stage.add_argument("--package", required=True, type=Path)
    stage.add_argument("--sha256", required=True)
    activate = commands.add_parser("activate")
    activate.add_argument("slot")
    status = commands.add_parser("status")
    status.add_argument("--require-ready", action="store_true", help="Exit with status 1 unless the active team release is ready.")
    backups = commands.add_parser("backups", help="List backup receipts and check which snapshot files are present.")
    backups.add_argument("--limit", type=int, choices=range(1, 51), metavar="N", default=10,
                         help="Number of records to show (1-50, default: 10).")
    for name in ("backup", "rollback", "recover", "check-service-config"):
        commands.add_parser(name)
    verify = commands.add_parser("verify-backup", help="Inspect an archived backup without accessing the running service.")
    verify.add_argument("--receipt", required=True, type=Path)
    restore = commands.add_parser("restore-backup")
    restore.add_argument("--receipt", required=True, type=Path)
    restore.add_argument("--into", required=True, type=Path)
    args = parser.parse_args()
    if args.command == "verify-backup":
        try:
            result = verify_backup(args.receipt)
        except (OSError, ValueError) as error:
            parser.exit(1, f"{error}\n")
        print(json.dumps(result, ensure_ascii=False, indent=2))
        if result["status"] != "verified":
            raise SystemExit(1)
        return
    if args.command == "check-service-config":
        try:
            check_service_config(args.state_dir.resolve())
        except (OSError, ValueError) as error:
            parser.exit(1, f"{error}\n")
        return
    if sys.platform != "linux" or os.geteuid() != 0:
        parser.exit(1, "请在 Linux 部署主机上由系统管理员运行此命令。\n")
    if not 1 <= args.port <= 65535:
        parser.error("端口须在 1 到 65535 之间。")
    os.umask(0o022)
    deploy = Deployment(args.root, args.state_dir, args.port)
    try:
        if args.command == "status":
            result = deploy.inspect_status()
        elif args.command == "backups":
            result = deploy.backup_inventory(args.limit)
        else:
            with deploy.locked() as lock_fd:
                if args.command == "stage":
                    result = deploy.stage(args.package, args.sha256, lock_fd)
                elif args.command == "activate":
                    result = deploy.switch(args.slot)
                elif args.command == "backup":
                    result = deploy.backup()
                elif args.command == "rollback":
                    slot = deploy.link("previous")
                    if not slot:
                        raise ValueError("当前部署没有上一版本可以回切。")
                    result = deploy.switch(slot)
                elif args.command == "recover":
                    result = deploy.recover()
                elif args.command == "restore-backup":
                    result = restore_pair(args.receipt, args.into)
    except (OSError, ValueError, RuntimeError, KeyError, DatabaseError, BadZipFile, subprocess.SubprocessError) as error:
        parser.exit(1, f"{error}\n")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if args.command == "status" and args.require_ready and result["readiness"]["status"] != "ready":
        raise SystemExit(1)


if __name__ == "__main__":
    main()
