"""An editable runbook collection isolated by exact company catalog scope."""

import json
import re
from contextlib import closing
from hashlib import sha256
from time import time
from urllib.parse import parse_qsl, urlsplit
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException
from pydantic import Field

from .desk_settings import MarkdownPreview, Runbook, env_key, import_key
from .ops_workflow import runbooks_for
from .pilot import Config
from .redaction import redact
from .retrieval import CORE_RUNBOOKS, RUNBOOKS

BUILTIN_COUNT = sum("domain" in doc for doc in RUNBOOKS)
DOMAINS = [{"id": doc["domain"], "title": doc["title"]} for doc in CORE_RUNBOOKS if "domain" in doc]
PRIVATE_ID_PREFIX = "KB:team:"
AUTH_KEYS = {"token", "accesstoken", "refreshtoken", "apikey", "secret", "clientsecret",
             "signature", "sig", "password", "auth", "authorization", "xamzsignature", "xamzsecuritytoken"}


class TeamRunbook(Runbook):
    service_id: str = Field(min_length=1, max_length=200)
    revision: int | None = Field(default=None, ge=1)


class TeamBatch(Config):
    documents: list[TeamRunbook] = Field(min_length=1, max_length=40)


class TeamSearch(Config):
    question: str = Field(min_length=1, max_length=600)
    service_id: str = Field(min_length=1, max_length=200)


def authorized_scope(catalog, identity, identifier, *, editable=False):
    scope = next((entry for entry in catalog.services if entry.id == identifier and identity.can_access(entry)), None)
    if not scope:
        raise HTTPException(404, "找不到有权访问的服务或手册。")
    if editable and not scope.can_edit_knowledge(identity):
        raise HTTPException(403, "当前身份没有此服务的知识库维护权限。")
    return scope


def clean_book(item, scope):
    data = item.model_dump(exclude={"revision"})
    environment = scope.id.split("/")[1]
    if item.environment.strip() and env_key(item.environment) != env_key(environment):
        raise HTTPException(422, "手册环境须与目录服务的环境一致。")
    if item.url:
        try:
            parts = urlsplit(item.url)
            if not parts.hostname or parts.username is not None or "\\" in item.url or any(ord(char) < 32 for char in item.url):
                raise ValueError()
            for key, value in parse_qsl(parts.query + "&" + parts.fragment, keep_blank_values=True, max_num_fields=30):
                if re.sub(r"[^a-z0-9]", "", key.casefold()) in AUTH_KEYS or redact(f"{key}={value}") != f"{key}={value}":
                    raise ValueError()
        except ValueError as error:
            raise HTTPException(422, "请填写不含认证信息的来源链接。") from error
    for key in ("name", "body", "action", "tags", "license"):
        data[key] = redact(data[key]).strip()
    data["environment"] = environment
    return data


def key_for(doc):
    return sha256(json.dumps(import_key(doc), ensure_ascii=False).encode()).hexdigest()


