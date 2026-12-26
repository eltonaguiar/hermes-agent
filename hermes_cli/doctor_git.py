"""Git checkout and update health for ``hermes doctor``.

Answers, read-only and bounded: is this checkout a shallow or partial clone, how many
remote-tracking refs / packs / bytes carry it, are update lock or recovery leftovers sitting
around, and what did the last update cost per stage?

Every git call runs with ``GIT_NO_LAZY_FETCH=1`` and a short timeout: a maintenance query on a
partial clone can otherwise fetch missing objects one at a time and rewrite the object store
while it inspects it (one orphaned ``git rev-list --not --remotes=fork`` wrote 543 packs in 20
minutes on the Windows checkout this was measured on, 2026-12-25).
"""

from __future__ import annotations

import json
import subprocess
from datetime import datetime, timedelta, timezone, UTC
from pathlib import Path

from hermes_cli.doctor_report import Finding, check_info, check_ok, check_warn, doctor_check
from hermes_cli.sizefmt import format_bytes as _human_bytes

# Above this, pruning remote-tracking refs is worth suggesting: update maintenance scans every
# remote-tracking ref. 4384 refs on the 2026-12-25 Windows checkout; `git remote prune origin`
# drops refs whose branch is gone, and `git update-ref -d` trims dead forks.
REMOTE_REF_WARN_THRESHOLD = 500
_GIT_TIMEOUT_SECONDS = 15
# Kept in step with hermes_cli.update_cmd_stash._AUTOSTASH_WARN_AGE_DAYS.
_AUTOSTASH_WARN_AGE_DAYS = 7
_AUTOSTASH_NAME_PREFIX = "hermes-update-autostash-"
_UPDATE_RECORD_NAMES = ("hermes-update.lock", "hermes-commit-graph.lock", "hermes-update-pull.claim")
_INTERRUPTED_PULL_MARKER = "hermes-update-pull"


def _git(git: str, root: Path, *args: str) -> subprocess.CompletedProcess | None:
    """Run one read-only git query with lazy fetching disabled; None on any failure."""
    from hermes_cli._subprocess_compat import NO_LAZY_FETCH_ENV, noninteractive_git_env, windows_hide_flags

    try:
        return subprocess.run(
            [git, *args], cwd=str(root), capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=_GIT_TIMEOUT_SECONDS,
            env={**noninteractive_git_env(), **NO_LAZY_FETCH_ENV},
            creationflags=windows_hide_flags(), check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None


def _git_out(git: str, root: Path, *args: str) -> str:
    result = _git(git, root, *args)
    return (result.stdout or "").strip() if result is not None and result.returncode == 0 else ""


def _read_recorded_pid(path: Path) -> int | None:
    """Owner pid from an update record file: first line is a bare pid (checkout/commit-graph
    locks) or ``pid=N`` (the restore claim). None when unreadable or not a pid."""
    try:
        first = path.read_text(encoding="utf-8-sig", errors="replace").splitlines()[0].strip()
    except (OSError, IndexError):
        return None
    text = first.split("=", 1)[1] if first.startswith("pid=") else first
    return int(text) if text.isdigit() else None


def _pid_alive(pid: int) -> bool:
    """Liveness of an update record's owner via update_lock's own probe (False on any doubt)."""
    try:
        from hermes_cli.update_lock import _pid_alive as alive
        return bool(alive(pid))
    except ImportError:
        return False


def _parse_timestamp(text) -> datetime | None:
    if not isinstance(text, str) or not text:
        return None
    try:
        value = datetime.fromisoformat(text)
    except ValueError:
        return None
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _fmt_span(seconds: float) -> str:
    total = int(max(0.0, seconds))
    if total < 60:
        return f"{total}s"
    if total < 3600:
        return f"{total // 60}m{total % 60:02d}s"
    return f"{total // 3600}h{(total % 3600) // 60:02d}m"


def _last_update_summary(hermes_home: Path) -> dict | None:
    """The last update receipt's stage durations, read from the pointers update writes.

    ``latest-update.json`` is the last update; ``latest.json`` is the last receipt of any kind
    (PM sync included), so it is only used when it is itself an update record.
    """
    directory = hermes_home / "logs" / "update_receipts"
    for name in ("latest-update.json", "latest.json"):
        path = directory / name
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict) or (name == "latest.json" and data.get("kind") != "update"):
            continue
        started, finished = _parse_timestamp(data.get("started_at")), _parse_timestamp(data.get("finished_at"))
        if started is None:
            continue
        summary = {
            "outcome": data.get("outcome") or "unknown",
            "started_at": started,
            "total_s": (finished - started).total_seconds() if finished else None,
            "stages": [],
            "refusal": data.get("refusal"),
        }
        previous = started
        for stage in data.get("stages") or []:
            if not isinstance(stage, dict):
                continue
            at = _parse_timestamp(stage.get("at"))
            if at is None:
                continue
            summary["stages"].append(
                (str(stage.get("name") or "?"), str(stage.get("outcome") or ""), (at - previous).total_seconds()))
            previous = at
        return summary
    return None


