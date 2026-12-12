"""tmux backend (spec R6); outside tmux the round runs as a detached background process.

Every tmux call passes a list, and the pane command is given as several arguments, so tmux execs it
directly without `sh -c` (tmux(1), "shell-command [argument ...]", verified on tmux 3.7c).
"""

import os
import subprocess
import sys

from xvendor.jobs import JobStore
from xvendor.runner import scrub_env

CARRY = "pane-carry.txt"  # previous round's visible pane text, printed and removed by the next _run


def in_tmux() -> bool:
    return bool(os.environ.get("TMUX"))


def _tmux(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["tmux", *args], capture_output=True, text=True)


def pane_alive(pane: str | None) -> bool:
    """True only for a live pane carrying our @xv mark: tmux reuses pane ids after a server restart."""
    if not pane:
        return False
    proc = _tmux("display-message", "-p", "-t", pane, "#{@xv}")
    return proc.returncode == 0 and proc.stdout.strip() == "1"


def _run_cmd(job: str, n: int) -> list[str]:
    return [sys.executable, "-m", "xvendor", "_run", job, str(n)]


def _background(job: str, n: int, cwd: str) -> None:
    subprocess.Popen(
        _run_cmd(job, n),
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def launch(store: JobStore, job: str, n: int) -> None:
    meta = store.meta(job)
    cwd = meta["cwd"]
    if not in_tmux() or meta["no_pane"]:
        _background(job, n, cwd)
        return

    # a new pane gets the tmux server's environment, not ours: pass ours along (credential-like names dropped,
    # tmux's own pane variables left to tmux) so settings such as HTTPS_PROXY reach the vendor as they do
    # in the background path
    env = []
    for k, v in scrub_env(os.environ).items():
        if k not in ("TMUX", "TMUX_PANE"):
            env += ["-e", f"{k}={v}"]
    env += ["-e", f"XV_DATA={store.jobs.parent}", "-e", "XV_PANE=1"]
    # dropped above as credential-like, but the round has to know which file to hide (isolation._xauthority); the
    # vendor still does not get it: _run scrubs the environment again before starting the CLI
    if xauth := os.environ.get("XAUTHORITY"):
        env += ["-e", f"XAUTHORITY={xauth}"]
    if pane_alive(meta["pane"]):
        # respawn-pane clears the visible screen without moving it into history, so the end of the
        # previous round would be lost when scrolling back; save it for the next _run to print first
        shown = _tmux("capture-pane", "-p", "-e", "-t", meta["pane"]).stdout.rstrip()
        if shown:
            (store.round_dir(job, n) / CARRY).write_text(shown + "\n", encoding="utf-8")
        _tmux("respawn-pane", "-k", "-t", meta["pane"], "-c", cwd, *env, *_run_cmd(job, n))
        return

    # stack all xv panes in one right-hand column: split the caller once (40%), then split the last xv pane
    caller = os.environ.get("TMUX_PANE", "")
    listed = _tmux("list-panes", "-t", caller, "-F", "#{pane_id} #{@xv}").stdout.split("\n")
    marked = [line.split()[0] for line in listed if line.endswith(" 1")]
    split = ["-v", "-t", marked[-1]] if marked else ["-h", "-l", "40%", "-t", caller]
    proc = _tmux("split-window", "-d", *split, "-P", "-F", "#{pane_id}", "-c", cwd, *env, *_run_cmd(job, n))
    if proc.returncode != 0:
        # e.g. "no space for new pane": the job record already exists, so run the round without a pane
        print(
            f"xv: tmux split-window failed ({proc.stderr.strip()}); no pane; follow with: xv watch {job}",
            file=sys.stderr,
        )
        _background(job, n, cwd)
        return
    pane = proc.stdout.strip()
    _tmux("set-option", "-p", "-t", pane, "@xv", "1")
    store.update(job, pane=pane)


def close_pane(pane: str | None) -> None:
    if pane_alive(pane):
        _tmux("kill-pane", "-t", pane)
