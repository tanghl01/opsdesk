"""Verify published OpsDesk archives using only the standard library."""

import json
import re
from hashlib import file_digest
from html.parser import HTMLParser
from pathlib import PurePosixPath, PureWindowsPath
from shutil import copyfileobj
from zipfile import ZipFile

MANIFEST = "release_manifest.json"
VERSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
DATA_CONTRACT = 1


def digest(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def normalize_architecture(name):
    architecture = name.strip().lower()
    return {"amd64": "x86_64", "arm64": "aarch64"}.get(architecture, architecture)


class FrontendEntry(HTMLParser):
    def __init__(self):
        super().__init__()
        self.scripts = set()
        self.links = set()

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "script" and attrs.get("src"):
            self.scripts.add(attrs["src"])
        elif tag == "link" and attrs.get("rel") in {"stylesheet", "modulepreload"} and attrs.get("href"):
            self.links.add(attrs["href"])

    def verify(self, files):
        if not self.scripts:
            raise ValueError("前端入口缺少脚本。")
        for url in sorted(self.scripts | self.links):
            if not url.startswith("/opsdesk/assets/") or "opsdesk-ui/dist/" + url.removeprefix("/opsdesk/") not in files:
                raise ValueError("前端入口引用的资源不在发布包内：" + url)


def read_package(path, into=None):
    with ZipFile(path) as archive:
        names = archive.namelist()
        for name in names:
            item = PurePosixPath(name)
            if (not item.parts or name != item.as_posix() or item.is_absolute() or ".." in item.parts or
                    any(not re.fullmatch(r"[A-Za-z0-9._-]+", part) or part.endswith(".") or PureWindowsPath(part).is_reserved()
                        for part in item.parts)):
                raise ValueError("发布包包含无效文件路径。")
        if len(names) != len(set(name.casefold() for name in names)) or MANIFEST not in names:
            raise ValueError("发布包含重复路径或缺少清单。")
        manifest = json.loads(archive.read(MANIFEST))
        if not isinstance(manifest, dict):
            raise ValueError("发布包清单格式无效。")
        files = manifest.get("files")
        required = {"triage/web.py", "requirements.lock.txt", "opsdesk-ui/dist/index.html"}
        if (manifest.get("format") != 1 or not VERSION.fullmatch(str(manifest.get("version", "")))
                or not isinstance(files, dict) or set(names) != {MANIFEST, *files} or not required <= files.keys()
                or not any(name.startswith("opsdesk-ui/dist/assets/") and name.endswith(".js") for name in names)):
            raise ValueError("发布包清单不完整。")
        architecture = manifest.get("architecture")
        if architecture is not None and (not isinstance(architecture, str)
                                         or not re.fullmatch(r"[a-z0-9_]{1,32}", architecture)):
            raise ValueError("发布包的目标架构无效。")
        if "readiness_endpoint" in manifest and manifest["readiness_endpoint"] != "/readyz":
            raise ValueError("发布包声明了无效的就绪检查地址。")
        for name, expected in files.items():
            with archive.open(name) as stream:
                if file_digest(stream, "sha256").hexdigest() != expected:
                    raise ValueError("发布包文件校验不符：" + name)
        entry = FrontendEntry()
        entry.feed(archive.read("opsdesk-ui/dist/index.html").decode("utf-8"))
        entry.verify(files)
        if into is not None:
            for name in names:
                target = into.joinpath(*PurePosixPath(name).parts)
                target.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(name) as source, target.open("xb") as output:
                    copyfileobj(source, output)
    return manifest
