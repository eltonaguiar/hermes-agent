"""Git checkout / update-health rows in ``hermes doctor`` (hermes_cli.doctor_git).

Covers the 2026-12-25 Windows self-update evidence: a partial clone with thousands of
remote-tracking refs, leftover update lock files with dead owners, old ``hermes-update-autostash-*``
entries, an interrupted pull marker, and the last update receipt's per-stage durations.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from hermes_cli.doctor_git import (
    REMOTE_REF_WARN_THRESHOLD,
    collect_git_update_health,
    render_git_update_health,
)
from hermes_cli.doctor_report import Finding


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(["git", *args], cwd=str(repo), capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def _init_repo(repo: Path) -> Path:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "t")
    _git(repo, "commit", "--allow-empty", "-q", "-m", "c0")
    return repo


def _receipt(home: Path, **data) -> Path:
    directory = home / "logs" / "update_receipts"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "latest-update.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def test_not_a_git_checkout_is_informational_only(tmp_path):
    info = collect_git_update_health(tmp_path / "zip-install", tmp_path / "home")
    rows = render_git_update_health(info)
    assert [kind for kind, *_ in rows] == ["info"]
    assert "ZIP install" in rows[0][1]


def test_clean_full_clone_reports_ok(tmp_path):
    repo = _init_repo(tmp_path / "repo")
    info = collect_git_update_health(repo, tmp_path / "home")
    rows = render_git_update_health(info)
    assert ("ok", "Checkout: full history", "") in rows


def test_remote_ref_count_over_threshold_warns_with_prune_advice(tmp_path):
    repo = _init_repo(tmp_path / "repo")
    # A bare "origin" the repo never fetches from: just refs under refs/remotes/ carry them.
    head = _git(repo, "rev-parse", "HEAD")
    for i in range(REMOTE_REF_WARN_THRESHOLD + 5):
        _git(repo, "update-ref", f"refs/remotes/origin/branch-{i}", head)
    info = collect_git_update_health(repo, tmp_path / "home")
    assert info["remote_refs"] > REMOTE_REF_WARN_THRESHOLD
    rows = render_git_update_health(info)
    assert any(kind == "warn" and "remote-tracking refs" in text and "git remote prune origin" in detail
               for kind, text, detail in rows)


def test_leftover_update_records_name_dead_owner_and_reclaim(tmp_path):
    repo = _init_repo(tmp_path / "repo")
    git_dir = repo / ".git"
    (git_dir / "hermes-update.lock").write_text("999999\n1798253890\nct:1798253887.776\n", encoding="utf-8")
    (git_dir / "hermes-update-pull.claim").write_text("pid=999998\n", encoding="utf-8")
    (git_dir / "hermes-commit-graph.lock").write_text("999997", encoding="utf-8")
    info = collect_git_update_health(repo, tmp_path / "home")
    rows = [r for r in render_git_update_health(info) if "Leftover update record" in r[1]]
    assert len(rows) == 3
    assert all(kind == "info" and "not running" in text for kind, text, _ in rows)
    assert any("hermes-update.lock (pid 999999 (not running))" in text for _, text, _ in rows)
    assert any("hermes-update-pull.claim (pid 999998 (not running))" in text for _, text, _ in rows)


def test_update_record_with_live_pid_warns():
    import os
    info = {
        "is_git": True, "git": "git", "shallow": False, "partial_clone": False, "remote_refs": 3,
        "packs": 1, "size_pack_bytes": 1024, "in_pack": 10, "interrupted_pull": False,
        "autostashes": [], "stale_autostashes": [], "last_update": None,
        "update_records": [("hermes-update.lock", os.getpid(), True)],
    }
    rows = render_git_update_health(info)
    assert any(kind == "warn" and "An update may be running" in text and str(os.getpid()) in text
               for kind, text, _ in rows)


def test_stale_autostashes_are_named_and_recommended(tmp_path):
    repo = _init_repo(tmp_path / "repo")
    (repo / "dirty.txt").write_text("local change\n", encoding="utf-8")
    _git(repo, "add", "dirty.txt")
    _git(repo, "stash", "push", "-q", "-m", "hermes-update-autostash-20261208-181153")
    info = collect_git_update_health(repo, tmp_path / "home")
    assert len(info["autostashes"]) == 1
    assert len(info["stale_autostashes"]) == 1
    rows = render_git_update_health(info)
    assert any(kind == "warn" and "leftover update autostash" in text for kind, text, _ in rows)
    assert any("git stash show -p" in detail for _, _, detail in rows)


def test_interrupted_pull_marker_warns_and_lands_in_finding(tmp_path, monkeypatch):
    repo = _init_repo(tmp_path / "repo")
    home = tmp_path / "home"
    home.mkdir()
    (repo / ".git" / "hermes-update-pull").write_text("abc\n", encoding="utf-8")
    from hermes_cli import doctor
    monkeypatch.setattr(doctor, "PROJECT_ROOT", repo)
    monkeypatch.setattr(doctor, "HERMES_HOME", home)
    from hermes_cli.doctor_git import check_git_update_health
    finding = check_git_update_health(False)
    assert any("interrupted while moving the checkout" in issue for issue in finding.manual_issues)


def test_last_update_receipt_stages_are_summarized(tmp_path):
    repo = _init_repo(tmp_path / "repo")
    home = tmp_path / "home"
    _receipt(home, kind="update", outcome="success",
             started_at="2026-12-26T02:58:24+00:00", finished_at="2026-12-26T03:47:10+00:00",
             stages=[
                 {"name": "plan", "outcome": "success", "at": "2026-12-26T02:58:25+00:00"},
                 {"name": "apply", "outcome": "success", "at": "2026-12-26T03:34:22+00:00"},
                 {"name": "deps", "outcome": "success", "at": "2026-12-26T03:36:25+00:00"},
             ])
    info = collect_git_update_health(repo, home)
    summary = info["last_update"]
    assert summary["outcome"] == "success"
    assert summary["total_s"] > 48 * 60
    stages = {name: secs for name, _outcome, secs in summary["stages"]}
    assert stages["apply"] > 35 * 60 and stages["deps"] == 123
    rows = [r for r in render_git_update_health(info) if r[1].startswith("Last update:")]
    assert rows and rows[0][0] == "info"
    assert "48m46s" in rows[0][1]
    assert "apply 35m57s" in rows[0][2] and "deps 2m03s" in rows[0][2]


def test_latest_json_is_ignored_when_it_is_not_an_update(tmp_path):
    repo = _init_repo(tmp_path / "repo")
    home = tmp_path / "home"
    directory = home / "logs" / "update_receipts"
    directory.mkdir(parents=True)
    (directory / "latest.json").write_text(json.dumps({"kind": "sync", "outcome": "ok",
                                                         "started_at": "2026-12-26T05:07:46+00:00"}),
                                            encoding="utf-8")
    info = collect_git_update_health(repo, home)
    assert info["last_update"] is None


def test_failed_last_update_warns(tmp_path):
    repo = _init_repo(tmp_path / "repo")
    home = tmp_path / "home"
    _receipt(home, kind="update", outcome="failure", refusal="commit_point_refused",
             started_at="2026-12-24T07:08:34+00:00", finished_at="2026-12-24T07:21:44+00:00",
             stages=[])
    rows = render_git_update_health(collect_git_update_health(repo, home))
    assert any(kind == "warn" and text.startswith("Last update: failure") for kind, text, _ in rows)
    assert any(kind == "warn" and "commit_point_refused" in detail for kind, _, detail in rows)


def test_shallow_partial_clone_is_described_but_not_warned(tmp_path):
    info = {"is_git": True, "git": "git", "shallow": True, "partial_clone": True, "remote_refs": 10,
            "packs": 2, "size_pack_bytes": 1024, "in_pack": 10, "interrupted_pull": False,
            "autostashes": [], "stale_autostashes": [], "last_update": None, "update_records": []}
    rows = render_git_update_health(info)
    assert any(kind == "info" and "shallow" in text and "partial clone" in text for kind, text, _ in rows)
    assert not any(kind == "warn" for kind, *_ in rows)