def _autostashes(git: str, root: Path) -> tuple[list[str], list[str]]:
    """(all update autostash selectors, the ones older than the updater's warn threshold)."""
    out = _git_out(git, root, "stash", "list", "--format=%gd %s")
    all_entries, stale = [], []
    cutoff = datetime.now(UTC) - timedelta(days=_AUTOSTASH_WARN_AGE_DAYS)
    for line in out.splitlines():
        selector, _, subject = line.strip().partition(" ")
        pos = subject.find(_AUTOSTASH_NAME_PREFIX)
        if pos < 0:
            continue
        all_entries.append(selector)
        stamp = subject[pos + len(_AUTOSTASH_NAME_PREFIX):][:15]
        try:
            when = datetime.strptime(stamp, "%Y%m%d-%H%M%S").replace(tzinfo=UTC)
        except ValueError:
            continue
        if when < cutoff:
            stale.append(f"{selector} {subject[pos:pos + len(_AUTOSTASH_NAME_PREFIX) + 15]}")
    return all_entries, stale


def _update_records(git_dir: Path) -> list[tuple[str, int | None, bool]]:
    """(name, recorded pid, pid alive) for update lock/claim records that still exist."""
    rows = []
    for name in _UPDATE_RECORD_NAMES:
        path = git_dir / name
        if not path.is_file():
            continue
        pid = _read_recorded_pid(path)
        rows.append((name, pid, bool(pid and _pid_alive(pid))))
    return rows


def _pack_counts(git: str, root: Path) -> tuple[int | None, int | None, int | None]:
    """(packs, size-pack bytes, in-pack objects) from one `git count-objects -v`."""
    packs = size_kib = in_pack = None
    for line in _git_out(git, root, "count-objects", "-v").splitlines():
        key, _, value = line.partition(":")
        value = value.strip()
        if not value.isdigit():
            continue
        if key == "packs":
            packs = int(value)
        elif key == "size-pack":
            size_kib = int(value)
        elif key == "in-pack":
            in_pack = int(value)
    return packs, (size_kib * 1024 if size_kib is not None else None), in_pack


def collect_git_update_health(root: Path, hermes_home: Path) -> dict:
    """Gather the checkout/update facts once; :func:`render_git_update_health` renders them."""
    root, hermes_home = Path(root), Path(hermes_home)
    info: dict = {"is_git": (root / ".git").exists(), "git": None}
    if not info["is_git"]:
        return info
    from hermes_platform.resolver.git import resolve_usable_git

    git = resolve_usable_git()
    if not git:
        return info
    info["git"] = git
    info["shallow"] = _git_out(git, root, "rev-parse", "--is-shallow-repository") == "true"
    info["partial_clone"] = bool(_git_out(git, root, "config", "--get-regexp",
                                           r"^remote\..*\.(promisor|partialclonefilter)$"))
    info["remote_refs"] = len([line for line in _git_out(
        git, root, "for-each-ref", "--format=%(refname)", "refs/remotes/").splitlines() if line.strip()])
    info["packs"], info["size_pack_bytes"], info["in_pack"] = _pack_counts(git, root)
    git_dir = root / ".git"
    info["update_records"] = _update_records(git_dir)
    info["interrupted_pull"] = (git_dir / _INTERRUPTED_PULL_MARKER).exists()
    info["autostashes"], info["stale_autostashes"] = _autostashes(git, root)
    info["last_update"] = _last_update_summary(hermes_home)
    return info


