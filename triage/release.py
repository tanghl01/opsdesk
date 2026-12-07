"""Package OpsDesk and rehearse a backward cutover on a restored copy."""

import argparse
import json
import os
import platform
import re
import subprocess
import sys
from hashlib import sha256
from importlib import metadata
from itertools import chain
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import BadZipFile, ZIP_DEFLATED, ZipFile

from packaging.requirements import Requirement
from packaging.tags import sys_tags
from packaging.utils import canonicalize_name, parse_wheel_filename
from packaging.version import Version

from .maintenance import backup_database, restore_database, stage_destination, verify_snapshot
from .pilot import enrollment_database
from .release_archive import DATA_CONTRACT, MANIFEST, VERSION, digest, normalize_architecture, read_package

ROOT = Path(__file__).resolve().parents[1]
EVIDENCE = re.compile(r"[0-9a-f]{32}")
RUNBOOK_FILES = ("runbooks.json", "ops_runbooks.json", "ops_runbooks_public.json", "ops_runbooks_prometheus.json",
                 "ops_runbooks_prometheus.LICENSE", "ops_runbooks_references.json")


def runtime_lock(path):
    pending = [Requirement(line) for line in path.read_text(encoding="utf-8").splitlines()
               if line.strip() and not line.startswith("#")]
    packages, considered = {}, set()
    while pending:
        requirement = pending.pop()
        name = canonicalize_name(requirement.name)
        installed = metadata.distribution(name)
        if not requirement.specifier.contains(installed.version, prereleases=True):
            raise ValueError(f"打包环境里的 {name} 版本不符合项目依赖。")
        packages[name] = installed.version
        for extra in {"", *requirement.extras}:
            if (name, extra) in considered:
                continue
            considered.add((name, extra))
            for line in installed.requires or ():
                dependency = Requirement(line)
                if dependency.marker is None or dependency.marker.evaluate({"extra": extra}):
                    pending.append(dependency)
    return "".join(f"{name}=={version}\n" for name, version in sorted(packages.items())).encode()


def release_files(root, frontend=None):
    paths = [root / name for name in ("requirements.txt", "README.md", "docs/USAGE.md", "start.cmd", "OpsDesk.cmd", "start.sh",
                                      "opsdesk-ui/CLOUDSCAPE-DEMO-LICENSE", "opsdesk-ui/NOTO-SANS-SC-LICENSE",
                                      "observability/start.ps1",
                                      "observability/grafana.ini", "observability/prometheus.yml",
                                      "observability/provisioning/dashboards/triage.yml",
                                      "observability/provisioning/datasources/prometheus.yml")]
    paths += list((root / "triage").glob("*.py"))
    paths += [root / "triage" / name for name in RUNBOOK_FILES]
    paths += [root / "examples" / name for name in ("pilot-services.json", "zabbix-pilot-services.json",
              "cloudwatch-pilot-services.json", "cloudwatch-eventbridge.yml", "delegated-pilot-services.json", "pilot-acceptance.json",
              "h100-pilot-replay.json", "pilot-counterevidence.json", "snapshot.json", "first-team-trial.json",
              "gateway/Caddyfile", "gateway/oauth2-proxy.cfg", "systemd/opsdesk.service", "systemd/opsdesk.env.example")]
    paths += list((root / "observability" / "dashboards").glob("*.json"))
    for path in sorted(paths):
        if not path.is_file() or path.is_symlink() or not path.resolve().is_relative_to(root):
            raise ValueError(f"发布文件缺失或位于项目范围之外：{path.name}")
        yield path.relative_to(root).as_posix(), path.read_bytes()

    frontend_root = (frontend or root / "opsdesk-ui" / "dist").resolve(strict=True)
    if frontend is None and not frontend_root.is_relative_to(root):
        raise ValueError("默认前端构建目录须位于项目范围内。")
    assets = sorted(path for path in (frontend_root / "assets").iterdir() if path.suffix in (".js", ".css", ".woff2"))
    for path in [frontend_root / "index.html", *assets]:
        if not path.is_file() or path.is_symlink() or not path.resolve().is_relative_to(frontend_root):
            raise ValueError(f"前端文件缺失或位于指定构建目录之外：{path.name}")
        yield "opsdesk-ui/dist/" + path.relative_to(frontend_root).as_posix(), path.read_bytes()


