"""Back up, verify and restore an OpsDesk database from the operator's terminal."""

import argparse
import json
import os
import sqlite3
from contextlib import closing, contextmanager
from hashlib import file_digest
from pathlib import Path
from shutil import copyfile
from tempfile import NamedTemporaryFile
from time import monotonic, time

TABLES = ("runs", "inquiry_checkpoint", "flow_event", "tool_audit", "model_audit", "team_event",
          "team_event_audit", "team_submission", "team_receiver_receipt", "team_receiver_rejection", "team_alert_delivery", "team_render_receipt",
          "team_measurement_epoch", "team_render_expected",
          "team_alert_member", "team_alert_delivery_event", "team_intake_coverage", "team_onboarding",
          "team_runbook", "team_runbook_audit",
          "team_experience", "team_trial_feedback")
REQUIRED = {"runs", "inquiry_checkpoint", "flow_event"}
ENROLLMENT_COLUMNS = {"profile", "target", "name", "actor", "registered_at"}


def read_only(path):
    return sqlite3.connect(path.resolve(strict=True).as_uri() + "?mode=ro", uri=True, timeout=5)


def require_standalone(path):
    if any(Path(str(path) + suffix).exists() for suffix in ("-wal", "-shm", "-journal")):
        raise ValueError("此文件还有 SQLite 事务伴随文件。请先用 backup 生成独立快照。")


def verify_snapshot(path, expected_sha256=None, *, kind="events"):
    path = path.resolve(strict=True)
    require_standalone(path)
    with path.open("rb") as data:
        digest = file_digest(data, "sha256").hexdigest()
    if expected_sha256 and digest != expected_sha256.lower():
        raise ValueError("快照 SHA-256 与指定值不符。")
    with closing(read_only(path)) as db:
        if db.execute("PRAGMA integrity_check(1)").fetchone() != ("ok",):
            raise ValueError("SQLite 完整性检查失败。")
        tables = {name for name, in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if kind == "enrollments":
            columns = {row[1] for row in db.execute("PRAGMA table_info(team_enrollment)")}
            if not ENROLLMENT_COLUMNS <= columns or tables & REQUIRED:
                raise ValueError("该文件不是独立的 OpsDesk 服务登记快照。")
            tracked = ("team_enrollment",)
        elif kind == "events" and REQUIRED <= tables:
            tracked = TABLES
        else:
            raise ValueError("该文件不是完整的 OpsDesk 事件数据库快照。")
        counts = {table: db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                  for table in tracked if table in tables}
        version, = db.execute("PRAGMA user_version").fetchone()
    return {"status": "verified", "path": str(path), "sha256": digest, "bytes": path.stat().st_size,
            "sqlite_user_version": version, "rows": counts}


@contextmanager
def stage_destination(destination):
    destination = destination.absolute()
    if os.path.lexists(destination):
        raise FileExistsError(f"目标文件已存在，请选择新路径：{destination}")
    require_standalone(destination)
    with NamedTemporaryFile(prefix=".opsdesk-snapshot-", suffix=".sqlite3", dir=destination.parent, delete=False) as tmp:
        staged = Path(tmp.name)
    try:
        yield staged
        with staged.open("rb+") as data:
            os.fsync(data.fileno())
        # Publish the complete file atomically and let the filesystem reject a concurrent creator.
        os.link(staged, destination)
        if os.name != "nt":
            directory = os.open(destination.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        staged.unlink(missing_ok=True)


def backup_database(source, destination, *, timeout=30, kind="events"):
    if timeout <= 0:
        raise ValueError("备份超时时间应大于 0 秒。")
    deadline = monotonic() + timeout

    def check_time(status, remaining, total):
        if status != sqlite3.SQLITE_DONE and monotonic() >= deadline:
            raise TimeoutError("数据库备份超时，未发布不完整文件。")

    with stage_destination(destination) as staged:
        with closing(read_only(source)) as active, closing(sqlite3.connect(staged, timeout=5)) as copied:
            capture_started_at = time()
            active.backup(copied, pages=128, progress=check_time, sleep=0.05)
            if copied.execute("PRAGMA journal_mode=DELETE").fetchone() != ("delete",):
                raise ValueError("无法生成可独立恢复的 SQLite 快照。")
        report = verify_snapshot(staged, kind=kind)
    return {**report, "path": str(destination.resolve()), "status": "backed_up", "capture_started_at": capture_started_at}


def restore_database(snapshot, destination, *, expected_sha256=None, kind="events"):
    snapshot = snapshot.resolve(strict=True)
    require_standalone(snapshot)
    with stage_destination(destination) as staged:
        copyfile(snapshot, staged)
        report = verify_snapshot(staged, expected_sha256, kind=kind)
    return {**report, "path": str(destination.resolve()), "status": "restored"}


def main():
    parser = argparse.ArgumentParser(description="OpsDesk operator backup and recovery.")
    commands = parser.add_subparsers(dest="command", required=True)
    backup = commands.add_parser("backup", help="Create a consistent SQLite snapshot, including committed WAL records.")
    backup.add_argument("--db", type=Path, required=True)
    backup.add_argument("--out", type=Path, required=True)
    backup.add_argument("--timeout", type=int, default=30)
    verify = commands.add_parser("verify", help="Check integrity, checksum and record counts of a standalone snapshot.")
    restore = commands.add_parser("restore", help="Restore into a new database path for validation or cutover.")
    for command in (verify, restore):
        command.add_argument("--snapshot", type=Path, required=True)
        command.add_argument("--sha256", help="Expected checksum recorded by backup.")
    for command in (backup, verify, restore):
        command.add_argument("--kind", choices=("events", "enrollments"), default="events",
                             help="Back up or restore either events or the separate service registration database.")
    restore.add_argument("--into", type=Path, required=True)
    args = parser.parse_args()
    try:
        if args.command == "backup":
            result = backup_database(args.db, args.out, timeout=args.timeout, kind=args.kind)
        elif args.command == "verify":
            result = verify_snapshot(args.snapshot, args.sha256, kind=args.kind)
        else:
            result = restore_database(args.snapshot, args.into, expected_sha256=args.sha256, kind=args.kind)
    except (OSError, sqlite3.Error, ValueError) as error:
        parser.exit(1, f"{error}\n")
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
