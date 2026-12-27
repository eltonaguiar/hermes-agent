"""Retired-session residue: kanban notify subscriptions and cron origins that still
point at a local session whose ``sessions`` row (and policy receipt) are gone.

That residue is what drives the 5 s recovery loop (#155582 / #169556): the kanban
notifier keeps waking a session id that can never be served, and a cron job keeps
delivering into it, so every tick is refused (``storage_unavailable``) and the
cursor is rewound. ``hermes doctor`` used to report such an install as healthy.

READ-ONLY unless ``--fix``: the scan opens ``state.db`` and each board with
``mode=ro`` and never creates, migrates or repairs a store.

The guard for ``--fix`` is the retirement marker, not absence. A session id is
retired when ``state_meta`` holds ``gateway.retired_session.v1.<id>`` (written by
``retire_routes`` in ``persistence/sqlite/conversation/_store/retirement.py``) and
its ``sessions`` row is gone. A *cleared* ``loop:<id>`` record is deliberately NOT
enough: ``clear_loop()`` keeps that record for audit on a live session, and a row
that merely went missing (an old release's delete, a hand-removed row, another
profile's store) must never authorize deleting a user's subscriptions or cron
delivery target. Absent is not retired; absent plus a marker is.
"""

from __future__ import annotations

import contextlib
import json
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

from hermes_cli.doctor_report import Finding, check_info, check_ok, check_warn, doctor_check

# Same literals as the writers: persistence/sqlite/conversation/_store/retirement.py
# (RETIRED_PREFIX) and hermes_cli/loops.py (_META_PREFIX).
RETIRED_PREFIX = "gateway.retired_session.v1."
LOOP_PREFIX = "loop:"

# Platforms whose chat_id IS a local session id. Every other platform's chat id is
# an opaque address in a different identifier space (a Telegram numeric id, a
# Slack channel...), so it is never matched against session ids even if a string
# happened to be equal: removing a live chat's subscription would be a real loss.
LOCAL_SESSION_PLATFORMS = frozenset({"local", "tui"})

# One marker-verified residue row: a notify subscription or a cron job origin.
NotifyRow = dict[str, Any]


@dataclass
class Residue:
    """One scan's findings. ``retired`` is marker-and-row-verified; ``unmarked`` is
    referenced-but-missing WITHOUT a marker and is report-only, never removable."""

    retired: set[str] = field(default_factory=set)
    unmarked: set[str] = field(default_factory=set)
    loops: dict[str, str] = field(default_factory=dict)  # session id -> loop status
    notify: list[NotifyRow] = field(default_factory=list)  # (board, task_id, platform, chat_id, thread_id)
    notify_foreign_profile: int = 0
    cron_jobs: list[dict] = field(default_factory=list)  # jobs whose origin is a retired session
    cron_unmarked: list[dict] = field(default_factory=list)

    def active_loops(self) -> int:
        return sum(1 for status in self.loops.values() if status == "active")

    def has_residue(self) -> bool:
        return bool(self.notify or self.cron_jobs or self.cron_unmarked or self.unmarked or self.loops)


def _connect_ro(path: Path) -> sqlite3.Connection:
    """Read-only connection: doctor is a reader, never a second writer (#103339)."""
    conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    return conn


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def _session_exists(conn: sqlite3.Connection, session_id: str) -> bool:
    return conn.execute("SELECT 1 FROM sessions WHERE id=?", (session_id,)).fetchone() is not None


def _retired_marked_ids(conn: sqlite3.Connection, session_ids: Iterable[str]) -> set[str]:
    """The ids among *session_ids* holding a retirement marker.

    One prefix scan, then a set membership test per candidate: the marker is the
    whole authorization, so it is read from the store, never inferred from the
    caller's assumptions about a chat id.
    """
    wanted = set(session_ids)
    if not wanted:
        return set()
    marked = {key[len(RETIRED_PREFIX):] for (key,) in conn.execute(
        "SELECT key FROM state_meta WHERE key GLOB ?", (RETIRED_PREFIX + "*",))}
    return wanted & marked


