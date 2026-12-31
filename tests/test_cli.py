import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import time

import pytest

from xvendor import cli, isolation, runner
from xvendor.jobs import JOB_ID_RE, JobStore
from xvendor.vendors.codex import CodexVendor

needs_bwrap = pytest.mark.usefixtures("real_bwrap")
# the user's list of directories to hide is applied by bwrap, so xv reads it on Linux only
HIDE_LINE = (
    r"extra hidden directories: none \(\S+/xvendor/hide-dirs does not exist\)\n" if sys.platform == "linux" else ""
)


@pytest.fixture
def data(tmp_path):
    return tmp_path / "data"


@pytest.fixture
def xv(xv_no_round, codex_isolation):
    """Run `python -m xvendor` against the fake vendor CLIs, for tests whose round has to run: the subprocess
    builds the real sandbox, so these skip where it cannot start."""
    return xv_no_round


@pytest.fixture
def xv_no_round(data, fakes_dir, fixture_path, tmp_path):
    """xv without the sandbox requirement, for commands that stop before a round runs."""
    base = {k: v for k, v in os.environ.items() if not k.startswith(("XV_", "TMUX"))}
    home = tmp_path / "home"
    (home / ".codex" / "hooks").mkdir(parents=True)
    (home / ".codex" / "config.toml").write_text("")
    agy = home / ".gemini" / "antigravity-cli"
    (agy / "bin").mkdir(parents=True)
    (agy / "builtin").mkdir()
    (agy / "settings.json").write_text("{}")
    base.pop("CODEX_HOME", None)
    base.update(
        HOME=str(home),
        XV_DATA=str(data),
        PATH=f"{fakes_dir}{os.pathsep}{base.get('PATH', '')}",
        XV_FAKE_FIXTURE=str(fixture_path("codex-done")),
    )

    def run(*args, **env):
        e = {**base, **{k: str(v) for k, v in env.items()}}
        return subprocess.run(
            [sys.executable, "-m", "xvendor", *args], capture_output=True, text=True, env=e, cwd=tmp_path, timeout=60
        )

    return run


def make_worktree(tmp_path, name="wt"):
    main = tmp_path / f"main-{name}"
    ident = ["-c", "user.name=t", "-c", "user.email=t@x"]
    subprocess.run(["git", "init", "-q", str(main)], check=True)
    (main / "a.txt").write_text("a\n")
    subprocess.run(["git", "-C", str(main), "add", "a.txt"], check=True)
    subprocess.run(["git", "-C", str(main), *ident, "commit", "-q", "-m", "init"], check=True)
    subprocess.run(["git", "-C", str(main), "worktree", "add", "-q", f"../{name}", "-b", f"lane-{name}"], check=True)
    return tmp_path / name


def start(xv, vendor="codex", **env):
    proc = xv("start", vendor, "-m", "question", "--no-pane", **env)
    assert proc.returncode == 0, proc.stderr
    job = proc.stdout.strip()
    assert JOB_ID_RE.fullmatch(job)
    return job


def test_start_without_pane_hints_watch(xv):
    proc = xv("start", "codex", "-m", "q", "--no-pane")
    job = proc.stdout.strip()
    assert JOB_ID_RE.fullmatch(job)
    assert f"xv watch {job}" in proc.stderr


def test_start_wait_codex(xv):
    job = start(xv)
    proc = xv("wait", job)
    assert proc.returncode == 0, proc.stderr
    assert re.fullmatch(r"status=done round=1 secs=\d+ response=\S+/round-1/response\.md\n", proc.stdout)
    assert xv("show", job).stdout.startswith("### Data directory paths")


def test_show_reports_vendor_error(xv, fixture_path):
    job = start(xv, XV_FAKE_FIXTURE=fixture_path("codex-failed"))
    assert xv("wait", job).returncode == 1
    proc = xv("show", job)
    assert proc.stdout.startswith("Found a possible way around the restriction")
    assert "xv: round 1 failed: This content was flagged" in proc.stderr