class TeamKnowledge:
    def __init__(self, store, *, prepare=True):
        self.store = store
        if not prepare:
            return
        with closing(store.connect()) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS team_runbook (id TEXT PRIMARY KEY, scope TEXT NOT NULL, "
                       "fingerprint TEXT NOT NULL, revision INTEGER NOT NULL, data TEXT NOT NULL, UNIQUE(scope,fingerprint))")
            db.execute("CREATE TABLE IF NOT EXISTS team_runbook_audit (seq INTEGER PRIMARY KEY AUTOINCREMENT, "
                       "scope TEXT NOT NULL, id TEXT NOT NULL, at REAL NOT NULL, actor TEXT NOT NULL, "
                       "action TEXT NOT NULL, revision INTEGER NOT NULL)")
            db.execute("CREATE INDEX IF NOT EXISTS team_runbook_audit_scope ON team_runbook_audit(scope,seq)")

    @staticmethod
    def audit(db, document, actor, action):
        db.execute("INSERT INTO team_runbook_audit(scope,id,at,actor,action,revision) VALUES (?,?,?,?,?,?)",
                   (document["service_id"], document["id"], time(), actor, action, document["revision"]))

    def dashboard(self, catalog, identity):
        visible = {item.id: item for item in catalog.services if identity.can_access(item)}
        services = [{"id": item.id, "name": item.name, "environment": item.id.split("/")[1],
                     "cluster": item.id.split("/")[2], "knowledge_edit": item.can_edit_knowledge(identity)}
                    for item in visible.values()]
        with closing(self.store.connect()) as db:
            rows = db.execute("SELECT data FROM team_runbook WHERE scope IN (SELECT value FROM json_each(?)) "
                              "ORDER BY scope, rowid", (json.dumps(list(visible)),)).fetchall()
        return {"knowledge": [json.loads(row[0]) for row in rows], "services": services, "domains": DOMAINS,
                "builtin_count": BUILTIN_COUNT}

    def save(self, catalog, identity, item, identifier=None):
        scope = authorized_scope(catalog, identity, item.service_id, editable=True)
        doc = clean_book(item, scope)
        key = key_for(doc)
        with closing(self.store.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if identifier:
                current = db.execute("SELECT scope,revision FROM team_runbook WHERE id=?", (identifier,)).fetchone()
                if not current:
                    raise HTTPException(404, "找不到有权访问的手册。")
                authorized_scope(catalog, identity, current[0], editable=True)
                if current[0] != scope.id:
                    raise HTTPException(422, "编辑时保留原服务范围。可在另一服务内新建手册。")
                if current[1] != item.revision:
                    raise HTTPException(409, "手册已被更新，请刷新后重试。")
                doc.update(id=identifier, revision=current[1] + 1)
            else:
                doc.update(id=uuid4().hex, revision=1)
            duplicate = db.execute("SELECT 1 FROM team_runbook WHERE scope=? AND fingerprint=? AND id<>?",
                                   (scope.id, key, doc["id"])).fetchone()
            if duplicate:
                raise HTTPException(409, "该服务已有相同来源或正文的手册。")
            db.execute("INSERT INTO team_runbook VALUES (?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET "
                       "fingerprint=excluded.fingerprint,revision=excluded.revision,data=excluded.data",
                       (doc["id"], scope.id, key, doc["revision"], json.dumps(doc, ensure_ascii=False)))
            self.audit(db, doc, identity.subject, "edited" if identifier else "created")
        return doc

    def import_batch(self, catalog, identity, documents):
        prepared = [clean_book(item, authorized_scope(catalog, identity, item.service_id, editable=True)) for item in documents]
        created, skipped = [], []
        with closing(self.store.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            for doc in prepared:
                doc.update(id=uuid4().hex, revision=1)
                row = db.execute("INSERT INTO team_runbook VALUES (?,?,?,?,?) ON CONFLICT(scope,fingerprint) DO NOTHING",
                                 (doc["id"], doc["service_id"], key_for(doc), doc["revision"], json.dumps(doc, ensure_ascii=False)))
                if row.rowcount:
                    self.audit(db, doc, identity.subject, "imported")
                    created.append(doc)
                else:
                    skipped.append(doc["name"])
        return {"created": created, "skipped": skipped}

    def search(self, question, scope_id):
        question = redact(question)
        with closing(self.store.connect()) as db:
            scoped = [json.loads(row[0]) for row in db.execute("SELECT data FROM team_runbook WHERE scope=?", (scope_id,))]
        custom = [{**doc, "title": doc["name"], "id": PRIVATE_ID_PREFIX + doc["id"], "private": True,
                   "source": "团队手册"} for doc in scoped if doc["enabled"]]
        shadowed = {doc["url"] for doc in custom if doc["url"]}
        return runbooks_for(question, custom=custom, excluded_urls=shadowed, limit=5)

    def current(self, book, scope_id, db=None):
        if not book.get("private"):
            return True
        if not book["id"].startswith(PRIVATE_ID_PREFIX):
            return False
        if db is None:
            with closing(self.store.connect()) as connection:
                return self.current(book, scope_id, connection)
        found = db.execute("SELECT data FROM team_runbook WHERE scope=? AND id=? AND revision=?",
                           (scope_id, book["id"][len(PRIVATE_ID_PREFIX):], book.get("revision"))).fetchone()
        return bool(found and json.loads(found[0])["enabled"])


def create_team_knowledge_router(knowledge, access):
    router = APIRouter(prefix="/settings")

    @router.get("")
    def dashboard(context=Depends(access)):
        return knowledge.dashboard(*context)

    @router.post("/knowledge/search")
    def search(item: TeamSearch, context=Depends(access)):
        catalog, identity = context
        scope = authorized_scope(catalog, identity, item.service_id)
        return {"matches": knowledge.search(item.question, scope.id), "strategy": "团队服务范围",
                "scope": {"service": scope.name, "environment": scope.id.split("/")[1]}}

    @router.post("/knowledge/import/preview")
    def preview(item: MarkdownPreview, context=Depends(access)):
        catalog, identity = context
        if not any(scope.can_edit_knowledge(identity) for scope in catalog.services):
            raise HTTPException(403, "当前身份没有知识库维护权限。")
        return {"files": [file.preview() for file in item.files]}

    @router.post("/knowledge/import")
    def batch(item: TeamBatch, context=Depends(access)):
        return knowledge.import_batch(*context, item.documents)

    @router.post("/knowledge")
    @router.post("/knowledge/{identifier}")
    def save(item: TeamRunbook, identifier: str | None = None, context=Depends(access)):
        return knowledge.save(*context, item, identifier)

    return router