def release_wheels(directory, lock):
    if directory is None:
        return
    directory = directory.resolve(strict=True)
    locked = {name: Version(version) for name, version in (line.split("==", 1) for line in lock.decode().splitlines())}
    supported = set(sys_tags())
    files = {}
    for path in sorted(directory.glob("*.whl")):
        name, version, _, tags = parse_wheel_filename(path.name)
        if locked.get(name) != version or not supported & tags:
            continue
        if not path.is_file() or path.is_symlink():
            raise ValueError("离线依赖须为普通 wheel 文件：" + path.name)
        files.setdefault(name, []).append(path)
    missing = locked.keys() - files.keys()
    if missing:
        raise ValueError("离线依赖缺少适用于构建平台的锁定版本：" + "、".join(sorted(missing)))
    for group in files.values():
        for path in group:
            yield "wheels/" + path.name, path.read_bytes()


def package(root, destination, version, *, frontend=None, wheelhouse=None):
    if not VERSION.fullmatch(version):
        raise ValueError("发布版本仅接受字母、数字、点、下划线和短横线。")
    root = root.resolve(strict=True)
    manifest = {"format": 1, "version": version, "runtime": [sys.platform, *sys.version_info[:2]], "readiness_endpoint": "/readyz",
                "architecture": normalize_architecture(platform.machine()), "data_contract": DATA_CONTRACT, "files": {}}
    lock = runtime_lock(root / "requirements.txt")
    with stage_destination(destination) as staged:
        with ZipFile(staged, "w", compression=ZIP_DEFLATED) as archive:
            for name, data in chain(release_files(root, frontend), [("requirements.lock.txt", lock)],
                                    release_wheels(wheelhouse, lock)):
                manifest["files"][name] = sha256(data).hexdigest()
                archive.writestr(name, data)
            archive.writestr(MANIFEST, json.dumps(manifest, sort_keys=True))
        read_package(staged)
    return {"version": version, "sha256": digest(destination), "path": str(destination.resolve()),
            "files": len(manifest["files"])}


