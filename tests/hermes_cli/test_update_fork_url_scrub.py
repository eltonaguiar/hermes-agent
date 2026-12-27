"""The "Updating from fork:" line must never print a credential from the origin URL.

origin can be ``https://user:token@github.com/you/hermes-agent.git`` (CI boxes, HTTPS
pat installs). That line goes to stdout and to logs/update.log, so a raw URL would
persist a live token in a file people paste into bug reports.
"""

from __future__ import annotations

import io
from contextlib import redirect_stdout

from hermes_cli import update_cmd


def test_fork_origin_url_is_scrubbed_before_printing(monkeypatch, tmp_path):
    raw_url = "https://eltonaguiar:ghp_FAKEFAKEFAKEFAKEFAKEFAKEFAKE@github.com/eltonaguiar/hermes-agent.git"

    # The checkout needs a .git directory: without one _prepare_git_command takes the
    # ZIP-update path and, on every non-Windows host, exits with "Not a git repository"
    # before it ever reaches the fork URL print. Stubbing sys.platform to "win32" would
    # make this test pass by pretending to be a platform it is not; a real .git keeps the
    # fork-scrub assertion running on the host's actual platform.
    project_root = tmp_path / "hermes-agent"
    (project_root / ".git").mkdir(parents=True)

    class M:
        PROJECT_ROOT = project_root
        _get_origin_url = staticmethod(lambda gc, root: raw_url)

    monkeypatch.setattr(update_cmd, "_m", lambda: M)
    monkeypatch.setattr(update_cmd, "_discard_lockfile_churn", lambda *a, **k: None)
    monkeypatch.setattr(update_cmd, "_normalize_managed_eol", lambda *a, **k: None)
    monkeypatch.setattr(update_cmd, "_ensure_non_trampoline_git", lambda gc: gc)
    monkeypatch.setattr(update_cmd, "_enclosing_repo_of_checkout", lambda gc, root: None)
    monkeypatch.setattr(update_cmd, "_is_fork", lambda url: True)

    buf = io.StringIO()
    with redirect_stdout(buf):
        _prepared = update_cmd._prepare_git_command()

    out = buf.getvalue()
    assert "⚠ Updating from fork:" in out
    assert "https://github.com/eltonaguiar/hermes-agent.git" in out
    assert "ghp_" not in out
    assert "eltonaguiar:" not in out