def _loop_records(conn: sqlite3.Connection) -> dict[str, str]:
    """``loop:<id>`` -> status for records whose session row is gone (all of them are kept)."""
    out: dict[str, str] = {}
    for key, value in conn.execute("SELECT key, value FROM state_meta WHERE key GLOB ?", (LOOP_PREFIX + "*",)):
        session_id = key[len(LOOP_PREFIX):]
        if not session_id or _session_exists(conn, session_id):
            continue
        try:
            status = str(json.loads(value).get("status") or "unknown")
        except (TypeError, ValueError, AttributeError):
            status = "unreadable"
        out[session_id] = status
    return out


def classify_state(conn: sqlite3.Connection, candidate_ids: Iterable[str]) -> tuple[set[str], set[str]]:
    """``(retired, unmarked)`` for *candidate_ids*: the first has a marker AND no row,
    the second has no row and no marker (report-only)."""
    retired: set[str] = set()
    unmarked: set[str] = set()
    missing = {sid for sid in candidate_ids if sid and not _session_exists(conn, sid)}
    marked = _retired_marked_ids(conn, missing)
    for sid in missing:
        (retired if sid in marked else unmarked).add(sid)
    return retired, unmarked


def _notify_rows(conn: sqlite3.Connection) -> list[NotifyRow]:
    if not _table_exists(conn, "kanban_notify_subs"):
        return []
    return [dict(row) for row in conn.execute(
        "SELECT task_id, platform, chat_id, thread_id, notifier_profile "
        "FROM kanban_notify_subs")]


def classify_notify(rows: Iterable[NotifyRow], retired: set[str], unmarked: set[str],
                    *, profile: str) -> tuple[list[NotifyRow], int]:
    """``(removable, foreign_profile_count)`` for notify rows.

    A row is a candidate only on a local-session platform (``LOCAL_SESSION_PLATFORMS``)
    and only when its chat id is a session id this profile's store knows. Rows
    stamped to another notifier profile are counted, never touched: the kanban
    store is shared across profiles, the sessions are not.
    """
    removable: list[NotifyRow] = []
    foreign = 0
    for row in rows:
        chat_id = str(row.get("chat_id") or "")
        if str(row.get("platform") or "").lower() not in LOCAL_SESSION_PLATFORMS or not chat_id:
            continue
        if chat_id not in retired and chat_id not in unmarked:
            continue
        owner = str(row.get("notifier_profile") or "")
        if owner and owner != profile:
            foreign += 1
            continue
        if chat_id in retired:
            removable.append(row)
    return removable, foreign


def marker_authorizes(conn: sqlite3.Connection, session_id: str) -> bool:
    """True only when *session_id* has a retirement marker AND no live sessions row.

    The one authorization for removal: a missing row alone, or a cleared loop record
    alone, returns False.
    """
    return conn.execute("SELECT 1 FROM state_meta WHERE key=?", (RETIRED_PREFIX + session_id,)).fetchone() is not None \
        and conn.execute("SELECT 1 FROM sessions WHERE id=?", (session_id,)).fetchone() is None


def remove_notify_rows(conn: sqlite3.Connection, rows: Iterable[NotifyRow], *,
                       marker_check) -> int:
    """Delete *rows* only while *marker_check(session_id)* still says the session is
    marker-retired. Returns the number deleted, one write transaction per board.

    The marker is re-read here, after the user's ``--fix`` decision: a session
    recreated (or a store swapped) between the scan and the delete must win over
    the stale scan, so a row whose fence disappeared is kept.
    """
    deleted = 0
    for row in rows:
        chat_id = str(row.get("chat_id") or "")
        if not marker_check(chat_id):
            continue
        cur = conn.execute(
            "DELETE FROM kanban_notify_subs WHERE task_id=? AND platform=? AND chat_id=? AND thread_id=?",
            (row.get("task_id"), row.get("platform"), chat_id, row.get("thread_id") or ""))
        deleted += max(cur.rowcount, 0)
    if deleted:
        conn.commit()
    return deleted


