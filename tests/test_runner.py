import json
import os
import shutil
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime

import pytest

from xvendor import runner
from xvendor.jobs import JobError, JobStore
from xvendor.vendors.agy import AgyVendor
from xvendor.vendors.codex import CodexVendor

needs_bwrap = pytest.mark.usefixtures("real_bwrap")


@pytest.fixture(autouse=True)
def codex_home(fake_home, monkeypatch, bwrap_unusable):
    """Vendors pass isolation.check against fake_home; without a usable bwrap, wrap becomes a passthrough."""
    if sys.platform != "linux" or bwrap_unusable:
        monkeypatch.setattr(
            runner, "wrap", lambda vendor, argv, tmpdir, writable=None, pidns=True, cwd=None: list(argv)
        )


@pytest.fixture
def store(tmp_path):
    return JobStore(tmp_path / "data")


@pytest.fixture
def env(fakes_dir):
    def make(fixture=None, **extra):
        e = {k: v for k, v in os.environ.items() if not k.startswith("XV_FAKE_")}
        e["PATH"] = f"{fakes_dir}{os.pathsep}{e.get('PATH', '')}"
        if fixture is not None:
            e["XV_FAKE_FIXTURE"] = str(fixture)
        e.update({k: str(v) for k, v in extra.items()})
        return e

    return make


def new_job(store, tmp_path, vendor="codex", timeout=30):
    return store.create(vendor, str(tmp_path), timeout, True, None, "question")


def stop_when_running(store, job):
    def go():
        for _ in range(200):
            if store.meta(job).get("run_pgid"):
                runner.stop(store, job)
                return
            time.sleep(0.05)

    t = threading.Thread(target=go)
    t.start()
    return t


def test_codex_done(store, tmp_path, env, fixture_path):
    job = new_job(store, tmp_path)
    status = runner.run_round(store, job, 1, CodexVendor(), popen_env=env(fixture_path("codex-done")))
    m = store.meta(job)
    rd = store.round_dir(job, 1)
    assert status == "done" == m["status"]
    assert m["rc"] == 0 and type(m["secs"]) is int
    assert m["session"] == "01a126af-a00e-7501-bc5e-5b7215dc60ac"
    assert m["run_pid"] is None and m["run_pgid"] is None
    assert (rd / "events.jsonl").read_bytes() == fixture_path("codex-done").read_bytes()
    assert (rd / "response.md").read_text(encoding="utf-8").startswith("### Data directory paths")


def test_job_cwd_reaches_wrap(store, tmp_path, env, fixture_path, monkeypatch):
    seen = []
    monkeypatch.setattr(
        runner, "wrap", lambda vendor, argv, tmpdir, writable=None, pidns=True, cwd=None: seen.append(cwd) or list(argv)
    )
    job = new_job(store, tmp_path)
    runner.run_round(store, job, 1, CodexVendor(), popen_env=env(fixture_path("codex-done")))
    assert seen == [tmp_path]  # bwrap has to put a job directory under /tmp back


def test_argv_reaches_cli(store, tmp_path, env, fixture_path, monkeypatch):
    # the fake writes argv.json outside the sandbox's writable dirs, so check argv without bwrap
    monkeypatch.setattr(runner, "wrap", lambda vendor, argv, tmpdir, writable=None, pidns=True, cwd=None: list(argv))
    job = new_job(store, tmp_path)
    out = tmp_path / "argv.json"
    runner.run_round(store, job, 1, CodexVendor(), popen_env=env(fixture_path("codex-done"), XV_FAKE_ARGV_OUT=out))
    assert json.loads(out.read_text()) == CodexVendor().build(1, None, "question", None)[1:]


def test_job_without_pidns_reaches_wrap(store, tmp_path, env, fixture_path, monkeypatch):
    seen = []
    monkeypatch.setattr(
        runner,
        "wrap",
        lambda vendor, argv, tmpdir, writable=None, pidns=True, cwd=None: seen.append(pidns) or list(argv),
    )
    job = store.create("codex", str(tmp_path), 30, True, None, "question", pidns=False)
    runner.run_round(store, job, 1, CodexVendor(), popen_env=env(fixture_path("codex-done")))
    assert seen == [False]


def test_background_process_dies_with_round(store, tmp_path, env, fixture_path, monkeypatch):
    pidfile = tmp_path / "bg.pid"
    monkeypatch.setattr(
        runner,
        "wrap",
        lambda vendor, argv, tmpdir, writable=None, pidns=True, cwd=None: [
            "sh",
            "-c",
            f'sleep 60 >/dev/null 2>&1 & echo $! > {pidfile}; exec "$@"',
            "sh",
            *argv,
        ],
    )
    job = new_job(store, tmp_path)
    assert runner.run_round(store, job, 1, CodexVendor(), popen_env=env(fixture_path("codex-done"))) == "done"
    pid = int(pidfile.read_text())
    for _ in range(50):  # killed, then reaped by its new parent
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.1)
    else:
        pytest.fail(f"background process {pid} outlived the round")


