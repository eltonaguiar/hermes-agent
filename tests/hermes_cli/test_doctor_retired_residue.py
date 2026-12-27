"""Retired-session residue: the marker guard on kanban notify subs and cron origins.

The two cases that matter are the pair: a session WITH a retirement marker has its
rows removed, a session that merely lost its row (a cleared ``loop:`` record, no
marker) keeps them. The rest are the identifier-space controls around that pair.
"""

import sqlite3

from hermes_cli.doctor_residue import (
    RETIRED_PREFIX,
    _loop_records,
    classify_cron,
    classify_notify,
    classify_state,
    marker_authorizes,
    origin_cleanup_updates,
    remove_notify_rows,
)


def _state_db(path, *, sessions=(), markers=(), loops=None):
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY)")
    conn.execute("CREATE TABLE state_meta (key TEXT PRIMARY KEY, value TEXT)")
    conn.executemany("INSERT INTO sessions (id) VALUES (?)", [(s,) for s in sessions])
    conn.executemany("INSERT INTO state_meta (key, value) VALUES (?, ?)",
                     [(RETIRED_PREFIX + s, '{"retired_at": 1}') for s in markers])
    for session_id, status in (loops or {}).items():
        conn.execute("INSERT INTO state_meta (key, value) VALUES (?, ?)",
                     (f"loop:{session_id}", f'{{"status": "{status}"}}'))
    conn.commit()
    return conn


def _board_db(path, rows):
    conn = sqlite3.connect(path)
    conn.execute("""CREATE TABLE kanban_notify_subs (
        task_id TEXT NOT NULL, platform TEXT NOT NULL, chat_id TEXT NOT NULL,
        thread_id TEXT NOT NULL DEFAULT '', user_id TEXT, user_id_alt TEXT, chat_type TEXT,
        notifier_profile TEXT, delivery_mode TEXT NOT NULL DEFAULT 'notify', delivery_metadata TEXT,
        created_at INTEGER NOT NULL, last_event_id INTEGER NOT NULL DEFAULT 0,
        last_ping_event_id INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (task_id, platform, chat_id, thread_id))""")
    conn.executemany(
        "INSERT INTO kanban_notify_subs (task_id, platform, chat_id, thread_id, notifier_profile, created_at) "
        "VALUES (?, ?, ?, ?, ?, 0)", rows)
    conn.commit()
    return conn


def _notify_rows(conn):
    return [dict(task_id=r[0], platform=r[1], chat_id=r[2], thread_id=r[3], notifier_profile=r[4])
            for r in conn.execute(
                "SELECT task_id, platform, chat_id, thread_id, notifier_profile FROM kanban_notify_subs")]


def test_marked_retired_session_subscription_is_removed(tmp_path):
    state = _state_db(tmp_path / "state.db", markers=["s-old"])
    board = _board_db(tmp_path / "kanban.db", [("t_1", "local", "s-old", "", "default")])
    try:
        retired, unmarked = classify_state(state, {"s-old"})
        assert retired == {"s-old"} and unmarked == set()
        removable, foreign = classify_notify(_notify_rows(board), retired, unmarked, profile="default")
        assert len(removable) == 1 and foreign == 0
        removed = remove_notify_rows(board, removable,
                                     marker_check=lambda sid: marker_authorizes(state, sid))
        assert removed == 1
        assert board.execute("SELECT COUNT(*) FROM kanban_notify_subs").fetchone()[0] == 0
    finally:
        state.close()
        board.close()


def test_cleared_but_unmarked_session_subscription_is_kept(tmp_path):
    # clear_loop() keeps a cleared record for audit; it is not a retirement marker.
    state = _state_db(tmp_path / "state.db", loops={"s-gone": "cleared"})
    board = _board_db(tmp_path / "kanban.db", [("t_1", "local", "s-gone", "", "default")])
    try:
        assert _loop_records(state) == {"s-gone": "cleared"}
        retired, unmarked = classify_state(state, {"s-gone"})
        assert retired == set() and unmarked == {"s-gone"}
        removable, _foreign = classify_notify(_notify_rows(board), retired, unmarked, profile="default")
        assert removable == []
        assert remove_notify_rows(board, removable,
                                  marker_check=lambda sid: marker_authorizes(state, sid)) == 0
        assert board.execute("SELECT COUNT(*) FROM kanban_notify_subs").fetchone()[0] == 1
    finally:
        state.close()
        board.close()


def test_live_session_is_not_residue(tmp_path):
    state = _state_db(tmp_path / "state.db", sessions=["s-live"])
    try:
        retired, unmarked = classify_state(state, {"s-live"})
        assert retired == set() and unmarked == set()
    finally:
        state.close()


def test_another_profiles_subscription_is_left_alone(tmp_path):
    state = _state_db(tmp_path / "state.db", markers=["s-old"])
    board = _board_db(tmp_path / "kanban.db", [("t_1", "local", "s-old", "", "coder")])
    try:
        retired, unmarked = classify_state(state, {"s-old"})
        removable, foreign = classify_notify(_notify_rows(board), retired, unmarked, profile="default")
        assert removable == [] and foreign == 1
    finally:
        state.close()
        board.close()


def test_non_local_platform_chat_id_is_never_matched(tmp_path):
    state = _state_db(tmp_path / "state.db", markers=["s-old"])
    board = _board_db(tmp_path / "kanban.db", [("t_1", "telegram", "s-old", "", "default")])
    try:
        retired, unmarked = classify_state(state, {"s-old"})
        removable, _foreign = classify_notify(_notify_rows(board), retired, unmarked, profile="default")
        assert removable == []
    finally:
        state.close()
        board.close()


def test_cron_origin_classified_and_repointed():
    jobs = [
        {"id": "job-origin", "origin": {"platform": "local", "chat_id": "s-old"},
         "deliver": "origin", "failure_deliver": "origin"},
        {"id": "job-explicit", "origin": {"platform": "local", "chat_id": "s-old"},
         "deliver": "telegram"},
        {"id": "job-foreign", "origin": {"platform": "telegram", "chat_id": "s-old"}, "deliver": "origin"},
    ]
    hit, missing = classify_cron(jobs, retired={"s-old"}, unmarked=set())
    assert [j["id"] for j in hit] == ["job-origin", "job-explicit"] and missing == []
    assert origin_cleanup_updates(jobs[0]) == {"origin": None, "deliver": "local", "failure_deliver": "local"}
    assert origin_cleanup_updates(jobs[1]) == {"origin": None}


def test_cron_origin_unmarked_is_report_only():
    jobs = [{"id": "job-gone", "origin": {"platform": "local", "chat_id": "s-gone"}, "deliver": "origin"}]
    hit, missing = classify_cron(jobs, retired=set(), unmarked={"s-gone"})
    assert hit == [] and [j["id"] for j in missing] == ["job-gone"]


def test_cron_origin_cleanup_persists_in_the_job_store(tmp_path):
    from cron import jobs as cron_jobs

    with cron_jobs.use_cron_store(tmp_path):
        job = cron_jobs.create_job(
            "test prompt", "every 1h",
            origin={"platform": "local", "chat_id": "s-old"}, deliver="origin")
        updated = cron_jobs.update_job(job["id"], origin_cleanup_updates(job))
        assert updated is not None
        assert not updated.get("origin")
        assert updated.get("deliver") == "local"
        # The stored record, not just the returned dict.
        assert not cron_jobs.get_job(job["id"]).get("origin")
