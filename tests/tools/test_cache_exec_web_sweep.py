"""cache/exec and cache/web are reaped, not just bounded in lookups.

Covers the 7-day age sweeps (``cleanup_exec_cache`` / ``cleanup_web_cache``), the index-eviction
unlink in ``_save_index``, and the hourly housekeeping wiring that runs them.
"""

import json
import os
import time

import pytest

import tools.code_execution_tool as cet
import tools.web_result_cache as wrc

DAY = 24 * 3600


def _age(path, seconds):
    old = time.time() - seconds
    os.utime(path, (old, old))


# ── cache/exec ───────────────────────────────────────────────────────────

@pytest.fixture
def exec_cache(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    d = tmp_path / "cache" / "exec"
    d.mkdir(parents=True)
    return d


def test_exec_sweep_removes_only_stale_stdout_spills(exec_cache):
    stale = exec_cache / "stdout-aaaa.txt"
    fresh = exec_cache / "stdout-bbbb.txt"
    other = exec_cache / "keep.json"
    for p in (stale, fresh, other):
        p.write_text("x", encoding="utf-8")
    _age(stale, 8 * DAY)
    _age(other, 8 * DAY)
    assert cet.cleanup_exec_cache() == 1
    assert not stale.exists()
    assert fresh.exists()
    assert other.exists()  # only stdout-*.txt spills are swept


def test_exec_sweep_default_window_is_seven_days(exec_cache):
    six_days = exec_cache / "stdout-six.txt"
    eight_days = exec_cache / "stdout-eight.txt"
    for p in (six_days, eight_days):
        p.write_text("x", encoding="utf-8")
    _age(six_days, 6 * DAY)
    _age(eight_days, 8 * DAY)
    assert cet.cleanup_exec_cache() == 1
    assert six_days.exists() and not eight_days.exists()


def test_exec_sweep_missing_dir_is_zero(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "absent"))
    assert cet.cleanup_exec_cache() == 0


# ── cache/web ───────────────────────────────────────────────────────────

@pytest.fixture
def web_cache(tmp_path, monkeypatch):
    d = tmp_path / "cache" / "web"
    d.mkdir(parents=True)
    monkeypatch.setattr(wrc, "_cache_dir", lambda: d)
    monkeypatch.setattr(wrc, "_web_config", dict)
    return d


def test_web_sweep_removes_stale_pages_but_not_the_index(web_cache):
    stale = web_cache / "e.com-1111.cache.md"
    fresh = web_cache / "e.com-2222.cache.md"
    for p in (stale, fresh):
        p.write_text("page", encoding="utf-8")
    _age(stale, 8 * DAY)
    wrc._save_index({"a": {"url": "u", "file": str(stale), "fetched_at": 1},
                     "b": {"url": "u2", "file": str(fresh), "fetched_at": 2}})
    assert wrc.cleanup_web_cache() == 1
    assert not stale.exists()
    assert fresh.exists()
    assert (web_cache / wrc._INDEX_FILENAME).exists()
    # The swept page's index row is dropped too: the index stops naming unreachable files.
    assert set(json.loads((web_cache / wrc._INDEX_FILENAME).read_text())) == {"b"}


def test_web_sweep_default_window_is_seven_days(web_cache):
    six_days = web_cache / "e.com-six.md"
    eight_days = web_cache / "e.com-eight.md"
    for p in (six_days, eight_days):
        p.write_text("page", encoding="utf-8")
    _age(six_days, 6 * DAY)
    _age(eight_days, 8 * DAY)
    assert wrc.cleanup_web_cache() == 1
    assert six_days.exists() and not eight_days.exists()


def test_index_eviction_unlinks_the_evicted_page(web_cache, monkeypatch):
    monkeypatch.setattr(wrc, "_INDEX_MAX_ENTRIES", 2)
    now = time.time()
    index = {}
    for i in range(4):
        page = web_cache / f"e.com-{i}.cache.md"
        page.write_text("page", encoding="utf-8")
        index[f"digest{i}"] = {"url": f"u{i}", "file": str(page), "fetched_at": now + i}
    wrc._save_index(index)
    saved = json.loads((web_cache / wrc._INDEX_FILENAME).read_text())
    assert set(saved) == {"digest2", "digest3"}
    assert not (web_cache / "e.com-0.cache.md").exists()
    assert not (web_cache / "e.com-1.cache.md").exists()
    assert (web_cache / "e.com-2.cache.md").exists()


def test_index_eviction_never_unlinks_outside_the_cache_dir(web_cache, tmp_path, monkeypatch):
    monkeypatch.setattr(wrc, "_INDEX_MAX_ENTRIES", 1)
    victim = tmp_path / "victim.txt"
    victim.write_text("keep me", encoding="utf-8")
    index = {
        "old": {"url": "u", "file": str(victim), "fetched_at": 1},
        "new": {"url": "u2", "file": "", "fetched_at": 2},
    }
    wrc._save_index(index)
    assert victim.exists()  # a tampered index row must not reach outside cache/web


# ── housekeeping wiring ─────────────────────────────────────────────────

def test_housekeeping_runs_exec_and_web_sweeps(monkeypatch):
    from gateway import run_housekeeping_disk as hk

    calls = []

    def fake_chore(label, fn):
        calls.append(label)
        fn()

    def fake(name):
        def _fn(max_age_hours=None):
            calls.append((name, max_age_hours))
            return 0
        return _fn

    import bots.dm_delivery
    import bots.relay
    import gateway.platforms.base
    import gateway.run
    import terminal_backends.local
    import tools.results

    for module, attr in ((gateway.platforms.base, "cleanup_image_cache"),
                         (gateway.platforms.base, "cleanup_document_cache"),
                         (gateway.platforms.base, "cleanup_audio_cache"),
                         (gateway.platforms.base, "cleanup_video_cache"),
                         (gateway.platforms.base, "cleanup_screenshot_cache"),
                         (tools.results, "cleanup_spillover_cache"),
                         (cet, "cleanup_exec_cache"),
                         (wrc, "cleanup_web_cache"),
                         (terminal_backends.local, "cleanup_terminal_temp_cache"),
                         (bots.dm_delivery, "cleanup_bot_dm_cache"),
                         (bots.relay, "cleanup_bot_relay_artifacts")):
        monkeypatch.setattr(module, attr, fake(attr))
    monkeypatch.setattr(gateway.run, "_housekeeping_chore", fake_chore)

    hk.housekeeping_media_caches()

    by_name = {k[0]: k[1] for k in calls if isinstance(k, tuple)}
    assert by_name["cleanup_exec_cache"] is None       # its own 7-day default
    assert by_name["cleanup_web_cache"] is None        # its own 7-day default
    assert by_name["cleanup_spillover_cache"] is None  # session retention window
    assert by_name["cleanup_image_cache"] == 24        # media caches stay at 24h
