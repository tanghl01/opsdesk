"""Bootstrap the platform-specific interpreter and locked release dependencies."""

import json
import os
import platform
import shutil
import subprocess
import sys
from hashlib import sha256
from pathlib import Path

if __package__:
    from .release_archive import normalize_architecture
else:
    from release_archive import normalize_architecture


def interpreter_runtime(command):
    try:
        result = subprocess.run(
            [*command, "-c", "import json, sys; print(json.dumps([sys.platform, *sys.version_info[:2]]))"],
            capture_output=True, text=True, check=True, timeout=10,
        )
        return json.loads(result.stdout)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def select_interpreter(runtime):
    explicit = os.environ.get("OPSDESK_PYTHON")
    if explicit:
        if interpreter_runtime([explicit]) != runtime:
            raise ValueError("OPSDESK_PYTHON 指定的解释器与发布包要求的 Python 版本不一致。")
        return [explicit]
    if [sys.platform, *sys.version_info[:2]] == runtime:
        return [sys.executable]
    version = f"{runtime[1]}.{runtime[2]}"
    if sys.platform == "win32":
        launcher = shutil.which("py")
        command = [launcher, f"-{version}"] if launcher else None
    else:
        interpreter = shutil.which(f"python{version}")
        command = [interpreter] if interpreter else None
    if command and interpreter_runtime(command) == runtime:
        return command
    raise ValueError(f"发布包需要 Python {runtime[1]}.{runtime[2]}。请安装对应版本或设置 OPSDESK_PYTHON。")


def ensure_environment(root):
    manifest = json.loads((root / "release_manifest.json").read_text(encoding="utf-8"))
    runtime = manifest["runtime"]
    if (not isinstance(runtime, list) or len(runtime) != 3 or runtime[0] != sys.platform
            or any(type(part) is not int for part in runtime[1:])):
        raise ValueError("发布包与当前操作系统不兼容，或 Python 版本清单无效。")
    if manifest.get("architecture", normalize_architecture(platform.machine())) != normalize_architecture(platform.machine()):
        raise ValueError("发布包与本机 CPU 架构不兼容。请选择匹配的发布包。")

    directory = root / ".venv"
    python = directory / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
    if not python.is_file():
        subprocess.run([*select_interpreter(runtime), "-m", "venv", str(directory)], check=True)
    if interpreter_runtime([str(python)]) != runtime:
        raise ValueError(f"现有 .venv 的解释器版本不符。请将发布包解压到新目录，使用 Python {runtime[1]}.{runtime[2]}。")

    lock = root / "requirements.lock.txt"
    checksum = sha256(lock.read_bytes()).hexdigest()
    recorded = directory / "opsdesk-lock-sha256"
    if not recorded.is_file() or recorded.read_text(encoding="ascii").strip() != checksum:
        wheels = root / "wheels"
        offline = ["--no-index", "--find-links", str(wheels)] if wheels.is_dir() else []
        subprocess.run([str(python), "-m", "pip", "install", "--disable-pip-version-check",
                        *offline, "-r", str(lock)], check=True)
        recorded.write_text(checksum + "\n", encoding="ascii")


if __name__ == "__main__":
    try:
        ensure_environment(Path(__file__).resolve().parents[1])
    except (KeyError, OSError, ValueError, subprocess.SubprocessError) as error:
        sys.exit(str(error))
