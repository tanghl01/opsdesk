"""Local, persisted settings for OpsDesk investigations."""

import json
import re
from contextlib import closing
from hashlib import sha256
from typing import Literal
from uuid import uuid4

from fastapi import HTTPException
from langchain_openai import ChatOpenAI
from pydantic import Field, SecretStr, field_validator, model_validator

from .desk_services import RECOVERY_PROBES, RecoveryRule, recovery_options
from .desk_sources import cipher, validate_url
from .knowledge_text import split_front_matter
from .ops_catalog import DOMAINS
from .ops_workflow import default_runbooks, runbooks_for
from .pilot import Config
from .prometheus import duration_seconds
from .retrieval import CORE_RUNBOOKS, RUNBOOKS


class Workspace(Config):
    landing: Literal["events", "agent", "services", "monitor", "connections"] = "connections"
    refresh_seconds: int = Field(default=2, ge=1, le=60)
    dashboard: str = Field(default="", max_length=500)
    strategy_id: str | None = None

    @field_validator("dashboard")
    @classmethod
    def dashboard_link(cls, value):
        return validate_url(value) if value.strip() else ""


class Named(Config):
    name: str = Field(min_length=1, max_length=120)

    @field_validator("name")
    @classmethod
    def clean_name(cls, value):
        if not value.strip():
            raise ValueError("名称不能为空。")
        return value.strip()


class Strategy(Named):
    window: str = "5m"
    baseline_offset: str = ""
    rounds: int = Field(default=4, ge=1, le=10)
    batch_size: int = Field(default=3, ge=1, le=6)
    model_mode: Literal["inherit", "rules", "connection"] = "inherit"
    model_id: str | None = None
    builtins: bool = True
    custom: bool = True
    top_k: int = Field(default=4, ge=1, le=10)
    min_score: float = Field(default=0, ge=0, le=100)

    @model_validator(mode="after")
    def valid(self):
        window = duration_seconds(self.window)
        if self.baseline_offset and duration_seconds(self.baseline_offset) < window:
            raise ValueError("基线偏移不能短于调查窗口。")
        if (self.model_mode == "connection") != bool(self.model_id):
            raise ValueError("模型模式与所选连接不一致。")
        return self


class RecoveryTemplate(Named):
    description: str = Field(default="", max_length=600)
    recovery: list[RecoveryRule] = Field(min_length=1, max_length=6)

    @model_validator(mode="after")
    def unique_rules(self):
        probes = {rule.probe for rule in self.recovery}
        if len(probes) != len(self.recovery) or len(probes | {RECOVERY_PROBES[key][0] for key in probes}) > 9:
            raise ValueError("必验指标不能重复，合计最多九个指标和采样项。")
        return self


class ModelConnection(Named):
    address: str = Field(max_length=500)
    model: str = Field(min_length=1, max_length=160)
    auth: Literal["key", "none"] = "key"
    api_key: SecretStr | None = None
    timeout: int = Field(default=22, ge=3, le=90)
    max_tokens: int = Field(default=1024, ge=256, le=8192)

    @field_validator("address")
    @classmethod
    def address_url(cls, value):
        return validate_url(value)


class Runbook(Named):
    domain: str
    body: str = Field(min_length=1, max_length=8000)
    action: str = Field(default="", max_length=1400)
    tags: str = Field(default="", max_length=300)
    url: str = Field(default="", max_length=700)
    license: str = Field(default="", max_length=120)
    service_id: str | None = None
    environment: str = Field(default="", max_length=60)
    enabled: bool = True

    @model_validator(mode="after")
    def valid(self):
        if self.domain not in DOMAINS or not self.body.strip():
            raise ValueError("请选择排障领域并填写正文。")
        if self.url and not re.fullmatch(r"https?://[^\s]+", self.url):
            raise ValueError("来源链接须以 http:// 或 https:// 开头。")
        return self


class Search(Config):
    question: str = Field(min_length=1, max_length=600)
    service_id: str | None = None
    environment: str = Field(default="", max_length=60)
    strategy_id: str | None = None


class MarkdownFile(Config):
    filename: str = Field(min_length=1, max_length=255)
    text: str = Field(max_length=65_536)

    def preview(self):
        filename = self.filename
        def error(message):
            return {"filename": filename, "error": message}

        if not re.fullmatch(r"[^/\\\x00]+\.m(?:d|arkdown)", filename, re.IGNORECASE):
            return error("请选择 .md 或 .markdown 文件。")
        header, body = split_front_matter(self.text)
        if "\x00" in body:
            return error("文件须为 UTF-8 Markdown 文本。")
        field = re.search(r"^title[ \t]*[:=][ \t]*([^\r\n]*)", header, re.MULTILINE | re.IGNORECASE)
        title = field[1].strip().strip("\"'") if field else ""
        if not title:
            heading = re.search(r"^#\s+(.+?)\s*#*\s*$", body, re.MULTILINE)
            title = heading[1] if heading else filename.rsplit(".", 1)[0]
        if not body or len(body) > 8000:
            return error("正文为空或超过 8,000 字符，请调整文件后重新预览。")
        return {"filename": filename, "name": title[:120], "body": body}


class MarkdownPreview(Config):
    files: list[MarkdownFile] = Field(min_length=1, max_length=40)


class RunbookBatch(Config):
    documents: list[Runbook] = Field(min_length=1, max_length=40)