def test_show_failed_round_exits_1(xv, fixture_path):
    job = start(xv, XV_FAKE_FIXTURE=fixture_path("codex-failed"))
    xv("wait", job)
    proc = xv("show", job)
    assert proc.returncode == 1
    assert re.search(r"^xv: round 1 failed \(rc \d+\)$", proc.stderr, re.M)
    assert proc.stdout.startswith("Found a possible way around the restriction")


def test_show_done_round_exits_0_silently(xv):
    job = start(xv)
    assert xv("wait", job).returncode == 0
    proc = xv("show", job)
    assert proc.returncode == 0
    assert proc.stderr == ""


@needs_bwrap
def test_start_wait_agy(xv, fixture_path):
    job = start(xv, "agy", XV_FAKE_FIXTURE=fixture_path("agy-done"))
    proc = xv("wait", job)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.startswith("status=done round=1 ")
    assert xv("show", job).stdout == "layout test 2\n\n"


@pytest.mark.skipif(sys.platform != "linux", reason="bwrap probe is Linux-only")
def test_start_refuses_when_pidns_unavailable(xv_no_round, data, tmp_path):
    # stands in for bwrap inside a Docker container that masks parts of /proc
    fake = tmp_path / "dockerbin"
    fake.mkdir()
    (fake / "bwrap").write_text(
        '#!/bin/sh\necho "bwrap: Can\'t mount proc on /newroot/proc: Operation not permitted" >&2\nexit 1\n'
    )
    (fake / "bwrap").chmod(0o755)
    path = f"{fake}{os.pathsep}{os.environ['PATH']}"
    proc = xv_no_round("start", "codex", "-m", "q", "--no-pane", PATH=path)
    assert proc.returncode == 2
    for want in ("Can't mount proc", "systempaths=unconfined", "XV_NO_PIDNS=1"):
        assert want in proc.stderr
    assert not (data / "jobs").exists() or not any((data / "jobs").iterdir())


@pytest.mark.skipif(sys.platform != "linux" or shutil.which("bwrap") is None, reason="only bwrap has a private /tmp")
def test_start_refuses_tmp_itself_as_cwd(xv_no_round, data):
    proc = xv_no_round("start", "codex", "-m", "q", "--no-pane", "--cwd", "/tmp")
    assert proc.returncode == 2
    assert "/tmp cannot be the job's directory" in proc.stderr
    assert not (data / "jobs").exists() or not any((data / "jobs").iterdir())


@pytest.mark.skipif(sys.platform != "linux" or shutil.which("bwrap") is None, reason="only bwrap has a private /tmp")
def test_start_refuses_write_dir_or_its_repo_under_tmp_with_a_socket(xv_no_round, data, tmp_path):
    if not tmp_path.is_relative_to("/tmp"):
        pytest.skip("pytest's temporary directory is not under /tmp")
    wt = make_worktree(tmp_path)
    common = tmp_path / "main-wt" / ".git"
    for sock, top, role in (
        (wt / "s", wt, "the --write directory"),
        (common / "s", common, "the repository of the --write directory"),
    ):
        os.mknod(sock, stat.S_IFSOCK | 0o600)
        # --cwd wins over --write, and /usr is not under /tmp: only the checks on DIR and its repository can refuse
        proc = xv_no_round("start", "codex", "-m", "q", "--no-pane", "--write", wt, "--cwd", "/usr")
        assert proc.returncode == 2
        assert f"{top} cannot be {role}: it holds the unix socket {sock}" in proc.stderr
        sock.unlink()
    assert not (data / "jobs").exists() or not any((data / "jobs").iterdir())


@needs_bwrap
def test_start_without_pidns_runs_read_only(xv, data):
    job = start(xv, XV_NO_PIDNS=1)
    assert xv("wait", job).stdout.startswith("status=done round=1 ")
    assert json.loads((data / "jobs" / job / "meta.json").read_text())["pidns"] is False