def render_git_update_health(info: dict) -> list[tuple[str, str, str]]:
    """Turn :func:`collect_git_update_health` into ``(kind, text, detail)`` rows.

    Kinds: ``ok``, ``info``, ``warn``. Pure formatting (no I/O).
    """
    if not info.get("is_git"):
        return [("info", "Not a git checkout (ZIP install) — no checkout or update health to report", "")]
    if not info.get("git"):
        return [("info", "Git not available — checkout health not checked", "")]
    rows: list[tuple[str, str, str]] = []
    shallow, partial = bool(info.get("shallow")), bool(info.get("partial_clone"))
    refs = info.get("remote_refs")
    if shallow or partial:
        bits = [name for on, name in ((shallow, "shallow (update unshallows it)"),
                                       (partial, "partial clone (blobs fetched on demand)")) if on]
        rows.append(("info", "Checkout: " + ", ".join(bits), ""))
    elif refs is not None and refs > REMOTE_REF_WARN_THRESHOLD:
        rows.append(("warn", f"Checkout: full history, {refs:,} remote-tracking refs",
                      "(update maintenance scans every remote-tracking ref — "
                      "`git remote prune origin` drops deleted ones)"))
    else:
        rows.append(("ok", "Checkout: full history", ""))
    if shallow or partial:
        if refs is not None and refs > REMOTE_REF_WARN_THRESHOLD:
            rows.append(("warn", f"{refs:,} remote-tracking refs",
                          "(update maintenance scans every remote-tracking ref — "
                          "`git remote prune origin` drops deleted ones)"))
    if info.get("packs") is not None:
        detail = f"({info['packs']:,} packs, {info.get('in_pack') or 0:,} objects"
        if info.get("size_pack_bytes") is not None:
            detail += f", {_human_bytes(info['size_pack_bytes'])}"
        rows.append(("info", f"Git object store {detail})", ""))
    for name, pid, alive in info.get("update_records") or ():
        if alive:
            rows.append(("warn", f"An update may be running: {name} names live pid {pid}",
                          "(stop the updater before maintenance operations)"))
        else:
            owner = f"pid {pid} (not running)" if pid else "no live owner"
            rows.append(("info", f"Leftover update record: {name} ({owner})",
                          "— harmless: the kernel releases the lock when its owner exits "
                          "and `hermes update` reclaims it"))
    if info.get("interrupted_pull"):
        rows.append(("warn", "An update was interrupted while moving the checkout",
                      f"(.git/{_INTERRUPTED_PULL_MARKER} is present — run `hermes update` to finish it)"))
    stale = info.get("stale_autostashes") or []
    if stale:
        plural = "y is" if len(stale) == 1 else "ies are"
        shown = ", ".join(stale[:4]) + (", …" if len(stale) > 4 else "")
        rows.append(("warn", f"{len(stale)} leftover update autostash entr{plural} more than "
                      f"{_AUTOSTASH_WARN_AGE_DAYS} days old",
                      f"({shown} — review with `git stash show -p <entry>`, restore with "
                      "`git stash apply <entry>`, discard with `git stash drop <entry>`)"))
    summary = info.get("last_update")
    if summary:
        total = f" in {_fmt_span(summary['total_s'])}" if summary.get("total_s") is not None else ""
        stages = ", ".join(f"{name} {_fmt_span(secs)}" for name, _outcome, secs in summary.get("stages", [])
                             if secs >= 1.0)
        rows.append(("warn" if summary["outcome"] not in ("success", "ok") else "info",
                      f"Last update: {summary['outcome']}{total} "
                      f"(started {summary['started_at'].strftime('%Y-%m-%d %H:%M:%S')} UTC)",
                      f"({stages})" if stages else ""))
        if summary.get("refusal"):
            rows.append(("warn", "Last update was refused", f"({summary['refusal']})"))
    return rows


@doctor_check("")
def check_git_update_health(should_fix: bool, f: Finding) -> None:
    """Report checkout/update health; actionable leftovers land in the summary."""
    from hermes_cli.doctor import HERMES_HOME, PROJECT_ROOT

    info = collect_git_update_health(Path(PROJECT_ROOT), Path(HERMES_HOME))
    for kind, text, detail in render_git_update_health(info):
        if kind == "ok":
            check_ok(text, detail)
        elif kind == "warn":
            check_warn(text, detail)
        else:
            check_info(text + (f" {detail}" if detail else ""))
    if info.get("interrupted_pull"):
        f.manual_issues.append(
            "An update was interrupted while moving the checkout — run `hermes update` to finish it")
    stale = info.get("stale_autostashes") or []
    if stale:
        f.manual_issues.append(
            f"{len(stale)} leftover update autostash entr{'y' if len(stale) == 1 else 'ies'} older than "
            f"{_AUTOSTASH_WARN_AGE_DAYS} days — inspect with `git stash list` and `git stash show -p <entry>`")
