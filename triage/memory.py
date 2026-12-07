"""Human-reviewed incident memory stored in a local SQLite database."""

import json
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path
from time import time


class IncidentStore:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self.connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "CREATE TABLE IF NOT EXISTS runs (id TEXT PRIMARY KEY, case_id TEXT, result TEXT, "
                "approved_at TEXT, note TEXT)"
            )
            connection.execute(
                "CREATE TABLE IF NOT EXISTS live_flow (id TEXT PRIMARY KEY, target_job TEXT NOT NULL, "
                "kind TEXT NOT NULL, phase TEXT NOT NULL, state TEXT NOT NULL, started REAL NOT NULL, "
                "updated REAL NOT NULL, tools INTEGER NOT NULL, result_id TEXT)"
            )
            connection.execute("CREATE INDEX IF NOT EXISTS live_flow_kind_started ON live_flow(kind, started)")
            connection.execute(
                "CREATE TABLE IF NOT EXISTS inquiry_checkpoint (id TEXT PRIMARY KEY, revision INTEGER NOT NULL, "
                "context TEXT NOT NULL, state TEXT NOT NULL)"
            )
            connection.execute(
                "CREATE TABLE IF NOT EXISTS flow_identity (id TEXT PRIMARY KEY, scope TEXT, actor TEXT)"
            )
            connection.execute("CREATE INDEX IF NOT EXISTS flow_identity_scope ON flow_identity(scope, id)")
            connection.execute("CREATE TABLE IF NOT EXISTS monitored_flow (id TEXT PRIMARY KEY)")
            connection.execute(
                "CREATE TABLE IF NOT EXISTS flow_event (seq INTEGER PRIMARY KEY AUTOINCREMENT, flow_id TEXT NOT NULL, "
                "event TEXT NOT NULL)"
            )
            connection.execute("CREATE INDEX IF NOT EXISTS flow_event_cursor ON flow_event(flow_id, seq)")
            connection.execute(
                "CREATE TABLE IF NOT EXISTS tool_audit (seq INTEGER PRIMARY KEY AUTOINCREMENT, at REAL NOT NULL, "
                "actor TEXT NOT NULL, flow_id TEXT NOT NULL, scope TEXT NOT NULL, probe TEXT NOT NULL, "
                "datasource TEXT NOT NULL, outcome TEXT NOT NULL, baseline_end REAL, current_end REAL, "
                "target_id TEXT, window_seconds INTEGER, baseline_outcome TEXT, current_outcome TEXT)"
            )
            audit_columns = {column[1] for column in connection.execute("PRAGMA table_info(tool_audit)")}
            if "target_id" not in audit_columns:
                connection.execute("ALTER TABLE tool_audit ADD COLUMN target_id TEXT")
            if "window_seconds" not in audit_columns:
                connection.execute("ALTER TABLE tool_audit ADD COLUMN window_seconds INTEGER")
            if "baseline_outcome" not in audit_columns:
                connection.execute("ALTER TABLE tool_audit ADD COLUMN baseline_outcome TEXT")
            if "current_outcome" not in audit_columns:
                connection.execute("ALTER TABLE tool_audit ADD COLUMN current_outcome TEXT")
            connection.execute("CREATE INDEX IF NOT EXISTS tool_audit_scope_time ON tool_audit(scope, at)")
            connection.execute("CREATE INDEX IF NOT EXISTS tool_audit_flow_cursor ON tool_audit(flow_id,seq)")
            connection.execute(
                "CREATE TABLE IF NOT EXISTS model_audit (id TEXT PRIMARY KEY, inquiry TEXT NOT NULL, flow_id TEXT NOT NULL, "
                "at REAL NOT NULL, phase TEXT NOT NULL, outcome TEXT NOT NULL, seconds REAL, "
                "input_tokens INTEGER, output_tokens INTEGER, estimated_usd REAL)"
            )
            connection.execute("CREATE INDEX IF NOT EXISTS model_audit_inquiry ON model_audit(inquiry)")
            connection.execute("CREATE INDEX IF NOT EXISTS model_audit_flow ON model_audit(flow_id, at)")
            connection.execute("CREATE INDEX IF NOT EXISTS model_audit_pending ON model_audit(at) WHERE outcome='started'")
            connection.execute(
                "CREATE TABLE IF NOT EXISTS team_experience (id TEXT PRIMARY KEY, event_id TEXT NOT NULL, "
                "scope TEXT NOT NULL, scope_revision TEXT NOT NULL, result_id TEXT NOT NULL, verification_id TEXT NOT NULL, "
                "confirmed_at REAL NOT NULL, confirmed_by TEXT NOT NULL, withdrawn_at REAL, withdrawn_by TEXT, "
                "withdrawal_reason TEXT, summary TEXT NOT NULL, conditions TEXT NOT NULL, note TEXT NOT NULL, probes TEXT NOT NULL)"
            )
            connection.execute("CREATE UNIQUE INDEX IF NOT EXISTS team_experience_active ON team_experience(event_id) "
                               "WHERE withdrawn_at IS NULL")
            connection.execute("CREATE INDEX IF NOT EXISTS team_experience_scope ON team_experience(scope, scope_revision, confirmed_at) "
                               "WHERE withdrawn_at IS NULL")
            connection.execute(
                "CREATE TABLE IF NOT EXISTS team_trial_feedback (event TEXT NOT NULL, actor TEXT NOT NULL, outcome TEXT NOT NULL, "
                "manual_steps TEXT NOT NULL, baseline_seconds INTEGER, updated_at REAL NOT NULL, result_id TEXT, verification_id TEXT, "
                "manual_checks INTEGER, recommendation_use TEXT, "
                "PRIMARY KEY(event,actor))"
            )
            feedback_columns = {row[1] for row in connection.execute("PRAGMA table_info(team_trial_feedback)")}
            if "manual_checks" not in feedback_columns:
                connection.execute("ALTER TABLE team_trial_feedback ADD COLUMN manual_checks INTEGER")
            if "recommendation_use" not in feedback_columns:
                connection.execute("ALTER TABLE team_trial_feedback ADD COLUMN recommendation_use TEXT")

    def connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path, timeout=5)

    @contextmanager
    def write(self, guard=None, *, immediate=False):
        with closing(self.connect()) as connection, connection:
            if guard or immediate:
                connection.execute("BEGIN IMMEDIATE")
            if guard:
                guard(connection)
            yield connection

    def save_run(self, run_id: str, case_id: str, result: dict, *, guard=None) -> None:
        with self.write(guard) as connection:
            connection.execute("INSERT INTO runs (id, case_id, result) VALUES (?, ?, ?)",
                               (run_id, case_id, json.dumps(result, ensure_ascii=False)))

    def approve(self, run_id: str, note: str) -> bool:
        with closing(self.connect()) as connection, connection:
            updated = connection.execute(
                "UPDATE runs SET approved_at = CURRENT_TIMESTAMP, note = ? "
                "WHERE id = ? AND approved_at IS NULL",
                (note, run_id),
            )
            return updated.rowcount > 0

    def get_run(self, run_id: str) -> dict | None:
        with closing(self.connect()) as connection:
            row = connection.execute("SELECT result FROM runs WHERE id = ?", (run_id,)).fetchone()
        return {"id": run_id, **json.loads(row[0])} if row else None

    def start_inquiry(self, run_id: str, context: dict, state: dict, *, guard=None) -> None:
        with self.write(guard) as connection:
            connection.execute("INSERT INTO inquiry_checkpoint VALUES (?, 0, ?, ?)",
                               (run_id, json.dumps(context, ensure_ascii=False), json.dumps(state, ensure_ascii=False)))

    def get_inquiry(self, run_id: str) -> dict | None:
        with closing(self.connect()) as connection:
            row = connection.execute("SELECT revision, context, state FROM inquiry_checkpoint WHERE id=?", (run_id,)).fetchone()
        return {"id": run_id, "revision": row[0], "context": json.loads(row[1]), "state": json.loads(row[2])} if row else None

    def claim_inquiry(self, run_id: str, *, guard=None) -> dict:
        with self.write(guard, immediate=True) as connection:
            row = connection.execute("SELECT revision, context, state FROM inquiry_checkpoint WHERE id=?", (run_id,)).fetchone()
            if row is None:
                raise ValueError("没有可继续的调查。可以通过 show 查看已完成的运行。")
            revision = row[0] + 1
            connection.execute("UPDATE inquiry_checkpoint SET revision=? WHERE id=?", (revision, run_id))
            return {"id": run_id, "revision": revision, "context": json.loads(row[1]), "state": json.loads(row[2])}

    def save_inquiry(self, run_id: str, revision: int, state: dict, *, guard=None) -> None:
        with self.write(guard) as connection:
            self.write_inquiry(connection, run_id, revision, state)

    @staticmethod
    def write_inquiry(connection, run_id: str, revision: int, state: dict) -> None:
        updated = connection.execute("UPDATE inquiry_checkpoint SET state=? WHERE id=? AND revision=?",
                                     (json.dumps(state, ensure_ascii=False), run_id, revision))
        if updated.rowcount != 1:
            raise ValueError("这次调查已在另一个会话中继续或结束。")

    def finish_inquiry(self, run_id: str, revision: int, case_id: str, result: dict, *, guard=None) -> None:
        with self.write(guard) as connection:
            removed = connection.execute("DELETE FROM inquiry_checkpoint WHERE id=? AND revision=?", (run_id, revision))
            if removed.rowcount != 1:
                raise ValueError("这次调查已在另一个会话中继续或结束。")
            connection.execute("INSERT INTO runs (id, case_id, result) VALUES (?, ?, ?)",
                               (run_id, case_id, json.dumps(result, ensure_ascii=False)))

    def start_flow(self, flow_id: str, job: str, kind: str, now: float, *, scope=None, actor=None, monitor=True,
                   guard=None, register=None) -> None:
        with self.write(guard) as connection:
            cutoff = now - 7 * 86400
            # Scoped traces belong to team incidents or scoped audits and outlive the live dashboard.
            expired = ("SELECT flow.id FROM live_flow AS flow LEFT JOIN flow_identity AS identity USING(id) "
                       "WHERE flow.updated < ? AND identity.scope IS NULL")
            connection.execute(f"DELETE FROM flow_event WHERE flow_id IN ({expired})", (cutoff,))
            connection.execute(f"DELETE FROM monitored_flow WHERE id IN ({expired})", (cutoff,))
            connection.execute(f"DELETE FROM live_flow WHERE id IN ({expired})", (cutoff,))
            connection.execute("INSERT INTO live_flow VALUES (?, ?, ?, '准备', '进行中', ?, ?, 0, NULL)",
                               (flow_id, job, kind, now, now))
            if scope:
                connection.execute("INSERT INTO flow_identity VALUES (?, ?, ?)", (flow_id, scope, actor))
            if monitor:
                connection.execute("INSERT INTO monitored_flow VALUES (?)", (flow_id,))
            if register:
                register(connection, flow_id)

    def is_monitored_run(self, run_id):
        with closing(self.connect()) as connection:
            return connection.execute(
                "SELECT 1 FROM live_flow JOIN monitored_flow USING(id) WHERE result_id=?", (run_id,)
            ).fetchone() is not None

    def append_flow_event(self, flow_id, event, *, measure_render=False):
        with self.write(immediate=measure_render) as connection:
            self.write_flow_event(connection, flow_id, event, measure_render=measure_render)

    @staticmethod
    def write_flow_event(connection, flow_id, event, *, measure_render=False):
        written_at = None
        if measure_render:
            written_at = time()
            event = {**event, "written_at": written_at}
        cursor = connection.execute("INSERT INTO flow_event(flow_id,event) VALUES (?,?)",
                                    (flow_id, json.dumps(event, ensure_ascii=False)))
        return cursor.lastrowid, written_at

    def audit_tool(self, actor, flow_id, scope, probe, datasource, outcome, baseline_end, current_end, *,
                   target_id=None, window_seconds=None, baseline_outcome=None, current_outcome=None):
        with closing(self.connect()) as connection, connection:
            connection.execute("INSERT INTO tool_audit(at,actor,flow_id,scope,probe,datasource,outcome,baseline_end,current_end,"
                               "target_id,window_seconds,baseline_outcome,current_outcome) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                               (time(), actor, flow_id, scope, probe, datasource, outcome, baseline_end, current_end,
                                target_id, window_seconds, baseline_outcome, current_outcome))

    def start_model_call(self, identifier, inquiry, flow_id, phase, limit, *, guard=None):
        with self.write(guard, immediate=True) as connection:
            used, = connection.execute("SELECT COUNT(*) FROM model_audit WHERE inquiry=?", (inquiry,)).fetchone()
            if used >= limit:
                return False
            connection.execute("INSERT INTO model_audit(id,inquiry,flow_id,at,phase,outcome) VALUES (?,?,?,?,?,'started')",
                               (identifier, inquiry, flow_id, time(), phase))
            return True

    def finish_model_call(self, identifier, outcome, seconds, input_tokens, output_tokens, estimated_usd):
        with self.write() as connection:
            connection.execute("UPDATE model_audit SET outcome=?,seconds=?,input_tokens=?,output_tokens=?,estimated_usd=? "
                               "WHERE id=? AND outcome='started'",
                               (outcome, seconds, input_tokens, output_tokens, estimated_usd, identifier))

    def model_usage(self, flow_ids):
        if not flow_ids:
            return []
        with closing(self.connect()) as connection:
            connection.row_factory = sqlite3.Row
            return [dict(row) for row in connection.execute(
                "SELECT at,phase,outcome,seconds,input_tokens,output_tokens,estimated_usd FROM model_audit "
                "WHERE flow_id IN (SELECT value FROM json_each(?)) ORDER BY at", (json.dumps(flow_ids),)
            )]

    def monitor_flows(self, scopes):
        with closing(self.connect()) as connection:
            connection.row_factory = sqlite3.Row
            predicate = "identity.scope IS NULL" if scopes is None else "identity.scope IN (SELECT value FROM json_each(?))"
            arguments = () if scopes is None else (json.dumps(sorted(scopes)),)
            rows = connection.execute(
                "SELECT flow.*, identity.scope FROM live_flow AS flow JOIN monitored_flow USING(id) "
                "LEFT JOIN flow_identity AS identity ON flow.id=identity.id "
                f"WHERE {predicate} ORDER BY flow.updated DESC LIMIT 40", arguments
            ).fetchall()
        now = time()
        return [{**dict(row), "state": "中断" if row["state"] == "进行中" and row["updated"] < now - 150 else row["state"]}
                for row in rows]

    def monitor_events(self, identifier, after):
        with closing(self.connect()) as connection:
            rows = connection.execute(
                "SELECT seq,event FROM flow_event WHERE flow_id=? AND seq>? ORDER BY seq LIMIT 100",
                (identifier, after)
            ).fetchall()
        return [{"seq": seq, **json.loads(event)} for seq, event in rows]

    def team_flow_events(self, flow_ids):
        events, _ = self.team_flow_page(flow_ids)
        return events

    def team_flow_page(self, flow_ids, after=None):
        if not flow_ids:
            return [], True
        active_flows = json.dumps(flow_ids)
        with closing(self.connect()) as connection:
            append = after is not None and connection.execute(
                "SELECT 1 FROM flow_event WHERE seq=? AND flow_id IN (SELECT value FROM json_each(?))", (after, active_flows)
            ).fetchone() is not None
            rows = connection.execute(
                "SELECT seq,event FROM flow_event WHERE flow_id IN (SELECT value FROM json_each(?)) AND seq>? ORDER BY seq",
                (active_flows, after if append else 0),
            ).fetchall()
        return [{"seq": seq, **json.loads(event)} for seq, event in rows], not append

    def update_flow(self, flow_id: str, job: str, phase: str, state: str, tools: int, result_id: str | None = None,
                    *, guard=None, event=None, measure_render=False, on_event_write=None, checkpoint=None):
        with self.write(guard) as connection:
            if checkpoint:
                checkpoint(connection)
            connection.execute("UPDATE live_flow SET target_job=?, phase=?, state=?, tools=?, result_id=?, updated=? WHERE id=?",
                               (job, phase, state, tools, result_id, time(), flow_id))
            if event is not None:
                seq, written_at = self.write_flow_event(connection, flow_id, event, measure_render=measure_render)
                if on_event_write:
                    return on_event_write(connection, event, seq, written_at)

    def flow_metrics(self, now: float) -> list[dict]:
        with closing(self.connect()) as connection:
            connection.row_factory = sqlite3.Row
            rows = connection.execute(
                "SELECT status.*, runs.result FROM (SELECT live_flow.*, ROW_NUMBER() OVER (PARTITION BY target_job, kind "
                "ORDER BY (state='进行中' AND updated >= ?) DESC, updated DESC, live_flow.rowid DESC) AS position "
                "FROM live_flow JOIN monitored_flow USING(id)) AS status LEFT JOIN runs ON runs.id=status.result_id WHERE status.position=1",
                (now - 150,),
            ).fetchall()
        return [{**dict(row), "state": "中断" if row["state"] == "进行中" and row["updated"] < now - 150 else row["state"],
                 "result": json.loads(row["result"]) if row["result"] else None} for row in rows]

    def dashboard_data(self) -> tuple[list[tuple], list[tuple]]:
        with closing(self.connect()) as connection, connection:
            connection.execute("BEGIN")
            live_runs = "SELECT result_id FROM monitored_flow JOIN live_flow USING(id) WHERE result_id IS NOT NULL"
            totals = connection.execute(
                "SELECT json_extract(result, '$.status'), json_extract(result, '$.planner'), COUNT(*) "
                f"FROM runs WHERE id IN ({live_runs}) GROUP BY 1, 2"
            ).fetchall()
            latest = connection.execute(
                "SELECT labels.case_label, runs.result FROM ("
                "  SELECT CASE WHEN case_id LIKE 'snapshot:%' THEN 'snapshot' ELSE case_id END AS case_label, "
                f"  MAX(rowid) AS latest_row FROM runs WHERE id IN ({live_runs}) GROUP BY case_label"
                ") AS labels JOIN runs ON runs.rowid = labels.latest_row"
            ).fetchall()
        return totals, [(name, json.loads(result)) for name, result in latest]

    def recall(self, case_id: str | None = None) -> list[dict]:
        condition = " AND case_id = ?" if case_id else ""
        with closing(self.connect()) as connection:
            rows = connection.execute(
                f"SELECT id, case_id, result, approved_at, note FROM runs WHERE approved_at IS NOT NULL"
                f"{condition} ORDER BY approved_at DESC, rowid DESC LIMIT 12",
                (case_id,) if case_id else (),
            ).fetchall()
        return [
            {"id": run_id, "case_id": case, "summary": json.loads(result)["summary"],
             "approved_at": approved, "note": note}
            for run_id, case, result, approved, note in rows
        ]