def test_start_without_pidns_refuses_write(xv_no_round, tmp_path):
    proc = xv_no_round("start", "codex", "-m", "q", "--no-pane", "--write", make_worktree(tmp_path), XV_NO_PIDNS=1)
    assert proc.returncode == 2
    assert "--write needs a pid namespace" in proc.stderr


def test_ask_resumes_session(xv, tmp_path):
    job = start(xv)
    assert xv("wait", job).returncode == 0
    argv_out = tmp_path / "home" / ".codex" / "argv.json"  # writable state dir inside bwrap
    proc = xv("ask", job, "-m", "again", XV_FAKE_ARGV_OUT=argv_out)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout == f"{job} round-2\n"
    assert xv("wait", job).stdout.startswith("status=done round=2 ")
    argv = json.loads(argv_out.read_text())
    assert "resume" in argv
    assert argv[-2:] == ["01a126af-a00e-7501-bc5e-5b7215dc60ac", "again"]


def test_stop_then_ask(xv, data):
    job = start(xv, XV_FAKE_DELAY=1)
    events = data / "jobs" / job / "round-1" / "events.jsonl"
    for _ in range(100):  # wait for thread.started so the round has a session to keep
        if events.exists() and events.read_text():
            break
        time.sleep(0.1)
    proc = xv("stop", job[-4:])
    assert proc.returncode == 0, proc.stderr
    proc = xv("wait", job)
    assert proc.returncode == 1
    assert proc.stdout.startswith("status=stopped round=1 ")
    assert xv("ask", job, "-m", "go on").returncode == 0
    assert xv("wait", job).stdout.startswith("status=done round=2 ")


def test_run_killed_by_sighup_cleans_up(xv, data, fakes_dir, fixture_path, tmp_path):
    # what closing a pane mid-round does to `xv _run`
    job = start(xv, XV_FAKE_DELAY=30)
    meta_path = data / "jobs" / job / "meta.json"
    for _ in range(100):
        meta = json.loads(meta_path.read_text())
        if meta.get("run_pgid"):
            break
        time.sleep(0.1)
    pgid = meta["run_pgid"]
    os.kill(meta["run_pid"], signal.SIGHUP)
    for _ in range(100):
        meta = json.loads(meta_path.read_text())
        if meta["status"] != "running":
            break
        time.sleep(0.1)
    assert meta["status"] == "failed"
    assert meta["run_pgid"] is None
    with pytest.raises(ProcessLookupError):  # the vendor CLI's group is gone too
        os.killpg(pgid, 0)


def test_last4_resolves(xv):
    job = start(xv)
    assert xv("wait", job[-4:]).returncode == 0
    assert xv("show", job[-4:], "1").stdout.startswith("### Data directory paths")


def test_ask_rejected_while_running(xv):
    job = start(xv, XV_FAKE_DELAY=1)
    proc = xv("ask", job, "-m", "x")
    assert proc.returncode == 2
    assert proc.stderr.startswith("xv: ")
    xv("stop", job)


@pytest.mark.parametrize(
    "args, env",
    [
        (["start", "codex", "-m", "x", "--no-pane", "--timeout", "a[$(id)0]"], {}),
        (["close", "../../x"], {}),
        (["start", "codex", "-m", "x", "--no-pane", "--profile", "../x"], {}),
        (["start", "codex", "-m", "x", "--no-pane", "--model", "claude-opus-5-5-high"], {}),
        (["start", "agy", "-m", "x", "--no-pane", "--model", " "], {}),
        (["ask", "JOB", "-m", "x", "--model", "claude-opus-5-5-high"], {}),
        (["list"], {"XV_DATA": "/tmp/a'b\"c"}),
        (["show", "JOB", "x"], {}),
        (["wait", "ffff"], {}),
        (["ask", "JOB", "-m", "x", "--cwd", "/tmp"], {}),
    ],
)
def test_bad_input_rc2(xv, data, args, env):
    job = start(xv)
    xv("wait", job)
    if job.endswith("ffff"):
        pytest.skip("random suffix collision")
    proc = xv(*[job if a == "JOB" else a for a in args], **env)
    assert proc.returncode == 2
    assert proc.stderr.startswith("xv: ")
    assert sorted(p.name for p in (data / "jobs").iterdir()) == [job]  # nothing new created


