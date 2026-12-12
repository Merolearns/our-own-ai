"""Backup retention prune selection, offline with a fake listing."""

import importlib.util
from datetime import datetime, timezone
from pathlib import Path

_spec = importlib.util.spec_from_file_location(
    "backup_prune",
    Path(__file__).parent.parent / "deploy" / "backup_prune.py",
)
backup_prune = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(backup_prune)

NOW = datetime(2026, 12, 12, 3, 30, tzinfo=timezone.utc)


def key(ts):
    return f"agent-platform/backups/{ts}/app.db"


def test_prunes_only_backups_older_than_30_days():
    keys = [
        key("20261101T033001Z"),  # 41 days old -> prune
        key("20261111T033001Z"),  # 31 days old -> prune
        key("20261112T033001Z"),  # exactly 30 days -> keep (not < cutoff)
        key("20261212T033001Z"),  # today -> keep
    ]
    assert backup_prune.select_prunable(keys, NOW) == keys[:2]


def test_newest_backup_is_never_pruned():
    # Backups stopped 90 days ago: retention must not erase the last copy.
    keys = [key("20260901T033001Z"), key("20260913T033001Z")]
    assert backup_prune.select_prunable(keys, NOW) == [keys[0]]
    assert backup_prune.select_prunable(keys[:1], NOW) == []


def test_non_backup_keys_are_ignored():
    keys = [
        "agent-platform/backups/20260101T000000Z/notes.txt",
        "agent-platform/backups/not-a-timestamp/app.db",
        "other-prefix/20260101T000000Z/app.db",
        "agent-platform/backups/20261301T033001Z/app.db",  # month 13
        key("20261212T033001Z"),
    ]
    assert backup_prune.select_prunable(keys, NOW) == []


def test_empty_listing_prunes_nothing():
    assert backup_prune.select_prunable([], NOW) == []


def test_retention_window_is_configurable():
    keys = [key("20261201T033001Z"), key("20261212T033001Z")]
    assert backup_prune.select_prunable(keys, NOW, retention_days=7) == [
        keys[0]
    ]
    assert backup_prune.select_prunable(keys, NOW, retention_days=30) == []


def test_main_refuses_without_config(monkeypatch):
    monkeypatch.delenv("BACKUP_R2_ENDPOINT", raising=False)
    monkeypatch.delenv("BACKUP_R2_BUCKET", raising=False)
    assert backup_prune.main([]) == 1


def test_main_dry_run_deletes_nothing(monkeypatch, capsys):
    listing = [key("20261101T033001Z"), key("20261212T033001Z")]
    monkeypatch.setenv("BACKUP_R2_ENDPOINT", "https://example.invalid")
    monkeypatch.setenv("BACKUP_R2_BUCKET", "agent-platform-backups")
    monkeypatch.setattr(
        backup_prune, "list_backup_keys", lambda e, b: listing
    )
    deleted = []
    monkeypatch.setattr(
        backup_prune, "_aws",
        lambda endpoint, *args: deleted.append(args) or "",
    )
    assert backup_prune.main(["--dry-run"]) == 0
    assert deleted == []
    assert "would delete" in capsys.readouterr().out


def test_main_deletes_selected_and_fails_loud(monkeypatch):
    listing = [key("20261101T033001Z"), key("20261212T033001Z")]
    monkeypatch.setenv("BACKUP_R2_ENDPOINT", "https://example.invalid")
    monkeypatch.setenv("BACKUP_R2_BUCKET", "agent-platform-backups")
    monkeypatch.setattr(
        backup_prune, "list_backup_keys", lambda e, b: listing
    )
    deleted = []
    monkeypatch.setattr(
        backup_prune, "_aws",
        lambda endpoint, *args: deleted.append(args) or "",
    )
    assert backup_prune.main([]) == 0
    assert len(deleted) == 1
    assert listing[0] in deleted[0]

    def boom(endpoint, *args):
        raise RuntimeError("r2 unreachable")

    monkeypatch.setattr(backup_prune, "_aws", boom)
    assert backup_prune.main([]) == 1