TYPES = {"strategies": Strategy, "templates": RecoveryTemplate, "models": ModelConnection, "knowledge": Runbook}


def env_key(value):
    return value.strip().casefold()


def import_key(doc):
    identity = doc["url"].strip() or sha256(re.sub(r"\s+", " ", doc["body"].strip()).encode()).hexdigest()
    return identity, doc["service_id"], env_key(doc["environment"])


class DeskSettings:
    def __init__(self, store):
        self.store = store
        with closing(store.connect()) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS desk_setting (kind TEXT, id TEXT, data TEXT NOT NULL, PRIMARY KEY(kind,id))")

    def rows(self, kind):
        with closing(self.store.connect()) as db:
            return [json.loads(row[0]) for row in db.execute(
                "SELECT data FROM desk_setting WHERE kind=? ORDER BY rowid", (kind,))]

    def get(self, kind, identifier):
        with closing(self.store.connect()) as db:
            row = db.execute("SELECT data FROM desk_setting WHERE kind=? AND id=?", (kind, identifier)).fetchone()
        if not row:
            raise HTTPException(404, "找不到这项配置。")
        return json.loads(row[0])

    def workspace(self):
        return next(iter(self.rows("workspace")), Workspace().model_dump())

    def strategy(self, identifier=None, service=None):
        target = identifier or (service or {}).get("strategy_id") or self.workspace()["strategy_id"]
        return self.get("strategies", target) if target else {}

    def all(self, *, detailed=True):
        data = {kind: [self.public(entry) for entry in self.rows(kind)]
                for kind in TYPES if detailed or kind in ("strategies", "templates", "models")}
        data["workspace"] = self.workspace()
        if detailed:
            domains = [doc for doc in CORE_RUNBOOKS if "domain" in doc]
            data.update(recovery_options=recovery_options(),
                        domains=[{"id": doc["domain"], "title": doc["title"]} for doc in domains],
                        builtin_count=sum("domain" in doc for doc in RUNBOOKS))
        return data

    @staticmethod
    def public(data):
        if "auth" not in data:
            return data
        return {**{key: value for key, value in data.items() if key != "sealed"},
                "has_key": bool(data.get("sealed"))}

    def save(self, kind, item, identifier=None):
        data = item.model_dump(exclude={"api_key"})
        if kind == "strategies" and data["model_id"]:
            self.get("models", data["model_id"])
        if kind == "workspace" and data["strategy_id"]:
            self.get("strategies", data["strategy_id"])
        with closing(self.store.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if identifier and kind != "workspace":
                row = db.execute("SELECT data FROM desk_setting WHERE kind=? AND id=?", (kind, identifier)).fetchone()
                if not row:
                    raise HTTPException(404, "找不到这项配置。")
                previous = json.loads(row[0])
            else:
                previous = {}
            if kind == "models" and item.auth == "key":
                key = item.api_key.get_secret_value().strip() if item.api_key else ""
                if key:
                    data["sealed"] = cipher(self.store.path.parent).encrypt(key.encode()).decode()
                elif previous.get("address") == item.address and previous.get("sealed"):
                    data["sealed"] = previous["sealed"]
                else:
                    raise HTTPException(422, "填写 API Key。修改连接地址时需要重新输入。")
            key = identifier or uuid4().hex
            if kind != "workspace":
                data["id"] = key
            db.execute("INSERT INTO desk_setting VALUES (?,?,?) ON CONFLICT(kind,id) DO UPDATE SET data=excluded.data",
                       (kind, key, json.dumps(data, ensure_ascii=False)))
        return self.public(data)

    def build_model(self, identifier):
        config = self.get("models", identifier)
        secret = cipher(self.store.path.parent).decrypt(config["sealed"].encode()).decode() if config.get("sealed") else "unused"
        return ChatOpenAI(base_url=config["address"], model=config["model"], api_key=secret, timeout=config["timeout"],
                          max_tokens=config["max_tokens"], max_retries=0)

    def import_runbooks(self, items):
        created, skipped = [], []
        with closing(self.store.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            existing = {import_key(json.loads(row[0])) for row in db.execute(
                "SELECT data FROM desk_setting WHERE kind='knowledge'")}
            for item in items:
                data = item.model_dump()
                key = import_key(data)
                if key in existing:
                    skipped.append(item.name)
                    continue
                data["id"] = uuid4().hex
                db.execute("INSERT INTO desk_setting VALUES ('knowledge',?,?)",
                           (data["id"], json.dumps(data, ensure_ascii=False)))
                existing.add(key)
                created.append(data)
        return {"created": created, "skipped": skipped}

    def search(self, question, strategy, service, environment=""):
        service = service or {}
        scope_environment = env_key(service.get("environment", environment))
        local_books = self.rows("knowledge")
        excluded_urls = {doc["url"] for doc in local_books if doc["url"]}
        custom = [
            {**doc, "id": "KB:" + doc["id"], "title": doc["name"]}
            for doc in local_books if doc["enabled"]
            and (not doc["service_id"] or doc["service_id"] == service.get("id"))
            and (not env_key(doc["environment"]) or env_key(doc["environment"]) == scope_environment)
        ] if strategy.get("custom", True) else []
        if not strategy and not custom:
            return default_runbooks(question, excluded_urls=excluded_urls)
        return runbooks_for(question, custom=custom, builtins=strategy.get("builtins", True),
                            limit=strategy.get("top_k", 4), min_score=strategy.get("min_score", 0),
                            excluded_urls=excluded_urls)