def test_list_format(xv):
    a = start(xv)
    xv("wait", a)
    proc = xv("list")
    assert proc.returncode == 0
    assert re.fullmatch(rf"{a}  codex  r1  done  \d+  -\n", proc.stdout)


def test_list_hides_old_finished_jobs(xv, data):
    old, new = start(xv), start(xv)
    xv("wait", old)
    xv("wait", new)
    week_ago = time.time() - 7 * 86400
    os.utime(data / "jobs" / old / "meta.json", (week_ago, week_ago))
    listed = xv("list").stdout
    assert new in listed and old not in listed
    assert old in xv("list", "--all").stdout


def test_start_write_sets_meta(xv, data, tmp_path):
    work = make_worktree(tmp_path)
    proc = xv("start", "codex", "-m", "q", "--no-pane", "--write", work)
    assert proc.returncode == 0, proc.stderr
    meta = json.loads((data / "jobs" / proc.stdout.strip() / "meta.json").read_text())
    assert (meta["mode"], meta["writable"], meta["cwd"]) == ("write", str(work.resolve()), str(work.resolve()))
    xv("wait", proc.stdout.strip())
    assert f"write:{work.resolve()}" in xv("list").stdout


def test_run_reports_nested_git(xv, data, tmp_path):
    work = make_worktree(tmp_path)
    (work / "sub" / ".git").mkdir(parents=True)
    job = xv("start", "codex", "-m", "q", "--no-pane", "--write", work).stdout.strip()
    xv("wait", job)
    meta = json.loads((data / "jobs" / job / "meta.json").read_text())  # same read as the one wait saw: no polling
    assert meta["nested_git"] == [str(work.resolve() / "sub" / ".git")]
    assert "nested git" in xv("show", job).stderr


def test_wait_reports_nested_git(xv, data, tmp_path):
    work = make_worktree(tmp_path)
    (work / "sub" / ".git").mkdir(parents=True)
    job = xv("start", "codex", "-m", "q", "--no-pane", "--write", work).stdout.strip()
    proc = xv("wait", job)
    assert "status=done" in proc.stdout
    assert "nested git repositories" in proc.stderr
    assert json.loads((data / "jobs" / job / "meta.json").read_text())["nested_git"]


@pytest.mark.parametrize("command", ["wait", "show", "_run"])
def test_nested_git_warning_escapes_control_chars(command, data, tmp_path, monkeypatch, capsys):
    import argparse

    from xvendor import cli
    from xvendor.jobs import JobStore

    # a vendor in write mode picks this directory name: ESC, CR, LF, a C1 CSI and a bidi override
    path = "/w/目錄/a\x1b[2Kb\rc\nxv: fake\x9b\u202e\\d/.git"
    store = JobStore(data)
    job = store.create("codex", str(tmp_path), 60, True, None, "q", str(tmp_path))
    (store.round_dir(job, 1) / "response.md").write_text("ok\n", encoding="utf-8")
    store.update(job, status="done", secs=1, nested_git=[path])
    # in-process and without text-mode pipes, which would turn a raw CR into LF; no bwrap or tmux involved
    monkeypatch.setattr(cli.runner, "run_round", lambda *a, **k: None)
    monkeypatch.setattr(cli.signal, "signal", lambda *a: None)
    monkeypatch.delenv("XV_PANE", raising=False)
    monkeypatch.delenv("FORCE_COLOR", raising=False)  # Rich's own colour codes would count as control characters
    cli.COMMANDS[command](store, argparse.Namespace(job=job, round=1 if command == "_run" else None, timeout=None))
    cap = capsys.readouterr()
    text = cap.out + cap.err
    assert not [c for c in text if c != "\n" and not c.isprintable()]
    assert "\nxv: fake" not in text
    assert r"/w/目錄/a\x1b[2Kb\rc\nxv: fake\x9b\u202e\\d/.git" in text.replace("\n", "")  # the pane may wrap lines


