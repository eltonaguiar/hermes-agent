"""The "Updating from fork:" line must never print a credential from the origin URL.

origin can be ``https://user:token@github.com/you/hermes-agent.git`` (CI boxes, HTTPS
pat installs). That line goes to stdout and to logs/update.log, so a raw URL would
persist a live token in a file people paste into bug reports.
"""

from __future__ import annotations

import io
from contextlib import redirect_stdout
from pathlib import Path

from hermes_cli import update_cmd


def test_fork_origin_url_is_scrubbed_before_printing(monkeypatch):
    raw_url = "https://eltonaguiar:ghp_FAKEFAKEFAKEFAKEFAKEFAKEFAKE@github.com/eltonaguiar/hermes-agent.git"

    class M:
        PROJECT_ROOT = Path("C:/fake/hermes-agent")
        _get_origin_url = staticmethod(lambda gc, root: raw_url)

    monkeypatch.setattr(update_cmd, "_m", lambda: M)
    monkeypatch.setattr(update_cmd, "_discard_lockfile_churn", lambda *a, **k: None)
    monkeypatch.setattr(update_cmd, "_normalize_managed_eol", lambda *a, **k: None)
    monkeypatch.setattr(update_cmd, "_ensure_non_trampoline_git", lambda gc: gc)
    monkeypatch.setattr(update_cmd, "_is_fork", lambda url: True)

    buf = io.StringIO()
    with redirect_stdout(buf):
        _prepared = update_cmd._prepare_git_command()

    out = buf.getvalue()
    assert "⚠ Updating from fork:" in out
    assert "https://github.com/eltonaguiar/hermes-agent.git" in out
    assert "ghp_" not in out
    assert "eltonaguiar:" not in out