def classify_cron(jobs: Iterable[dict], retired: set[str], unmarked: set[str]) -> tuple[list[dict], list[dict]]:
    """``(retired_origin, unmarked_origin)`` jobs.

    ``origin.chat_id`` is compared as a plain string against the session ids the
    store verified; it is never parsed as a session id (a foreign chat id must
    not raise or resolve to some unrelated session).
    """
    hit: list[dict] = []
    missing: list[dict] = []
    for job in jobs:
        origin = job.get("origin")
        if not isinstance(origin, dict):
            continue
        chat_id = str(origin.get("chat_id") or "")
        platform = str(origin.get("platform") or "").lower()
        if not chat_id or platform not in LOCAL_SESSION_PLATFORMS:
            continue
        if chat_id in retired:
            hit.append(job)
        elif chat_id in unmarked:
            missing.append(job)
    return hit, missing


def origin_cleanup_updates(job: dict) -> dict:
    """The job-file update that removes a dead origin pointer.

    ``origin`` is dropped, and a delivery lane that resolved THROUGH it
    (``deliver`` / ``failure_deliver`` == ``origin``) moves to ``local``: the
    output is still saved and readable with ``hermes cron output``, instead of
    every fire failing against a session that cannot be served. Anything else
    (an explicit platform target) is left alone.
    """
    updates: dict[str, Any] = {"origin": None}
    for lane in ("deliver", "failure_deliver"):
        if str(job.get(lane) or "").strip().lower() == "origin":
            updates[lane] = "local"
    return updates


def _board_paths() -> list[tuple[str, Path]]:
    from hermes_cli.kanban_db_boards import list_boards
    out: list[tuple[str, Path]] = []
    for meta in list_boards(include_archived=False):
        slug = str(meta.get("slug") or "")
        db_path = meta.get("db_path")
        if slug and db_path and Path(db_path).exists():
            out.append((slug, Path(db_path)))
    return out


def scan_residue(state_db: Path, *, hermes_home: Path) -> Residue:
    """Read-only scan of state.db, every kanban board and the cron store."""
    from hermes_constants import profile_name_for_home
    profile = profile_name_for_home(hermes_home) or "default"
    residue = Residue()
    with contextlib.closing(_connect_ro(state_db)) as conn:
        rows: list[NotifyRow] = []
        for board, db_path in _board_paths():
            with contextlib.closing(_connect_ro(db_path)) as board_conn:
                for row in _notify_rows(board_conn):
                    row["board"] = board
                    rows.append(row)
        candidates = {str(r.get("chat_id") or "") for r in rows
                      if str(r.get("platform") or "").lower() in LOCAL_SESSION_PLATFORMS}
        try:
            from cron.jobs import load_jobs
            jobs = load_jobs()
        except Exception:
            jobs = []
        for job in jobs:
            origin = job.get("origin")
            if isinstance(origin, dict) and str(origin.get("platform") or "").lower() in LOCAL_SESSION_PLATFORMS:
                candidates.add(str(origin.get("chat_id") or ""))
        residue.retired, residue.unmarked = classify_state(conn, candidates)
        residue.loops = _loop_records(conn)
        residue.notify, residue.notify_foreign_profile = classify_notify(
            rows, residue.retired, residue.unmarked, profile=profile)
        residue.cron_jobs, residue.cron_unmarked = classify_cron(jobs, residue.retired, residue.unmarked)
    return residue