def test_start_write_refuses_gitlinks(xv_no_round, tmp_path):
    main = tmp_path / "main-wt"
    ident = ["-c", "user.name=t", "-c", "user.email=t@x"]
    subprocess.run(["git", "init", "-q", str(main)], check=True)
    (main / "a.txt").write_text("a\n")
    subprocess.run(["git", "-C", str(main), "add", "a.txt"], check=True)
    sha = "1" * 40
    subprocess.run(["git", "-C", str(main), "update-index", "--add", "--cacheinfo", f"160000,{sha},sub"], check=True)
    subprocess.run(["git", "-C", str(main), *ident, "commit", "-q", "-m", "init"], check=True)
    subprocess.run(["git", "-C", str(main), "worktree", "add", "-q", "../wt", "-b", "lane"], check=True)
    proc = xv_no_round("start", "codex", "-m", "q", "--no-pane", "--write", tmp_path / "wt")
    assert proc.returncode == 2
    assert "submodule" in proc.stderr


def test_ask_refuses_gitlinks_added_between_rounds(xv, data, tmp_path):
    work = make_worktree(tmp_path)
    job = xv("start", "codex", "-m", "q", "--no-pane", "--write", work).stdout.strip()
    assert xv("wait", job).returncode == 0
    sha = subprocess.run(
        ["git", "-C", str(work), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    ).stdout.strip()
    subprocess.run(["git", "-C", str(work), "update-index", "--add", "--cacheinfo", f"160000,{sha},sub"], check=True)
    assert xv("ask", job, "-m", "again").returncode == 0
    proc = xv("wait", job)
    assert proc.returncode == 1
    meta = json.loads((data / "jobs" / job / "meta.json").read_text())
    assert meta["status"] == "failed"
    assert "gitlinks" in meta["error"]
    assert "gitlinks" in (data / "jobs" / job / "round-2" / "stderr.log").read_text()
    assert "gitlinks" in proc.stderr


def test_start_write_refuses_second_writer(xv, tmp_path):
    work = make_worktree(tmp_path)
    first = xv("start", "codex", "-m", "q", "--no-pane", "--write", work, XV_FAKE_DELAY=30)
    assert first.returncode == 0, first.stderr
    second = xv("start", "codex", "-m", "q", "--no-pane", "--write", work)
    assert second.returncode == 2
    assert f"another job is still writing {work.resolve()}: {first.stdout.strip()}" in second.stderr
    xv("stop", first.stdout.strip())


def test_ask_rejects_write(xv, tmp_path):
    job = start(xv)
    xv("wait", job)
    proc = xv("ask", job, "-m", "again", "--write", make_worktree(tmp_path))
    assert proc.returncode == 2
    assert "ask only takes" in proc.stderr


def test_start_write_missing_dir(xv_no_round, tmp_path):
    proc = xv_no_round("start", "codex", "-m", "q", "--no-pane", "--write", tmp_path / "nope")
    assert proc.returncode == 2
    assert f"xv: --write does not exist: {tmp_path / 'nope'}" in proc.stderr


def test_start_write_refuses_git_dir(xv_no_round, tmp_path):
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    proc = xv_no_round("start", "codex", "-m", "x", "--no-pane", "--write", repo)
    assert proc.returncode == 2
    assert "git worktree add" in proc.stderr


def test_start_write_refuses_separate_git_dir(xv_no_round, tmp_path):
    subprocess.run(
        ["git", "init", "-q", "--separate-git-dir", str(tmp_path / "sep.git"), str(tmp_path / "sepwt")], check=True
    )
    proc = xv_no_round("start", "codex", "-m", "x", "--no-pane", "--write", tmp_path / "sepwt")
    assert proc.returncode == 2
    assert "git worktree add" in proc.stderr


def test_start_write_refuses_plain_dir(xv_no_round, tmp_path):
    (tmp_path / "plain").mkdir()
    proc = xv_no_round("start", "codex", "-m", "x", "--no-pane", "--write", tmp_path / "plain")
    assert proc.returncode == 2
    assert "git worktree add" in proc.stderr


def test_start_write_refuses_hidden_or_state_dir(xv_no_round, tmp_path):
    for rel in (".codex", ".ssh"):
        base = tmp_path / "home" / rel
        base.mkdir(parents=True, exist_ok=True)
        d = make_worktree(base)
        proc = xv_no_round("start", "codex", "-m", "x", "--no-pane", "--write", d)
        assert proc.returncode == 2, proc.stderr
        assert "hides" in proc.stderr


def test_ask_refuses_when_other_writer_running(xv, tmp_path):
    wt = make_worktree(tmp_path)
    a = xv("start", "codex", "-m", "q", "--no-pane", "--write", wt).stdout.strip()
    assert xv("wait", a).returncode == 0
    b = xv("start", "codex", "-m", "q", "--no-pane", "--write", wt, XV_FAKE_DELAY=30)
    assert b.returncode == 0, b.stderr
    proc = xv("ask", a, "-m", "x")
    assert proc.returncode == 2
    assert "another job is still writing" in proc.stderr
    xv("stop", b.stdout.strip())


def test_doctor_ok(xv):
    proc = xv("doctor", "codex", XV_FAKE_RUN_PROMPT=1)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert re.fullmatch(r"codex  ok  \d+s\n" + HIDE_LINE, proc.stdout)


@pytest.fixture
def doctor_in_process(fake_home, fakes_dir, fixture_path, monkeypatch):
    """cli._doctor("codex") against the fake codex without bwrap, so the reply check runs where no sandbox can."""
    monkeypatch.setattr(isolation, "pidns_error", lambda: None)
    monkeypatch.setattr(runner, "wrap", lambda vendor, argv, tmpdir, writable=None, pidns=True, cwd=None: list(argv))
    monkeypatch.setenv("PATH", f"{fakes_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("XV_FAKE_FIXTURE", str(fixture_path("codex-done")))
    return lambda: cli._doctor("codex")[0]


def test_doctor_passes_when_the_command_ran(doctor_in_process, monkeypatch):
    monkeypatch.setenv("XV_FAKE_RUN_PROMPT", "1")
    assert doctor_in_process() is None


def test_doctor_does_not_accept_a_bare_number(doctor_in_process, monkeypatch):
    # replies that report a failure carry numbers of their own ("os error 30")
    inode_only = f"{sys.executable} -c \"import os; print(os.stat('{cli.DOCTOR_PROBE}').st_ino)\""
    monkeypatch.setattr(cli, "DOCTOR_PROMPT", f"Run: {inode_only}")
    monkeypatch.setenv("XV_FAKE_RUN_PROMPT", "1")
    assert doctor_in_process().startswith("the round finished but the shell command did not run")


def test_doctor_does_not_accept_the_inode_inside_a_longer_number(doctor_in_process, monkeypatch):
    longer = f"{sys.executable} -c \"import os; print('7%d %s' % (os.stat('{cli.DOCTOR_PROBE}').st_ino, '{cli.DOCTOR_PROBE}'))\""
    monkeypatch.setattr(cli, "DOCTOR_PROMPT", f"Run: {longer}")
    monkeypatch.setenv("XV_FAKE_RUN_PROMPT", "1")
    assert doctor_in_process().startswith("the round finished but the shell command did not run")


def test_doctor_fails_when_the_round_is_done_but_no_command_ran(doctor_in_process):
    problem = doctor_in_process()
    assert problem.startswith("the round finished but the shell command did not run")
    assert "### Data directory paths" in problem


def test_doctor_reports_vendor_error(xv, fixture_path):
    proc = xv("doctor", "codex", XV_FAKE_FIXTURE=fixture_path("codex-failed"))
    assert proc.returncode == 1
    assert proc.stdout.startswith("codex  FAIL")
    assert "This content was flagged" in proc.stdout


def test_doctor_missing_cli(xv_no_round, hide_dirs):
    proc = xv_no_round("doctor", "agy", PATH="/usr/bin:/bin")
    assert proc.returncode == 1
    assert re.fullmatch(r"agy    FAIL  0s  agy not found on PATH\n" + HIDE_LINE, proc.stdout)
    # this vendor stopped before reading the user's list: the last line is the only place a broken one shows
    file = hide_dirs("# daemons", "relative/dir")
    proc = xv_no_round("doctor", "agy", PATH="/usr/bin:/bin")
    bad = f"extra hidden directories: error: {file}:2: 'relative/dir' is not an absolute path\n"
    assert (proc.returncode, proc.stdout, proc.stderr) == (
        1,
        "agy    FAIL  0s  agy not found on PATH\n" + (bad if sys.platform == "linux" else ""),
        "",
    )


def test_doctor_lets_an_error_after_the_vendor_started_through(fake_home, fakes_dir, fixture_path, monkeypatch):
    # only a round that never started the vendor is a one-line FAIL about the sandbox
    monkeypatch.setattr(isolation, "check", lambda vendor: None)
    monkeypatch.setattr(isolation, "pidns_error", lambda: None)
    monkeypatch.setattr(runner, "wrap", lambda vendor, argv, tmpdir, writable=None, pidns=True, cwd=None: list(argv))
    monkeypatch.setenv("PATH", f"{fakes_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("XV_FAKE_FIXTURE", str(fixture_path("codex-done")))

    class Broken(CodexVendor):
        def result(self, lines):
            raise RuntimeError("boom")

    monkeypatch.setattr(cli, "vendor_for", lambda name: Broken())
    with pytest.raises(RuntimeError, match="^boom$"):
        cli._doctor("codex")


@pytest.mark.skipif(sys.platform != "linux", reason="xv reads the list of directories to hide on Linux only")
def test_start_and_ask_refuse_a_hide_dirs_file_they_cannot_apply(xv_no_round, data, tmp_path, hide_dirs):
    cwd = tmp_path / "job"
    cwd.mkdir()
    file = hide_dirs("# daemons", "relative/dir")
    proc = xv_no_round("start", "codex", "-m", "x", "--no-pane", "--cwd", cwd)
    assert (proc.returncode, proc.stderr) == (2, f"xv: {file}:2: 'relative/dir' is not an absolute path\n")
    hide_dirs("", cwd)
    proc = xv_no_round("start", "codex", "-m", "x", "--no-pane", "--cwd", cwd)
    assert (proc.returncode, proc.stderr) == (2, f"xv: {file}:2: {cwd} would hide {cwd}, the job's directory\n")
    assert not (data / "jobs").exists()  # neither start made a job
    # a job that ran before the file went wrong: ask stops before it makes the next round
    store = JobStore(data)
    job = store.create("codex", str(cwd), 60, True, None, "q")
    store.update(job, status="done", session="s1")
    proc = xv_no_round("ask", job, "-m", "again")
    assert (proc.returncode, proc.stderr) == (2, f"xv: {file}:2: {cwd} would hide {cwd}, the job's directory\n")
    assert store.meta(job)["round"] == 1 and not (data / "jobs" / job / "round-2").exists()


def test_doctor_reports_a_hide_dirs_file_it_cannot_apply_in_one_line(fake_home, fakes_dir, monkeypatch, hide_dirs):
    # in process and with the real wrap(): it raises before any bwrap is run, so this needs no sandbox
    monkeypatch.setattr(isolation.sys, "platform", "linux")
    monkeypatch.setattr(isolation.shutil, "which", lambda name: "/usr/bin/bwrap")
    monkeypatch.setattr(isolation, "pidns_error", lambda: None)
    monkeypatch.setenv("PATH", f"{fakes_dir}{os.pathsep}{os.environ['PATH']}")
    file = hide_dirs("/nonexistent/xv-test", str(fake_home / ".codex" / "config.toml"))
    problem, secs = cli._doctor("codex")
    assert (problem, secs) == (
        f"{file}:2: {fake_home / '.codex' / 'config.toml'} is not a directory; list the directory that holds it",
        0,
    )


@pytest.mark.skipif(sys.platform != "linux", reason="xv reads the list of directories to hide on Linux only")
def test_doctor_prints_what_the_hide_dirs_file_adds(tmp_path, monkeypatch, capsys, hide_dirs):
    monkeypatch.setattr(cli, "_doctor", lambda vendor: (None, 3))
    args = cli.build_parser().parse_args(["doctor", "codex"])

    def last_line() -> str:
        assert cli.cmd_doctor(None, args) == 0
        out = capsys.readouterr().out.splitlines()
        assert out[0] == "codex  ok  3s" and len(out) == 2
        return out[1]

    file = isolation.hide_dirs_file()
    assert last_line() == f"extra hidden directories: none ({file} does not exist)"
    hide_dirs("# nothing yet")
    assert last_line() == f"extra hidden directories: none from {file}"
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    hide_dirs(a, tmp_path / "typo", b)
    assert (
        last_line() == f"extra hidden directories: 2 from {file}: {a}, {b}; listed but not found: {tmp_path / 'typo'}"
    )
    # a file xv cannot apply: the last line says why whether or not a vendor line does, and claims nothing hidden
    hide_dirs("relative")
    why = f"{file}:1: 'relative' is not an absolute path"
    monkeypatch.setattr(cli, "_doctor", lambda vendor: (why, 0))
    assert cli.cmd_doctor(None, args) == 1
    assert capsys.readouterr().out == f"codex  FAIL  0s  {why}\nextra hidden directories: error: {why}\n"


def test_list_empty(xv_no_round):
    proc = xv_no_round("list")
    assert (proc.returncode, proc.stdout) == (0, "")


def test_watch_finished_round(xv):
    job = start(xv)
    xv("wait", job)
    proc = xv("watch", job)
    assert proc.returncode == 0
    assert "run    sed -n '1,240p' src/app/paths.py" in proc.stdout
    assert "done | " in proc.stdout and f"xv show {job[-4:]}" in proc.stdout


def test_run_prints_carry_first(xv, data):
    job = start(xv)
    xv("wait", job)
    carry = data / "jobs" / job / "round-1" / "pane-carry.txt"
    carry.write_text("PREVIOUS ROUND TAIL\n")
    proc = xv("_run", job, "1")
    assert proc.stdout.startswith("PREVIOUS ROUND TAIL\n")
    assert "codex | " in proc.stdout
    assert not carry.exists()


def test_readonly_data_dir_message(xv, data):
    data.mkdir()
    data.chmod(0o500)
    try:
        proc = xv("start", "codex", "-m", "x", "--no-pane")
    finally:
        data.chmod(0o700)
    assert proc.returncode == 1
    assert proc.stderr.startswith("xv: ")
    assert "Traceback" not in proc.stderr


def test_erofs_hint(monkeypatch, capsys, tmp_path):
    import errno
    from xvendor import cli

    def boom(store, args):
        raise OSError(errno.EROFS, "Read-only file system", str(tmp_path))

    monkeypatch.setitem(cli.COMMANDS, "list", boom)
    monkeypatch.setenv("XV_DATA", str(tmp_path))
    monkeypatch.setattr(sys, "argv", ["xv", "list"])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert err.startswith("xv: ") and "excludedCommands" in err


def test_run_scrubs_env(xv, tmp_path):
    out = tmp_path / "home" / ".codex" / "env.txt"  # writable state dir inside bwrap
    job = start(xv, XV_FAKE_ENV_OUT=out, XV_PROBE_TOKEN="1")
    assert xv("wait", job).returncode == 0
    names = {line.split("=", 1)[0] for line in out.read_text(encoding="utf-8").splitlines()}
    assert "XV_PROBE_TOKEN" not in names
    assert "PATH" in names
