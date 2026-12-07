"""Start a dedicated loopback llama.cpp process for a terminal session."""

import os
import socket
import subprocess
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from time import monotonic, sleep
from urllib.error import URLError
from urllib.request import ProxyHandler, build_opener

from langchain_openai import ChatOpenAI

MODEL_NAME = "Qwen2.5-3B-Instruct"
WEIGHTS = "qwen2.5-3b-instruct-q4_k_m.gguf"
ROOT = Path(__file__).resolve().parents[1]


def local_paths() -> tuple[Path, Path]:
    common = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "TabletopMelody"
    directory = Path(os.environ.get("TRIAGE_MODEL_DIR", common))
    binary = Path(os.environ.get("TRIAGE_LLAMA_SERVER", directory / "llama" / "llama-server.exe"))
    weights = Path(os.environ.get("TRIAGE_MODEL_FILE", directory / WEIGHTS))
    if not (binary.is_file() and weights.is_file()):
        raise ValueError("本机缺少 llama-server 或 Qwen 权重。请设置 TRIAGE_LLAMA_SERVER 和 TRIAGE_MODEL_FILE，或用 --remote。")
    return binary.resolve(), weights.resolve()


def loopback_port() -> int:
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        return reservation.getsockname()[1]


@contextmanager
def llama_engine(alias: str = MODEL_NAME, weights: Path | None = None, ctx: int = 8192, threads: int = 6,
                 device: str | None = None, gpu_layers: int | None = None, port: int | None = None):
    if weights is None:
        binary, weights = local_paths()
    else:
        common = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "TabletopMelody"
        directory = Path(os.environ.get("TRIAGE_MODEL_DIR", common))
        binary = Path(os.environ.get("TRIAGE_LLAMA_SERVER", directory / "llama" / "llama-server.exe")).resolve()
        weights = weights.resolve()
        if not (binary.is_file() and weights.is_file()):
            raise ValueError("找不到 llama-server 或指定的 GGUF 模型文件。")
    port = loopback_port() if port is None else port
    url = f"http://127.0.0.1:{port}"
    args = [
        str(binary), "-m", str(weights), "--host", "127.0.0.1", "--port", str(port),
        "--alias", alias, "--jinja", "--no-webui", "--offline", "--parallel", "1", "--metrics",
        "--ctx-size", str(ctx), "--threads", str(threads), "--log-verbosity", "2",
    ]
    device = device or os.environ.get("TRIAGE_LOCAL_DEVICE")
    if device == "none":
        args.extend(["--n-gpu-layers", "0", "--device", "none"])
    else:
        args.extend(["--split-mode", "none"])
    if device and device != "none":
        args.extend(["--device", device])
    if gpu_layers is not None:
        if device != "none":
            args.extend(["--n-gpu-layers", str(gpu_layers)])
        args.extend(["--fit", "off", "--batch-size", "128", "--ubatch-size", "128"])
    runtime = ROOT / ".local"
    runtime.mkdir(exist_ok=True)
    logfile = runtime / f"ask-model-{port}.log"
    with logfile.open("wb") as log:
        child = subprocess.Popen(
            args, cwd=binary.parent, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        try:
            direct = build_opener(ProxyHandler({}))
            deadline = monotonic() + 45
            while monotonic() < deadline and child.poll() is None:
                try:
                    with direct.open(url + "/health", timeout=0.8) as status:
                        if status.status == 200:
                            break
                except (URLError, OSError):
                    pass
                sleep(0.2)
            else:
                raise ValueError(f"本机模型启动失败。日志：{logfile}")
            yield Engine(alias, url + "/v1", child.pid)
        finally:
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait()


@dataclass(frozen=True)
class Engine:
    model: str
    url: str
    pid: int


@contextmanager
def local_model():
    with llama_engine() as engine:
        yield ChatOpenAI(model=engine.model, api_key="local-loopback", base_url=engine.url,
                         temperature=0, max_tokens=520, timeout=75, max_retries=0)
