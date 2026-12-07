"""Activate only monitoring targets delegated by the deployment administrator."""

import os
import sqlite3
from contextlib import closing
from hashlib import sha256
from time import time

from fastapi import APIRouter, Depends, HTTPException
from pydantic import Field

from .desk_sources import ALERTS
from .ops_catalog import PROBES
from .pilot import Config, base_catalog, enrollment_database, enrollment_rows, merge_enrollments
from .redaction import redact
from .team_onboarding import intake_signature
from .team_routing import delivery_revision


class Registration(Config):
    profile: str = Field(pattern=r"^[a-zA-Z0-9_.-]{1,48}$")
    target: str = Field(pattern=r"^[a-zA-Z0-9_.-]{1,80}$")
    name: str = Field(min_length=1, max_length=120)
    revision: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")


def authorized_profiles(catalog, identity):
    return {item.id: item for item in catalog.enrollment_profiles
            if time() < identity.expires_at and identity.groups & item.registration_groups}


def setup_check(profile, target):
    if not os.getenv(profile.token_env):
        return "请联系管理员配置告警接收器凭据。"
    try:
        if not target.binding.url():
            return "请联系管理员配置指标数据源地址。"
        target.binding.headers()
    except ValueError:
        return "请联系管理员核对指标地址、只读凭据或租户。"
    return None


def registration_revision(profile, target_id, scope):
    receiver = profile.receiver({target_id: scope})
    return sha256((intake_signature(scope) + delivery_revision(receiver)).encode()).hexdigest()


def target_summary(profile, key, target, scopes):
    scope = profile.scope(key, target.name)
    return {"id": key, "name": target.name, "scope": scope.id, "source": target.source,
            "registered": scope.id in scopes, "issue": setup_check(profile, target),
            "revision": registration_revision(profile, key, scope),
            "alert_labels": {label: redact(value) for label, value in target.labels.items()},
            "window": profile.alert_investigation.window, "baseline_offset": profile.alert_investigation.baseline_offset,
            "recovery": [{"probe": rule.probe, "title": PROBES[rule.probe].title, "unit": PROBES[rule.probe].unit,
                          "minimum": rule.min_value, "maximum": rule.max_value, "samples_title": PROBES[rule.sample_probe].title,
                          "min_samples": rule.min_samples, "per_instance": rule.per_instance,
                          "min_traffic_ratio": rule.min_traffic_ratio} for rule in scope.recovery]}


def create_enrollment_router(access):
    router = APIRouter(prefix="/enrollment")

    @router.get("")
    def choices(context=Depends(access)):
        catalog, identity = context
        scopes = {scope.id for scope in catalog.services}
        return {"profiles": [
            {"id": profile.id, "name": profile.name, "provider": ALERTS[profile.provider][0],
             "targets": [target_summary(profile, key, target, scopes) for key, target in profile.targets.items()]}
            for profile in authorized_profiles(catalog, identity).values()
        ]}

    @router.post("")
    def register(payload: Registration, context=Depends(access)):
        catalog, identity = context
        name = payload.name.strip()
        if not name:
            raise HTTPException(422, "请输入服务名称。")
        profile = authorized_profiles(catalog, identity).get(payload.profile)
        if not profile or payload.target not in profile.targets:
            raise HTTPException(404, "接入配置不存在或当前身份无权登记。")
        issue = setup_check(profile, profile.targets[payload.target])
        if issue:
            raise HTTPException(409, issue)
        try:
            with closing(sqlite3.connect(enrollment_database(), timeout=5)) as db, db:
                db.execute("BEGIN IMMEDIATE")
                if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name IN ('runs','team_event')").fetchone():
                    raise HTTPException(409, "服务登记需要独立的数据库文件，请检查部署配置。")
                catalog = base_catalog()
                profile = authorized_profiles(catalog, identity).get(payload.profile)
                if not profile or payload.target not in profile.targets:
                    raise HTTPException(404, "接入配置已变化，请刷新后重试。")
                if payload.revision:
                    preview_scope = profile.scope(payload.target, profile.targets[payload.target].name)
                    if payload.revision != registration_revision(profile, payload.target, preview_scope):
                        raise HTTPException(409, "目标的告警或取证配置已变化，请刷新配置并核对后再登记。")
                issue = setup_check(profile, profile.targets[payload.target])
                if issue:
                    raise HTTPException(409, issue)
                scope = profile.scope(payload.target, name)
                if any(item.id == scope.id for item in catalog.services):
                    raise HTTPException(409, "此目标已在服务目录登记。")
                db.execute("CREATE TABLE IF NOT EXISTS team_enrollment (profile TEXT NOT NULL, target TEXT NOT NULL, "
                           "name TEXT NOT NULL, actor TEXT NOT NULL, registered_at REAL NOT NULL, "
                           "PRIMARY KEY(profile,target))")
                rows = enrollment_rows(db)
                key = (profile.id, payload.target)
                if key in rows and rows[key] != name:
                    raise HTTPException(409, "此目标刚被登记，请刷新服务目录。")
                if key not in rows:
                    merge_enrollments(catalog, {**rows, key: name})
                    db.execute("INSERT INTO team_enrollment VALUES (?,?,?,?,?)",
                               (*key, name, identity.subject, time()))
                return {"id": scope.id, "name": name, "receiver": profile.receiver_id}
        except (OSError, sqlite3.Error) as error:
            raise HTTPException(503, "登记状态暂时无法写入，请联系管理员检查目录存储。") from error
        except ValueError as error:
            raise HTTPException(409, "接入配置存在冲突，请联系管理员校验目录。") from error

    return router
