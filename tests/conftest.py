import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from xvendor import isolation

TESTS = Path(__file__).parent
FIXTURES = TESTS / "fixtures"
FAKES = TESTS / "fakes"
# the same probe `xv start` runs (isolation.pidns_error): where it fails, xv refuses to start a job
BWRAP_PROBE = ["bwrap", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--unshare-pid", "true"]


@pytest.fixture(scope="session")
def bwrap_unusable() -> str | None:
    """Why bwrap cannot start a sandbox here, or None. Being on PATH is not enough: nested inside another
    sandbox, or on a kernel that restricts unprivileged user namespaces, it cannot create a namespace."""
    if shutil.which("bwrap") is None:
        return "bwrap not installed"
    proc = subprocess.run(BWRAP_PROBE, capture_output=True, text=True)
    if proc.returncode == 0:
        return None
    return f"bwrap probe `{' '.join(BWRAP_PROBE)}` failed: {proc.stderr.strip() or f'rc={proc.returncode}'}"


def _need_bwrap(unusable: str | None) -> None:
    """Skip when bwrap is unusable. With CI set the run is meant to have one, so fail instead: a runner image
    that restricts user namespaces would otherwise skip every isolation test and stay green."""
    if unusable is None:
        return
    if os.environ.get("CI"):
        pytest.fail(f"CI is set, so bwrap has to work here: {unusable}", pytrace=False)
    pytest.skip(unusable)


@pytest.fixture
def real_bwrap(bwrap_unusable: str | None) -> None:
    """For tests that run a real bwrap, which only exists on Linux."""
    if sys.platform != "linux":
        pytest.skip("bwrap is Linux-only")
    _need_bwrap(bwrap_unusable)


@pytest.fixture
def codex_isolation(bwrap_unusable: str | None) -> None:
    """For tests whose codex round goes through the real isolation.wrap: bwrap on Linux, no wrapper elsewhere."""
    if sys.platform == "linux":
        _need_bwrap(bwrap_unusable)


@pytest.fixture
def host_dir(real_bwrap):
    """host_dir("home") -> a new directory outside /tmp. Inside bwrap /tmp is an empty tmpfs, so a test whose
    vendor has to see an ordinary host directory (a home, a repository) cannot keep it under pytest's tmp_path."""
    base = Path(tempfile.mkdtemp(prefix="xv-test-", dir="/var/tmp"))
    yield lambda name: Path(tempfile.mkdtemp(prefix=f"{name}-", dir=base))
    shutil.rmtree(base, ignore_errors=True)


@pytest.fixture
def tmp_root(tmp_path, monkeypatch):
    """Make isolation treat a per-test directory as /tmp, for tests that only build the bwrap argv: whether
    pytest's own tmp_path lies under the real /tmp depends on TMPDIR."""
    root = tmp_path / "tmproot"
    root.mkdir()
    monkeypatch.setattr(isolation, "TMP", str(root))
    return root


@pytest.fixture(autouse=True)
def own_config_home(tmp_path, monkeypatch):
    """xv reads the user's list of directories to hide from $XDG_CONFIG_HOME: keep the host's file out of every test."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg-config"))


@pytest.fixture
def hide_dirs(own_config_home):
    """hide_dirs("/a", "# why", "/b") writes those lines to the file xv reads the list from; returns the file."""

    def write(*lines) -> Path:
        file = isolation.hide_dirs_file()
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text("".join(f"{line}\n" for line in lines), encoding="utf-8")
        return file

    return write


@pytest.fixture
def fixture_path():
    """fixture_path("codex-done") -> tests/fixtures/codex-done.jsonl"""
    return lambda name: FIXTURES / f"{name}.jsonl"


@pytest.fixture
def fixture_lines(fixture_path):
    """fixture_lines("codex-done") -> list of lines without trailing newlines"""
    return lambda name: fixture_path(name).read_text(encoding="utf-8").splitlines()


@pytest.fixture
def fakes_dir():
    return FAKES


@pytest.fixture
def fake_home(tmp_path, monkeypatch):
    """HOME with the minimal codex and agy state isolation.check requires, so tests do not read the host's."""
    home = tmp_path / "home"
    (home / ".codex" / "hooks").mkdir(parents=True)
    (home / ".codex" / "config.toml").write_text("")
    agy = home / ".gemini" / "antigravity-cli"
    (agy / "bin").mkdir(parents=True)
    (agy / "builtin").mkdir()
    (agy / "settings.json").write_text("{}")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("CODEX_HOME", raising=False)
    return home


@pytest.fixture
def agy_record(fake_home):
    """agy_record("conv", "Model X") adds one answer to the conversation's database the way agy 1.6.7 does: field 21
    inside field 1 is the model's name. None writes a record without one."""

    def add(session: str, model: str | None) -> None:
        inner = b"\x08\x01" + (b"" if model is None else b"\xaa\x01" + bytes([len(model)]) + model.encode())
        db = fake_home / ".gemini" / "antigravity-cli" / "conversations" / f"{session}.db"
        db.parent.mkdir(exist_ok=True)
        con = sqlite3.connect(db)
        with con:
            con.execute("CREATE TABLE IF NOT EXISTS gen_metadata (idx integer PRIMARY KEY, data blob)")
            idx = con.execute("SELECT count(*) FROM gen_metadata").fetchone()[0]
            con.execute("INSERT INTO gen_metadata VALUES (?, ?)", (idx, b"\x0a" + bytes([len(inner)]) + inner))
        con.close()

    return add