def test_nonzero_rc_failed(store, tmp_path, env, fixture_path):
    job = new_job(store, tmp_path)
    status = runner.run_round(store, job, 1, CodexVendor(), popen_env=env(fixture_path("codex-done"), XV_FAKE_RC=1))
    assert status == "failed"
    assert store.meta(job)["rc"] == 1


def test_failed_without_vendor_error_gets_reason(store, tmp_path, env, fixture_path):
    job = new_job(store, tmp_path)
    runner.run_round(store, job, 1, CodexVendor(), popen_env=env(fixture_path("codex-done"), XV_FAKE_RC=3))
    assert store.meta(job)["error"] == "rc 3"


def test_popen_oserror_recorded(store, tmp_path, env, fixture_path, monkeypatch):
    def boom(*a, **kw):
        raise OSError(7, "Argument list too long")

    monkeypatch.setattr(runner.subprocess, "Popen", boom)
    job = new_job(store, tmp_path)
    with pytest.raises(OSError):
        runner.run_round(store, job, 1, CodexVendor(), popen_env=env(fixture_path("codex-done")))
    m = store.meta(job)
    assert m["status"] == "failed"
    assert m["error"].startswith("OSError: ")


def test_turn_failed_is_failed(store, tmp_path, env, fixture_path):
    job = new_job(store, tmp_path)
    assert runner.run_round(store, job, 1, CodexVendor(), popen_env=env(fixture_path("codex-failed"))) == "failed"
    assert store.meta(job)["session"] == "01a1263b-7821-7c52-b722-51a025c3338b"
    assert store.meta(job)["error"].startswith("This content was flagged")


def test_agy_error_recorded_with_rc_zero(store, tmp_path, env):
    fixture = tmp_path / "agy-error.jsonl"
    fixture.write_text(
        '{"event":"init","conversation_id":"c"}\n'
        '{"event":"result","result":{"status":"ERROR","response":"half","error":"The stream was interrupted."}}\n'
    )
    job = new_job(store, tmp_path, vendor="agy")
    assert runner.run_round(store, job, 1, AgyVendor(), popen_env=env(fixture)) == "failed"
    assert store.meta(job)["rc"] == 0
    assert store.meta(job)["error"] == "The stream was interrupted."


def test_timeout(store, tmp_path, env, fixture_path):
    job = new_job(store, tmp_path, timeout=1)
    t0 = time.monotonic()
    status = runner.run_round(store, job, 1, CodexVendor(), popen_env=env(fixture_path("codex-done"), XV_FAKE_DELAY=5))
    assert status == "timeout"
    assert time.monotonic() - t0 < 5
    assert store.meta(job)["rc"] == 143


def test_stop_keeps_session(store, tmp_path, env, fixture_path):
    job = new_job(store, tmp_path)
    store.update(job, session="kept-session")
    t = stop_when_running(store, job)
    status = runner.run_round(store, job, 1, CodexVendor(), popen_env=env(fixture_path("codex-done"), XV_FAKE_DELAY=2))
    t.join()
    m = store.meta(job)
    assert status == "stopped" == m["status"]
    assert m["stop_requested"] is True
    assert m["session"] == "kept-session"


@needs_bwrap
def test_agy_stop_kills_whole_group(store, tmp_path, env, fixture_path):
    job = new_job(store, tmp_path, vendor="agy")
    seen = {}

    def go():
        for _ in range(200):
            if pgid := store.meta(job).get("run_pgid"):
                seen["pgid"] = pgid
                runner.stop(store, job)
                return
            time.sleep(0.05)

    t = threading.Thread(target=go)
    t.start()
    status = runner.run_round(store, job, 1, AgyVendor(), popen_env=env(fixture_path("agy-done"), XV_FAKE_DELAY=2))
    t.join()
    assert status == "stopped"
    with pytest.raises(ProcessLookupError):
        os.killpg(seen["pgid"], 0)


@needs_bwrap
def test_agy_done_through_bwrap(store, tmp_path, env, fixture_path):
    job = new_job(store, tmp_path, vendor="agy")
    assert runner.run_round(store, job, 1, AgyVendor(), popen_env=env(fixture_path("agy-done"))) == "done"
    assert store.meta(job)["session"] == "0a85aca6-fc8a-46bd-9c66-81ccf6534908"


@pytest.mark.parametrize("name, actions", [("codex-done", 1), ("codex-failed", 4)])
def test_on_event_actions(store, tmp_path, env, fixture_path, name, actions):
    job = new_job(store, tmp_path)
    got = []
    runner.run_round(store, job, 1, CodexVendor(), got.append, popen_env=env(fixture_path(name)))
    assert sum(e.kind == "action" for e in got) == actions


def test_exception_marks_failed(store, tmp_path, env, fixture_path):
    class Broken(CodexVendor):
        def result(self, lines):
            raise RuntimeError("boom")

    job = new_job(store, tmp_path)
    with pytest.raises(RuntimeError):
        runner.run_round(store, job, 1, Broken(), popen_env=env(fixture_path("codex-done")))
    assert store.meta(job)["status"] == "failed"


def test_stop_rejects_not_running(store, tmp_path):
    job = new_job(store, tmp_path)
    store.update(job, status="done")
    with pytest.raises(JobError):
        runner.stop(store, job)


