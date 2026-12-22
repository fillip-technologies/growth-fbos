"""The notification-settings migration adds a unique key and must never delete old rules to do it."""
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

SERVICE_DIR = Path(__file__).resolve().parents[1]
BEFORE, HEAD = "376db5bdcd66", "head"


def _alembic(db: Path, *args: str) -> subprocess.CompletedProcess:
    env = {**os.environ, "DATABASE_URL": f"sqlite+aiosqlite:///{db}"}
    return subprocess.run(
        [sys.executable, "-m", "alembic", *args], cwd=SERVICE_DIR, env=env, capture_output=True, text=True, timeout=120
    )


def _add_rule(db: Path, rule_id: str, org: str, event: str) -> None:
    with sqlite3.connect(db) as conn:
        conn.execute(
            "insert into notification_rules(id, organization_id, code, event_type, template_code, recipient_selector,"
            " channel_types, urgency, digestible, enabled) values (?, ?, ?, ?, 't', '{}', 'in_app', 'normal', 0, 1)",
            (rule_id, org, f"code-{rule_id}", event),
        )


def _rule_ids(db: Path) -> list[str]:
    with sqlite3.connect(db) as conn:
        return sorted(r[0] for r in conn.execute("select id from notification_rules"))


def test_migration_refuses_duplicate_rules_and_deletes_nothing(tmp_path):
    db = tmp_path / "old.db"
    assert _alembic(db, "upgrade", BEFORE).returncode == 0
    _add_rule(db, "r1", "org-a", "delivery.task.assigned.v1")
    _add_rule(db, "r2", "org-a", "delivery.task.assigned.v1")
    _add_rule(db, "r3", "org-b", "delivery.task.assigned.v1")

    result = _alembic(db, "upgrade", HEAD)

    assert result.returncode != 0
    assert "org-a" in result.stderr and "delivery.task.assigned.v1" in result.stderr
    assert "Nothing was deleted" in result.stderr
    assert _rule_ids(db) == ["r1", "r2", "r3"]

    # After the admin removes the extra rule, the same migration goes through.
    with sqlite3.connect(db) as conn:
        conn.execute("delete from notification_rules where id = 'r2'")
    assert _alembic(db, "upgrade", HEAD).returncode == 0
    assert _rule_ids(db) == ["r1", "r3"]


def test_migration_goes_through_when_rules_are_unique(tmp_path):
    db = tmp_path / "clean.db"
    assert _alembic(db, "upgrade", BEFORE).returncode == 0
    _add_rule(db, "r1", "org-a", "delivery.task.assigned.v1")
    _add_rule(db, "r2", "org-a", "delivery.task.done.v1")
    assert _alembic(db, "upgrade", HEAD).returncode == 0
    assert _rule_ids(db) == ["r1", "r2"]


def _add_channel(db: Path, channel_id: str, org: str, channel_type: str) -> None:
    with sqlite3.connect(db) as conn:
        conn.execute(
            "insert into notification_channels(id, organization_id, channel_type, provider, sender_identity, status)"
            " values (?, ?, ?, 'fake', 'x', 'active')",
            (channel_id, org, channel_type),
        )


def test_channels_migration_refuses_two_channels_of_one_type_and_deletes_nothing(tmp_path):
    db = tmp_path / "channels.db"
    assert _alembic(db, "upgrade", "b2d5f8a31c47").returncode == 0
    _add_channel(db, "c1", "org-a", "whatsapp")
    _add_channel(db, "c2", "org-a", "whatsapp")

    result = _alembic(db, "upgrade", HEAD)

    assert result.returncode != 0
    assert "org-a" in result.stderr and "whatsapp" in result.stderr and "Nothing was deleted" in result.stderr
    with sqlite3.connect(db) as conn:
        assert sorted(r[0] for r in conn.execute("select id from notification_channels")) == ["c1", "c2"]

    with sqlite3.connect(db) as conn:
        conn.execute("delete from notification_channels where id = 'c2'")
    assert _alembic(db, "upgrade", HEAD).returncode == 0
