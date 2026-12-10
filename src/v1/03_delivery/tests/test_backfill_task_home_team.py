"""`scripts/backfill_task_home_team.py`: teamless tasks take their assignee's home team (dry-run vs --apply)."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading
from urllib.parse import parse_qs, urlparse
import uuid

from sqlalchemy import create_engine

from database.base import Base
from models.task import Task
from models.task_template import TaskType

SCRIPT = Path(__file__).resolve().parents[4] / "scripts" / "backfill_task_home_team.py"


def _run(db_url: str, identity_url: str, org_id: str, *extra: str) -> dict:
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "--delivery-db-url", db_url, "--identity-url", identity_url,
         "--internal-token", "tok", "--organization-id", org_id, "--json", *extra],
        check=True, capture_output=True, text=True,
    )
    return json.loads(proc.stdout)


def test_teamless_tasks_take_the_assignees_home_team(tmp_path: Path):
    org_id = str(uuid.uuid4())
    sales, other = str(uuid.uuid4()), str(uuid.uuid4())
    sales_path = f"/root/{sales}/"
    shruti, sakshi, teamless_person, gone = (str(uuid.uuid4()) for _ in range(4))

    db_file = tmp_path / "delivery.db"
    db_url = f"sqlite:///{db_file}"
    engine = create_engine(db_url)
    Base.metadata.create_all(engine, tables=[TaskType.__table__, Task.__table__])
    engine.dispose()

    tt_id = str(uuid.uuid4())
    own, call, given_team, no_home, inactive, unassigned = (str(uuid.uuid4()) for _ in range(6))
    conn = sqlite3.connect(db_file)
    conn.execute(
        "INSERT INTO task_types (id, organization_id, code, name, category, requires_review) VALUES (?, ?, 'task', 'Task', 'general', 0)",
        (tt_id, org_id),
    )
    rows = [
        (own, "TSK-1", None, shruti, shruti, 1),          # her own -> Sales, stays personal
        (call, "TSK-2", None, sakshi, sakshi, 1),         # a logged call -> Sales
        (given_team, "TSK-3", other, sakshi, None, 0),    # has a team -> untouched
        (no_home, "TSK-4", None, teamless_person, None, 0),  # no home team -> unresolved
        (inactive, "TSK-5", None, gone, gone, 1),         # not in identity -> unresolved
        (unassigned, "TSK-6", None, None, None, 0),       # nobody to take a team from -> skipped
    ]
    for tid, code, unit, assignee, creator, personal in rows:
        conn.execute(
            """INSERT INTO tasks (id, organization_id, code, source, title, owning_unit_id, assignee_user_id, created_by,
                personal, task_type_id, priority, status, review_round, logged_minutes, progress_pct, attributes,
                version, created_at, updated_at)
               VALUES (?, ?, ?, 'manual', 'T', ?, ?, ?, ?, ?, 'p3', 'open', 0, 0, 0, '{}', 1, '2026-01-01', '2026-01-01')""",
            (tid, org_id, code, unit, assignee, creator, personal, tt_id),
        )
    conn.commit()
    conn.close()

    people = [
        {"id": shruti, "name": "Shruti", "home_unit_id": sales},
        {"id": sakshi, "name": "Sakshi", "home_unit_id": sales},
        {"id": teamless_person, "name": "New joiner", "home_unit_id": None},
    ]

    class _Identity(BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002
            return

        def do_GET(self):  # noqa: N802
            parsed = urlparse(self.path)
            qs = parse_qs(parsed.query)
            if parsed.path == "/api/identity/v1/internal/people":
                body = {"data": people}
            elif parsed.path == "/api/identity/v1/internal/org-units":
                body = {"data": [{"id": sales, "path": sales_path}] if sales in qs.get("unit_id", []) else []}
            else:
                self.send_response(404)
                self.end_headers()
                return
            raw = json.dumps(body).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Identity)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    identity_url = f"http://127.0.0.1:{server.server_port}"
    try:
        dry = _run(db_url, identity_url, org_id)
        assert dry["apply"] is False
        assert dry["totals"] == {"tasks_scanned": 4, "updates": 2, "unresolved": 2}
        assert {u["code"] for u in dry["updates"]} == {"TSK-1", "TSK-2"}
        conn = sqlite3.connect(db_file)
        assert conn.execute("SELECT owning_unit_id FROM tasks WHERE id = ?", (own,)).fetchone()[0] is None
        conn.close()

        applied = _run(db_url, identity_url, org_id, "--apply")
        assert applied["totals"]["updates"] == 2
        conn = sqlite3.connect(db_file)
        for tid in (own, call):
            unit, origin, path, personal = conn.execute(
                "SELECT owning_unit_id, origin_unit_id, scope_path, personal FROM tasks WHERE id = ?", (tid,)
            ).fetchone()
            assert (unit, origin, path, personal) == (sales, sales, sales_path, 1)
        assert conn.execute("SELECT owning_unit_id FROM tasks WHERE id = ?", (given_team,)).fetchone()[0] == other
        assert conn.execute("SELECT owning_unit_id FROM tasks WHERE id = ?", (no_home,)).fetchone()[0] is None
        conn.close()

        # A second run finds only what it can't place.
        again = _run(db_url, identity_url, org_id)
        assert again["totals"] == {"tasks_scanned": 2, "updates": 0, "unresolved": 2}
    finally:
        server.shutdown()
