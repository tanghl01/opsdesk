"""Run only inside an extracted release during a local rollback rehearsal."""

import hashlib
import json
import re
import sys
from pathlib import Path
from importlib import metadata
from time import time
from unittest.mock import patch


def request(client, method, path, **options):
    return client.request(method, path, **options).raise_for_status()


def stored_evidence(store, event):
    evidence = {}
    for phase, identifier in (("investigation", "result_id"), ("verification", "verification_id")):
        report = store.get_run(event[identifier])
        rows = report["evidence"] if report else []
        displayed = event[phase]["evidence"]
        if (not rows or len(rows) != len(displayed) or any(
                field not in shown or shown[field] != value
                for saved, shown in zip(rows, displayed) for field, value in saved.items())):
            raise ValueError("Event API does not faithfully display stored investigation or verification evidence")
        evidence[phase] = rows
    return evidence


def run(options):
    manifest = json.loads(Path("release_manifest.json").read_text(encoding="utf-8"))
    if manifest["runtime"] != [sys.platform, *sys.version_info[:2]]:
        raise ValueError("Release runtime does not match the installed interpreter")
    for line in Path("requirements.lock.txt").read_text(encoding="utf-8").splitlines():
        name, _, version = line.partition("==")
        if metadata.version(name) != version:
            raise ValueError("Release dependency does not match the installed version: " + name)

    from fastapi.testclient import TestClient
    from triage import web
    from triage.pilot import Identity, load_catalog

    if not Path(web.__file__).resolve().is_relative_to(Path.cwd()):
        raise ValueError("Release imported from outside the extracted package")
    catalog = load_catalog()
    # Inspect the restored copy to choose the test access group for this event.
    with web.store.write() as db:
        row = db.execute("SELECT scope FROM team_event WHERE id=?", (options["event"],)).fetchone()
    scope = next((item for item in catalog.services if row and item.id == row[0]), None)
    if not scope:
        raise ValueError("Event scope absent from restored catalog")
    identity = Identity("rollback-rehearsal", frozenset({min(scope.groups)}), time() + 60)
    operators = getattr(scope, "event_operators", None)
    operator = Identity(identity.subject, identity.groups | ({min(operators)} if operators else set()), identity.expires_at)
    # Do not start the server lifespan or queue workers. The actual route and scope checks still apply.
    client = TestClient(web.app)
    try:
        page = request(client, "GET", "/opsdesk/")
        asset = re.search(r'src="(/opsdesk/assets/[^"]+\.js)"', page.text)
        if not asset or not request(client, "GET", asset.group(1)).content:
            raise ValueError("Packaged UI entry point is invalid")
        readiness = client.get("/healthz")
        if readiness.status_code != 404 and (readiness.status_code != 200 or readiness.json().get("release") != manifest["version"]):
            raise ValueError("Running release failed readiness or version check")
        url = "/api/team/events/" + options["event"]
        with patch.object(web, "check_access_token", return_value=Identity("rehearsal-denied", frozenset(), time() + 60)):
            if client.get(url).status_code != 404:
                raise ValueError("Existing event became visible to an unauthorized group")
        recorded = options.get("recorded")
        with patch.object(web, "check_access_token", return_value=identity):
            event = request(client, "GET", url).json()
            if not event["investigation"]["evidence"] or not event["verification"]["evidence"]:
                raise ValueError("Expected an existing investigated and verified event")
            if options["add"]:
                with patch.object(web, "check_access_token", return_value=operator):
                    recorded = request(client, "POST", "/api/team/events", json={
                        "service": scope.id, "question": "Isolated rollback rehearsal record"}).json()["id"]
            if recorded:
                added = request(client, "GET", "/api/team/events/" + recorded).json()
                if added["service"]["id"] != scope.id or added["state"] != "queued":
                    raise ValueError("Newly acknowledged event did not survive cutover")
        evidence = stored_evidence(web.store, event)
        evidence.update(service_id=scope.id, recovery_status=event["recovery_status"], state=event["state"])
        digest = hashlib.sha256(json.dumps(evidence, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        return {"evidence_sha256": digest, "investigation_records": len(evidence["investigation"]),
                "verification_records": len(evidence["verification"]), "recorded": recorded,
                "authorization": "checked", "frontend": "served",
                "readiness_version": manifest["version"] if readiness.status_code == 200 else None}
    finally:
        client.close()


if __name__ == "__main__":
    print(json.dumps(run(json.load(sys.stdin))))