def test_stop_rejects_missing_pgid(store, tmp_path):
    job = new_job(store, tmp_path)
    with pytest.raises(JobError, match="try again"):
        runner.stop(store, job)


def test_scrub_env():
    environ = {
        "PATH": "/x",
        "JINA_API_KEY": "a",
        "CLOUDSDK_PROXY_PASSWORD": "b",
        "GITHUB_TOKEN": "c",
        "AWS_SECRET_ACCESS_KEY": "d",
        "MY_CREDENTIALS": "e",
        "OAUTH_THING": "f",
        "XAUTHORITY": "/x/cookie",  # the vendor is not told where the X11 cookie is
        "XV_DATA": "/d",
        "CODEX_HOME": "/c",
        "LC_ALL": "C",
        "EDITOR": "nvim",
    }
    assert set(runner.scrub_env(environ)) == {"PATH", "XV_DATA", "CODEX_HOME", "LC_ALL", "EDITOR"}


def test_scrub_env_drops_git_config_family():
    environ = {
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "a.b",
        "GIT_CONFIG_VALUE_0": "1",
        "GIT_CONFIG_PARAMETERS": "'a.b=1'",
        "PATH": "/x",
        "GIT_EDITOR": "true",
    }
    out = runner.scrub_env(environ)
    assert not any(k.startswith("GIT_CONFIG_") for k in out)
    assert {"PATH", "GIT_EDITOR"} <= set(out)

    if not shutil.which("git"):
        pytest.skip("git not installed")
    env = runner.scrub_env(
        {**os.environ, "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "x.y", "GIT_CONFIG_VALUE_0": "1"}
    )
    r = subprocess.run(["git", "status", "--short"], env=env, cwd=os.path.dirname(__file__), capture_output=True)
    assert r.returncode == 0


def test_nested_git_written_on_failed_round(store, tmp_path, env, fixture_path, monkeypatch):
    monkeypatch.setattr(runner, "wrap", lambda vendor, argv, tmpdir, writable=None, pidns=True, cwd=None: list(argv))
    work = tmp_path / "wt"
    subprocess.run(["git", "init", "-q", str(work)], check=True)
    (work / "sub" / ".git").mkdir(parents=True)
    job = store.create("codex", str(work), 30, True, None, "question", writable=str(work))

    def boom(event):
        raise RuntimeError("display went away")

    with pytest.raises(RuntimeError, match="display went away"):
        runner.run_round(store, job, 1, CodexVendor(), boom, popen_env=env(fixture_path("codex-done")))
    m = store.meta(job)
    assert m["status"] == "failed"
    assert m["nested_git"] == [str(work / "sub" / ".git")]


def test_model_recorded(store, tmp_path, env, fixture_path):
    session = "01a126af-a00e-7501-bc5e-5b7215dc60ac"
    d = tmp_path / "home" / ".codex" / "sessions" / "2026" / "10" / "18"
    d.mkdir(parents=True)
    now = datetime.now(UTC).isoformat()
    ctx = {"timestamp": now, "type": "turn_context", "payload": {"model": "gpt-x", "effort": "low"}}
    (d / f"rollout-x-{session}.jsonl").write_text(json.dumps(ctx) + "\n")
    job = new_job(store, tmp_path)
    got = []
    runner.run_round(store, job, 1, CodexVendor(), got.append, popen_env=env(fixture_path("codex-done")))
    assert store.meta(job)["model"] == "gpt-x | effort low"
    assert [e.text for e in got if e.kind == "model"] == ["gpt-x | effort low"]


def test_model_unknown(store, tmp_path, env, fixture_path):
    job = new_job(store, tmp_path)
    got = []
    runner.run_round(store, job, 1, CodexVendor(), got.append, popen_env=env(fixture_path("codex-done")))
    assert store.meta(job)["model"] is None
    assert [e.text for e in got if e.kind == "model"] == ["unknown"]


def test_requested_model_kept_for_follow_up(store, tmp_path, env, fixture_path, agy_record, monkeypatch):
    monkeypatch.setattr(runner, "wrap", lambda vendor, argv, tmpdir, writable=None, pidns=True, cwd=None: list(argv))
    session = "0a85aca6-fc8a-46bd-9c66-81ccf6534908"
    job = store.create("agy", str(tmp_path), 30, True, None, "question", model="claude-opus-5-5")
    agy_record(session, "Claude Opus 5.5 (Medium)")
    out = tmp_path / "argv.json"
    e = env(fixture_path("agy-done"), XV_FAKE_ARGV_OUT=out)
    assert runner.run_round(store, job, 1, AgyVendor(), popen_env=e) == "done"
    assert store.meta(job)["model"] == "Claude Opus 5.5 (Medium)"
    n = store.new_round(job, "again")
    runner.run_round(store, job, n, AgyVendor(), popen_env=e)
    argv = json.loads(out.read_text(encoding="utf-8"))
    assert argv[argv.index("--model") + 1] == "claude-opus-5-5"
    m = store.meta(job)
    assert (m["model_requested"], m["model"]) == ("claude-opus-5-5", None)  # round 2 left no record of its own