def check_release(code, database, catalog, event, *, add=False, recorded=None, python=None):
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith(("TRIAGE_", "PYTHON"))}
    env.update(TRIAGE_DB=str(database), TRIAGE_CATALOG=str(catalog), PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1")
    probe = Path(__file__).with_name("release_probe.py").read_text(encoding="utf-8")
    interpreter = str(python.resolve(strict=True)) if python else sys.executable
    result = subprocess.run([interpreter, "-c", probe], cwd=code, env=env,
                            input=json.dumps({"event": event, "add": add, "recorded": recorded}),
                            encoding="utf-8", capture_output=True, timeout=30)
    if result.returncode:
        raise ValueError("隔离发布包未通过事件、权限或前端资源检查。" + code.name)
    return json.loads(result.stdout)


def rehearse(previous, candidate, snapshot, catalog, event, expected_sha256=None, *, previous_python=None,
             candidate_python=None, enrollment_snapshot=None, enrollment_sha256=None):
    if not EVIDENCE.fullmatch(event):
        raise ValueError("请输入已完成调查及复测的团队事件编号。")
    verified = verify_snapshot(snapshot, expected_sha256)
    if enrollment_sha256 and enrollment_snapshot is None:
        raise ValueError("核对登记快照的校验值时须同时指定登记快照。")
    candidate_sha256 = digest(candidate)
    with TemporaryDirectory(prefix="opsdesk-rehearsal-") as temporary:
        root = Path(temporary)
        old = read_package(previous, root / "previous")
        new = read_package(candidate, root / "candidate")
        if digest(candidate) != candidate_sha256:
            raise ValueError("候选包在读取期间发生变更。")
        if old["version"] == new["version"] or old["files"] == new["files"]:
            raise ValueError("演练需要两个不同的发布包。")
        config = root / "catalog.json"
        config.write_bytes(catalog.read_bytes())
        enrollments = None
        if enrollment_snapshot is not None:
            enrollments = restore_database(enrollment_snapshot, enrollment_database(config),
                                           expected_sha256=enrollment_sha256, kind="enrollments")
        active = root / "restored.sqlite3"
        restore_database(snapshot, active, expected_sha256=verified["sha256"])
        original = check_release(root / "previous", active, config, event, python=previous_python)
        upgraded = check_release(root / "candidate", active, config, event, add=True, python=candidate_python)
        if upgraded["evidence_sha256"] != original["evidence_sha256"]:
            raise ValueError("候选版本读取的原调查或复测证据与基线版本不同。")
        post_upgrade = root / "candidate.sqlite3"
        backup = backup_database(active, post_upgrade)
        rolled_back = root / "rolled-back.sqlite3"
        restore_database(post_upgrade, rolled_back, expected_sha256=backup["sha256"])
        rollback_config = config
        if enrollments:
            rollback_config = root / "rollback-catalog.json"
            rollback_config.write_bytes(config.read_bytes())
            enrollment_backup = root / "candidate-enrollments.sqlite3"
            captured = backup_database(enrollment_database(config), enrollment_backup, kind="enrollments")
            restore_database(enrollment_backup, enrollment_database(rollback_config),
                             expected_sha256=captured["sha256"], kind="enrollments")
        rollback = check_release(root / "previous", rolled_back, rollback_config, event, recorded=upgraded["recorded"],
                                 python=previous_python)
        if rollback["evidence_sha256"] != original["evidence_sha256"]:
            raise ValueError("回滚后读取的历史证据与备份不一致。")
    enrollment_result = {"enrollment_snapshot_sha256": enrollments["sha256"],
                         "enrollment_rows": enrollments["rows"]["team_enrollment"]} if enrollments else {}
    return {"status": "passed", "isolation": "local_snapshot", "source_sha256": verified["sha256"], **enrollment_result,
            "package_sha256": candidate_sha256,
            "candidate_snapshot_sha256": backup["sha256"], "versions": [old["version"], new["version"], old["version"]],
            "source_event": event, "rollback_kept_candidate_event": rollback["recorded"] == upgraded["recorded"],
            "evidence_sha256": original["evidence_sha256"], "phases": [original, upgraded, rollback]}


def main():
    parser = argparse.ArgumentParser(description="Package and rehearse an OpsDesk release.")
    commands = parser.add_subparsers(dest="command", required=True)
    pack = commands.add_parser("pack")
    pack.add_argument("--version", required=True)
    pack.add_argument("--out", required=True, type=Path)
    pack.add_argument("--frontend", type=Path, help="已构建的前端目录。默认使用项目中的 opsdesk-ui/dist。")
    pack.add_argument("--wheelhouse", type=Path, help="打包与构建平台匹配的离线 Python wheel。")
    verify = commands.add_parser("verify")
    verify.add_argument("--package", required=True, type=Path)
    rehearsal = commands.add_parser("rehearse")
    for flag in ("previous", "candidate", "snapshot", "catalog"):
        rehearsal.add_argument("--" + flag, required=True, type=Path)
    rehearsal.add_argument("--event", required=True)
    rehearsal.add_argument("--sha256")
    rehearsal.add_argument("--enrollment-snapshot", type=Path)
    rehearsal.add_argument("--enrollment-sha256")
    rehearsal.add_argument("--previous-python", type=Path)
    rehearsal.add_argument("--candidate-python", type=Path)
    args = parser.parse_args()
    try:
        if args.command == "pack":
            result = package(ROOT, args.out, args.version, frontend=args.frontend, wheelhouse=args.wheelhouse)
        elif args.command == "verify":
            manifest = read_package(args.package)
            result = {"version": manifest["version"], "runtime": manifest["runtime"],
                      "architecture": manifest.get("architecture"), "data_contract": manifest.get("data_contract"),
                      "files": len(manifest["files"]), "sha256": digest(args.package),
                      "wheel_count": sum(name.startswith("wheels/") for name in manifest["files"])}
        else:
            result = rehearse(args.previous, args.candidate, args.snapshot, args.catalog, args.event, args.sha256,
                              previous_python=args.previous_python, candidate_python=args.candidate_python,
                              enrollment_snapshot=args.enrollment_snapshot, enrollment_sha256=args.enrollment_sha256)
    except (OSError, ValueError, BadZipFile, subprocess.TimeoutExpired, metadata.PackageNotFoundError) as error:
        parser.exit(1, f"{error}\n")
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