def _fix_notify(residue: Residue) -> int:
    deleted = 0
    by_board: dict[str, list[NotifyRow]] = {}
    for row in residue.notify:
        by_board.setdefault(str(row.get("board") or ""), []).append(row)
    boards = dict(_board_paths())
    for board, rows in by_board.items():
        db_path = boards.get(board)
        if db_path is None:
            continue
        conn = sqlite3.connect(str(db_path), timeout=5)
        try:
            # The guard is re-read in the deleting connection, at the moment of the
            # delete: a session recreated (or a store swapped) since the scan wins.
            deleted += remove_notify_rows(
                conn, rows, marker_check=lambda sid, conn=conn: marker_authorizes(conn, sid))
        finally:
            conn.close()
    return deleted


def _fix_cron(residue: Residue, state_db: Path) -> list[str]:
    """Clear each dead origin, re-reading both the job and the marker first.

    ``update_job`` takes the store lock on its own, but the decision is re-made here
    against the CURRENT record: a job re-pointed (or session recreated) since the
    scan must not be overwritten by the stale scan.
    """
    from cron.jobs import get_job, update_job
    changed: list[str] = []
    with contextlib.closing(_connect_ro(state_db)) as conn:
        for stale in residue.cron_jobs:
            job_id = str(stale.get("id") or "")
            job = get_job(job_id) if job_id else None
            if not job:
                continue
            origin = job.get("origin") if isinstance(job.get("origin"), dict) else {}
            if not marker_authorizes(conn, str(origin.get("chat_id") or "")):
                continue
            if update_job(job_id, origin_cleanup_updates(job)) is not None:
                changed.append(job_id)
    return changed


@doctor_check("Retired-session residue check skipped", "({e})")
def _check_retired_session_residue(should_fix: bool, f: Finding) -> None:
    """Report loop records, kanban notify subs and cron origins left by retired sessions;
    ``--fix`` removes only what a retirement marker authorizes."""
    from hermes_cli.doctor import HERMES_HOME
    from persistence_assembly import profile_scope, store_location
    state_db = store_location(profile_scope(home=HERMES_HOME))
    if state_db is None or not state_db.exists():
        return
    residue = scan_residue(state_db, hermes_home=HERMES_HOME)
    if not residue.has_residue():
        check_ok("No retired-session residue (loop records, kanban notify subs, cron origins)")
        return
    if residue.loops:
        check_info(f"{len(residue.loops)} loop record(s) for deleted sessions "
                   f"({residue.active_loops()} active; cleared records are kept for audit)")
    if residue.notify:
        boards = sorted({str(r.get("board") or "") for r in residue.notify})
        check_warn(f"{len(residue.notify)} kanban notify subscription(s) point at retired sessions",
                   f"({', '.join(b for b in boards if b) or 'default'} board)")
        if should_fix:
            removed = _fix_notify(residue)
            check_ok(f"Removed {removed} kanban notify subscription(s) of retired sessions")
            f.fixed += removed
        else:
            f.issues.append("Kanban notify subscriptions point at retired sessions — run 'hermes doctor --fix'")
    if residue.notify_foreign_profile:
        check_info(f"{residue.notify_foreign_profile} notify subscription(s) of another profile were left alone")
    if residue.cron_jobs:
        ids = ", ".join(str(j.get("id") or "?") for j in residue.cron_jobs)
        check_warn(f"{len(residue.cron_jobs)} cron job origin(s) point at retired sessions", f"({ids})")
        if should_fix:
            changed = _fix_cron(residue, state_db)
            check_ok(f"Re-pointed {len(changed)} cron job(s) to local delivery")
            f.fixed += len(changed)
        else:
            f.issues.append("Cron origins point at retired sessions — run 'hermes doctor --fix' "
                            "or re-point them with 'hermes cron edit <id> --deliver <target>'")
    if residue.unmarked or residue.cron_unmarked:
        count = len(residue.unmarked) + len(residue.cron_unmarked)
        # Absent is not retired: without the marker, removal is never offered.
        check_warn(f"{count} session id(s) referenced by notify subs or cron are gone with NO retirement marker",
                   "(kept: a missing row alone never authorizes removal)")
        f.manual_issues.append("Review kanban notify subscriptions / cron origins for sessions that no "
                               "longer exist but were never marked retired")
