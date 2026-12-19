import os
import re
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

from xvendor import isolation
from xvendor.isolation import UnsupportedPlatform, wrap

needs_bwrap = pytest.mark.usefixtures("real_bwrap")
# for tests that only build the bwrap argv: wrap() looks bwrap up on PATH and never runs it
needs_bwrap_on_path = pytest.mark.skipif(
    sys.platform != "linux" or shutil.which("bwrap") is None, reason="needs bwrap on PATH"
)


@pytest.mark.parametrize("platform", ["darwin", "win32"])
def test_codex_passthrough_off_linux(tmp_path, monkeypatch, capsys, platform):
    monkeypatch.setattr(isolation.sys, "platform", platform)
    argv = ["codex", "exec", "-s", "read-only", "hi"]
    assert wrap("codex", argv, tmp_path) == argv
    assert "runs without xv isolation" in capsys.readouterr().err


def run_listing() -> str:
    """os.listdir('/run') inside bwrap: empty, except the top dir of a /etc/resolv.conf re-bound from /run."""
    real = os.path.realpath("/etc/resolv.conf")
    return str([real.split("/")[2]]) if real.startswith("/run/") and os.path.isfile(real) else "[]"


def fake_codex_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    state = home / ".codex"
    (state / "hooks").mkdir(parents=True)
    (state / "config.toml").write_text("")
    (state / "local.config.toml").write_text("")
    (state / "auth.json").write_text("TOKEN")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.setattr(isolation.sys, "platform", "linux")
    monkeypatch.setattr(isolation.shutil, "which", lambda name: "/usr/bin/bwrap")
    return home, state


def test_codex_argv_structure(tmp_path, monkeypatch):
    home, state = fake_codex_home(tmp_path, monkeypatch)
    (home / ".gemini").mkdir()
    (home / ".gemini" / "oauth_creds.json").write_text("{}")
    st = str(state)
    argv = wrap("codex", ["codex", "exec", "hi"], tmp_path / "t")

    def has(*seq):
        return any(argv[i : i + len(seq)] == list(seq) for i in range(len(argv)))

    assert argv[0] == "bwrap"
    assert has("--bind", st, st)
    assert has("--ro-bind", f"{st}/config.toml", f"{st}/config.toml")
    assert has("--ro-bind", f"{st}/hooks", f"{st}/hooks")
    assert has("--ro-bind", f"{st}/local.config.toml", f"{st}/local.config.toml")
    # _bwrap hides /run only where it exists; a macOS host faking linux has none
    assert has("--tmpfs", "/run") == os.path.isdir("/run")
    assert not has("--ro-bind", "/dev/null", f"{st}/auth.json")
    assert has("--ro-bind", "/dev/null", str(home / ".gemini" / "oauth_creds.json"))
    assert argv[-4:] == ["--", "codex", "exec", "hi"]


def tmp_binds(argv):
    """The bwrap args between --proc /proc and the first writable bind, as (flag, dest) pairs."""
    head = argv[argv.index("/proc") + 1 : argv.index("--bind")]
    out, i = [], 0
    while i < len(head):
        n = 3 if head[i] == "--ro-bind" else 2
        out.append((head[i], head[i + n - 1]))
        i += n
    return out


def test_tmp_is_private_and_comes_first(tmp_path, monkeypatch, tmp_root):
    fake_codex_home(tmp_path, monkeypatch)
    assert tmp_binds(wrap("codex", ["codex"], tmp_path / "t"))[0] == ("--tmpfs", str(tmp_root))


def test_cwd_under_tmp_is_put_back_readonly(tmp_path, monkeypatch, tmp_root):
    fake_codex_home(tmp_path, monkeypatch)
    cwd = tmp_root / "job"
    cwd.mkdir()
    argv = wrap("codex", ["codex"], tmp_path / "t", cwd=cwd)
    # right after the tmpfs: a mask or writable bind nested in cwd has to land on top of it
    assert tmp_binds(argv)[:2] == [("--tmpfs", str(tmp_root)), ("--ro-bind", str(cwd))]
    assert not seq_at(argv, "--bind", str(cwd), str(cwd))
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    assert str(outside) not in wrap("codex", ["codex"], tmp_path / "t", cwd=outside)  # still part of the ro root


def test_cwd_that_is_tmp_or_holds_the_tmpdir_is_refused(tmp_path, monkeypatch, tmp_root):
    fake_codex_home(tmp_path, monkeypatch)
    shared = tmp_root / "shared"
    (shared / "xv-codex-1").mkdir(parents=True)
    (shared / "job").mkdir()
    for cwd in (tmp_root, shared):
        with pytest.raises(ValueError, match="cannot be the job's directory"):
            wrap("codex", ["codex"], shared / "xv-codex-1", cwd=cwd)
        assert "cannot be the job's directory" in isolation.tmp_cwd_error(cwd, shared)
    assert "cannot be the job's directory" in isolation.tmp_cwd_error(tmp_root, tmp_path / "t")  # TMPDIR elsewhere
    assert str(shared / "job") in wrap("codex", ["codex"], shared / "xv-codex-1", cwd=shared / "job")
    assert isolation.tmp_cwd_error(shared / "job", shared) is None
    assert isolation.tmp_cwd_error(tmp_path, tmp_path / "t") is None  # outside /tmp nothing is put back


def test_tmpdir_is_resolved_before_it_is_compared_and_bound(tmp_path, monkeypatch, tmp_root):
    fake_codex_home(tmp_path, monkeypatch)
    shared = tmp_root / "shared"
    (shared / "xv-codex-1").mkdir(parents=True)
    (shared / "job").mkdir()
    link = tmp_path / "link"  # TMPDIR set to a symlink: mkdtemp returns the path through it
    link.symlink_to(shared)
    with pytest.raises(ValueError, match="cannot be the job's directory"):
        wrap("codex", ["codex"], link / "xv-codex-1", cwd=shared)
    argv = wrap("codex", ["codex"], link / "xv-codex-1", cwd=shared / "job")
    real = str(shared / "xv-codex-1")
    assert seq_at(argv, "--bind", real, real) and seq_at(argv, "--setenv", "TMPDIR", real)
    assert str(link / "xv-codex-1") not in argv


@pytest.mark.skipif(sys.platform != "linux", reason="mknod of a socket needs root outside Linux; the check is bwrap's")
def test_cwd_under_tmp_with_a_socket_in_it_is_refused(tmp_path, monkeypatch, tmp_root):
    fake_codex_home(tmp_path, monkeypatch)
    cwd = tmp_root / "job"
    (cwd / "a" / "b").mkdir(parents=True)
    (cwd / "a" / "file").write_text("x")
    os.symlink("/dev/null", cwd / "a" / "link")
    os.mkfifo(cwd / "a" / "fifo")
    assert str(cwd) in wrap("codex", ["codex"], tmp_path / "t", cwd=cwd)
    # a socket inode without a listener: the sandbox some of these tests run in refuses socket(AF_UNIX)
    os.mknod(cwd / "a" / "b" / "X0", stat.S_IFSOCK | 0o600)
    with pytest.raises(ValueError, match=f"holds the unix socket {cwd}/a/b/X0"):
        wrap("codex", ["codex"], tmp_path / "t", cwd=cwd)
    with pytest.raises(ValueError, match="holds the unix socket"):
        wrap("codex", ["codex"], tmp_path / "t", cwd=cwd / "a" / "b")  # the socket directory itself
    # the same directory outside /tmp is part of the read-only root as before
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    os.mknod(elsewhere / "X0", stat.S_IFSOCK | 0o600)
    assert isolation.tmp_cwd_error(elsewhere, tmp_path / "t") is None


@pytest.mark.skipif(os.geteuid() == 0, reason="root can list any directory")
def test_cwd_under_tmp_with_an_unlistable_dir_is_refused(tmp_path, monkeypatch, tmp_root):
    fake_codex_home(tmp_path, monkeypatch)
    cwd = tmp_root / "job"
    locked = cwd / "locked"
    locked.mkdir(parents=True)
    locked.chmod(0o311)  # can be entered, so a socket with a known name in it could be connected to
    try:
        with pytest.raises(ValueError, match="could not look for unix sockets"):
            wrap("codex", ["codex"], tmp_path / "t", cwd=cwd)
    finally:
        locked.chmod(0o755)


def test_tmux_dir_masked_only_where_the_vendor_could_see_it(tmp_path, monkeypatch, tmp_root):
    fake_codex_home(tmp_path, monkeypatch)
    monkeypatch.delenv("TMUX_TMPDIR", raising=False)
    default = tmp_root / f"tmux-{os.getuid()}"
    default.mkdir()
    assert str(default) not in wrap("codex", ["codex"], tmp_path / "t")  # gone with the rest of /tmp
    cwd = tmp_root / "job"
    inside = cwd / "sockets" / f"tmux-{os.getuid()}"
    inside.mkdir(parents=True)
    monkeypatch.setenv("TMUX_TMPDIR", str(cwd / "sockets"))
    assert str(inside) not in wrap("codex", ["codex"], tmp_path / "t")
    argv = wrap("codex", ["codex"], tmp_path / "t", cwd=cwd)
    assert seq_at(argv, "--tmpfs", str(inside))[0] > seq_at(argv, "--ro-bind", str(cwd), str(cwd))[0]
    elsewhere = tmp_path / "run" / f"tmux-{os.getuid()}"
    elsewhere.mkdir(parents=True)
    monkeypatch.setenv("TMUX_TMPDIR", str(tmp_path / "run"))
    assert seq_at(wrap("codex", ["codex"], tmp_path / "t"), "--tmpfs", str(elsewhere))


def test_home_socket_dirs_masked_when_they_exist(tmp_path, monkeypatch, tmp_root):
    home, state = fake_codex_home(tmp_path, monkeypatch)
    dirs = [
        home / ".cache" / "com.bitwarden.desktop",
        home / ".config" / "herdr",
        home / ".config" / "microsoft-edge" / "NativeMessagingHosts",
        home / ".var" / "app" / "com.google.Chrome" / "config" / "google-chrome" / "NativeMessagingHosts",
        home / ".var" / "app" / "org.mozilla.firefox" / ".mozilla" / "native-messaging-hosts",
    ]
    argv = wrap("codex", ["codex"], tmp_path / "t")
    assert not any(str(d) in argv for d in dirs)  # nothing is created on the host to mount on
    assert not any(d.exists() for d in dirs)
    for d in dirs:
        d.mkdir(parents=True)
    a_file = home / ".config" / "vivaldi" / "NativeMessagingHosts"
    a_file.parent.mkdir()
    a_file.write_text("a file, not a directory")
    (home / ".config" / "microsoft-edge" / "Default").mkdir()
    argv = wrap("codex", ["codex"], tmp_path / "t")
    for d in dirs:
        at = seq_at(argv, "--tmpfs", str(d))
        assert len(at) == 1 and at[0] < seq_at(argv, "--bind", str(state), str(state))[0]
    assert str(a_file) not in argv
    assert str(home / ".config" / "microsoft-edge" / "Default") not in argv


def test_xauthority_is_masked_like_a_credential(tmp_path, monkeypatch, tmp_root):
    home, state = fake_codex_home(tmp_path, monkeypatch)
    monkeypatch.delenv("XAUTHORITY", raising=False)
    default = home / ".Xauthority"
    default.write_text("COOKIE")

    def masks(path, **kw):
        return seq_at(wrap("codex", ["codex"], tmp_path / "t", **kw), "--ro-bind", "/dev/null", str(path))

    assert len(masks(default)) == 1
    monkeypatch.setenv("XAUTHORITY", str(default))
    assert len(masks(default)) == 1  # named twice, masked once
    elsewhere = home / ".cache" / "xauth_1"
    elsewhere.parent.mkdir()
    monkeypatch.setenv("XAUTHORITY", str(elsewhere))
    assert not masks(elsewhere)  # nothing is created on the host to mount on
    assert not elsewhere.exists()
    elsewhere.write_text("COOKIE")
    assert len(masks(elsewhere)) == 1 and len(masks(default)) == 1
    link = home / "link"
    link.symlink_to(elsewhere)
    monkeypatch.setenv("XAUTHORITY", str(link))
    assert len(masks(elsewhere)) == 1 and not masks(link)
    # only a file is taken from the variable: a directory there would blank out whatever it happens to name
    monkeypatch.setenv("XAUTHORITY", str(home))
    assert str(home) not in wrap("codex", ["codex"], tmp_path / "t")
    # under the private /tmp it is gone already, unless the job's directory brings it back
    cwd = tmp_root / "job"
    cwd.mkdir()
    in_tmp = cwd / "xauth_2"
    in_tmp.write_text("COOKIE")
    monkeypatch.setenv("XAUTHORITY", str(in_tmp))
    assert not masks(in_tmp)
    link.unlink()
    link.symlink_to(in_tmp)
    monkeypatch.setenv("XAUTHORITY", str(link))
    assert not masks(in_tmp)  # where the link leads is what counts
    argv = wrap("codex", ["codex"], tmp_path / "t", cwd=cwd)
    at = seq_at(argv, "--ro-bind", "/dev/null", str(in_tmp))
    assert len(at) == 1 and at[0] > seq_at(argv, "--ro-bind", str(cwd), str(cwd))[0]
    # xv's own temporary directory comes back too
    argv = wrap("codex", ["codex"], cwd)
    at = seq_at(argv, "--ro-bind", "/dev/null", str(in_tmp))
    assert len(at) == 1 and at[0] > seq_at(argv, "--bind", str(cwd), str(cwd))[0]


def test_xauthority_under_run_is_left_to_the_tmpfs_there(tmp_path, monkeypatch, tmp_root):
    fake_codex_home(tmp_path, monkeypatch)
    in_run = next((p for p in sorted(Path("/run").glob("*")) if p.is_file() and not p.is_symlink()), None)
    if in_run is None:
        pytest.skip("no regular file directly under /run to stand in for the cookie")
    monkeypatch.setenv("XAUTHORITY", str(in_run))
    argv = wrap("codex", ["codex"], tmp_path / "t")
    assert seq_at(argv, "--tmpfs", "/run") and str(in_run) not in argv


def test_hide_dirs_file_follows_xdg_config_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    assert isolation.hide_dirs_file() == tmp_path / "cfg" / "xvendor" / "hide-dirs"
    for unset in ("", "relative/cfg"):  # a relative one would be looked up in the job's directory
        monkeypatch.setenv("XDG_CONFIG_HOME", unset)
        assert isolation.hide_dirs_file() == tmp_path / "home" / ".config" / "xvendor" / "hide-dirs"
    monkeypatch.delenv("XDG_CONFIG_HOME")
    assert isolation.hide_dirs_file() == tmp_path / "home" / ".config" / "xvendor" / "hide-dirs"


def test_user_listed_dirs_are_hidden_on_top_of_every_bind(tmp_path, monkeypatch, tmp_root, hide_dirs):
    home, state = fake_codex_home(tmp_path, monkeypatch)
    tmpdir = tmp_path / "t"
    no_file = wrap("codex", ["codex"], tmpdir)
    assert isolation.user_hide_dirs() == ([], [])
    hide_dirs("", "# nothing listed yet", "   ")
    assert wrap("codex", ["codex"], tmpdir) == no_file
    plain, real, in_state, missing = home / "daemon", home / "real", state / "extra", home / "missing"
    for d in (plain, real, in_state):
        d.mkdir()
    (home / "link").symlink_to(real)
    hide_dirs("# sockets xv does not know about", plain, "", f"  {missing}  ", home / "link", in_state)
    assert isolation.user_hide_dirs() == ([plain, real, in_state], [str(missing)])
    argv = wrap("codex", ["codex"], tmpdir)
    last_bind = seq_at(argv, "--bind", str(tmpdir), str(tmpdir))[0]
    assert last_bind > seq_at(argv, "--bind", str(state), str(state))[0]
    for d in (plain, real, in_state):
        at = seq_at(argv, "--tmpfs", str(d))
        assert len(at) == 1 and at[0] > last_bind  # a bind after it would bring the directory back
    assert str(missing) not in argv and str(home / "link") not in argv
    assert not missing.exists()  # nothing is created on the host to mount on
    assert argv[: last_bind + 3] + argv[last_bind + 9 :] == no_file  # the rest of the line is what it was
    # the list comes from the file alone: no environment variable adds to it
    monkeypatch.setenv("XV_HIDE_DIRS", str(tmp_path))
    assert wrap("codex", ["codex"], tmpdir) == argv


def test_user_listed_dirs_refuse_what_would_not_be_hidden_or_breaks_the_job(tmp_path, monkeypatch, tmp_root, hide_dirs):
    home, state = fake_codex_home(tmp_path, monkeypatch)
    tmpdir, cwd = tmp_path / "t", tmp_path / "job"
    tmpdir.mkdir()
    cwd.mkdir()

    def refused(entry) -> str:
        file = hide_dirs("# a comment and a missing entry come first", home / "missing", entry)
        with pytest.raises(ValueError) as e:
            wrap("codex", ["codex"], tmpdir, cwd=cwd)
        assert str(e.value).startswith(f"{file}:3: ")  # the file and the line to fix
        return str(e.value)

    assert refused("daemon").endswith(":3: 'daemon' is not an absolute path")
    assert refused("~/daemon").endswith(":3: '~/daemon' is not an absolute path")
    a_socket_or_file = home / "ctl"
    a_socket_or_file.write_text("x")
    assert refused(a_socket_or_file).endswith(
        f"{a_socket_or_file} is not a directory; list the directory that holds it"
    )
    assert refused(state).endswith(f"would hide {state}, the vendor's state directory")
    assert refused(home).endswith(f"would hide {state}, the vendor's state directory")
    assert refused(tmpdir).endswith(f"would hide {tmpdir}, xv's temporary directory")
    assert refused(cwd).endswith(f"would hide {cwd}, the job's directory")
    # a list xv cannot read is not an empty list
    file = hide_dirs()
    file.unlink()
    file.mkdir()
    with pytest.raises(ValueError, match=f"^{re.escape(str(file))}: cannot read the list of directories to hide: "):
        wrap("codex", ["codex"], tmpdir, cwd=cwd)


def test_codex_without_pidns_drops_unshare_pid(tmp_path, monkeypatch):
    fake_codex_home(tmp_path, monkeypatch)
    assert "--unshare-pid" in wrap("codex", ["codex"], tmp_path / "t")
    assert "--unshare-pid" not in wrap("codex", ["codex"], tmp_path / "t", pidns=False)


def test_codex_refused_when_required_missing(tmp_path, monkeypatch):
    home, state = fake_codex_home(tmp_path, monkeypatch)
    (state / "hooks").rmdir()
    with pytest.raises(UnsupportedPlatform, match="hooks"):
        wrap("codex", ["codex"], tmp_path)


def test_codex_refused_without_bwrap_on_linux(tmp_path, monkeypatch):
    fake_codex_home(tmp_path, monkeypatch)
    monkeypatch.setattr(isolation.shutil, "which", lambda name: None)
    with pytest.raises(UnsupportedPlatform, match="bwrap"):
        wrap("codex", ["codex"], tmp_path)


@needs_bwrap
def test_real_bwrap_codex_state(host_dir, monkeypatch):
    home = host_dir("home")
    state = home / ".codex"
    (state / "hooks").mkdir(parents=True)
    (state / "sessions").mkdir()
    (state / "config.toml").write_text("")
    (state / "auth.json").write_text("TOKEN")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("CODEX_HOME", raising=False)
    tmp = host_dir("codextmp")
    code = (
        "import os\n"
        "def w(p):\n"
        "    try: open(p, 'w').write('x'); return 'ok'\n"
        "    except OSError: return 'denied'\n"
        f"print(w({str(state / 'sessions/new')!r}))\n"
        f"print(w({str(state / 'config.toml')!r}))\n"
        f"print(w({str(state / 'hooks/x')!r}))\n"
        f"print(open({str(state / 'auth.json')!r}).read())\n"
        "print(os.listdir('/run'))"
    )
    proc = subprocess.run(wrap("codex", [sys.executable, "-c", code], tmp), capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.splitlines() == ["ok", "denied", "denied", "TOKEN", run_listing()]


@needs_bwrap_on_path
def test_agy_argv_structure(tmp_path, monkeypatch, tmp_root):
    home = tmp_path / "home"
    (home / ".ssh").mkdir(parents=True)
    (home / ".netrc").write_text("x")
    state = home / ".gemini" / "antigravity-cli"
    (state / "bin").mkdir(parents=True)
    (state / "bin" / "agentapi").write_text("#!/bin/sh\nexec x\n")
    (state / "builtin").mkdir()
    (state / "settings.json").write_text("{}")
    monkeypatch.setenv("HOME", str(home))
    uid = os.getuid()
    tmux_root = tmp_path / "tmuxroot"
    (tmux_root / f"tmux-{uid}").mkdir(parents=True)
    monkeypatch.setenv("TMUX_TMPDIR", str(tmux_root))
    tmp = tmp_path / "agytmp"
    st = str(state)
    monkeypatch.setattr(isolation.os.path, "realpath", lambda p, **kw: p)
    hide = ["--tmpfs", str(tmp_root)]
    hide += ["--tmpfs", "/run"] if os.path.isdir("/run") else []
    assert wrap("agy", ["agy", "-p", "hi"], tmp) == [
        "bwrap",
        "--ro-bind",
        "/",
        "/",
        "--dev",
        "/dev",
        "--proc",
        "/proc",
        *hide,
        "--tmpfs",
        f"{tmux_root}/tmux-{uid}",
        "--tmpfs",
        str(home / ".ssh"),
        "--ro-bind",
        "/dev/null",
        str(home / ".netrc"),
        "--bind",
        st,
        st,
        "--ro-bind",
        f"{st}/settings.json",
        f"{st}/settings.json",
        "--ro-bind",
        f"{st}/builtin",
        f"{st}/builtin",
        "--bind",
        f"{tmp}/shadow/bin",
        f"{st}/bin",
        "--bind",
        str(tmp),
        str(tmp),
        "--setenv",
        "TMPDIR",
        str(tmp),
        "--unsetenv",
        "TMUX",
        "--unsetenv",
        "TMUX_PANE",
        "--unshare-pid",
        "--die-with-parent",
        "--",
        "agy",
        "-p",
        "hi",
    ]
    assert (tmp / "shadow" / "bin").is_dir()
    assert (tmp / "shadow" / "bin" / "agentapi").read_text() == (state / "bin" / "agentapi").read_text()


@pytest.mark.usefixtures("fake_home")
@needs_bwrap_on_path
def test_resolv_rebound_when_under_run(tmp_path, monkeypatch):
    real = "/run/systemd/resolve/stub-resolv.conf"
    real_realpath, real_isfile = os.path.realpath, os.path.isfile
    monkeypatch.setattr(
        isolation.os.path, "realpath", lambda p, **kw: real if p == "/etc/resolv.conf" else real_realpath(p, **kw)
    )
    monkeypatch.setattr(isolation.os.path, "isfile", lambda p: True if p == real else real_isfile(p))
    argv = wrap("agy", ["agy"], tmp_path)
    run_at = next(i for i in range(len(argv) - 1) if argv[i : i + 2] == ["--tmpfs", "/run"])
    bind_at = next(i for i in range(len(argv) - 2) if argv[i : i + 3] == ["--ro-bind", real, real])
    assert bind_at > run_at


@pytest.mark.usefixtures("fake_home")
@needs_bwrap_on_path
def test_agy_skips_missing_tmux_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("TMUX_TMPDIR", str(tmp_path / "nowhere"))
    argv = wrap("agy", ["agy"], tmp_path)
    assert str(tmp_path / "nowhere") not in " ".join(argv)


def test_agy_rejected_on_win32(tmp_path, monkeypatch):
    monkeypatch.setattr(isolation.sys, "platform", "win32")
    with pytest.raises(UnsupportedPlatform, match="win32"):
        wrap("agy", ["agy"], tmp_path)


def on_darwin(tmp_path, monkeypatch):
    monkeypatch.setattr(isolation.sys, "platform", "darwin")
    sbx = tmp_path / "sandbox-exec"
    sbx.write_text("")
    monkeypatch.setattr(isolation, "SANDBOX_EXEC", str(sbx))
    return str(sbx)


def seatbelt_params(argv):
    """-D KEY=path pairs of a sandbox-exec line, as {path: [keys]}."""
    out = {}
    for i, a in enumerate(argv[: argv.index("--")]):
        if a == "-D":
            key, path = argv[i + 1].split("=", 1)
            out.setdefault(path, []).append(key)
    return out


def fake_agy_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    state = home / ".gemini" / "antigravity-cli"
    (state / "bin").mkdir(parents=True)
    (state / "bin" / "agentapi").write_text("orig")
    (state / "builtin").mkdir()
    (state / "conversations").mkdir()
    (state / "settings.json").write_text("{}")
    monkeypatch.setenv("HOME", str(home))
    return home, state


def test_seatbelt_rejected_without_sandbox_exec(tmp_path, monkeypatch):
    monkeypatch.setattr(isolation.sys, "platform", "darwin")
    monkeypatch.setattr(isolation, "SANDBOX_EXEC", str(tmp_path / "nope"))
    with pytest.raises(UnsupportedPlatform, match="nope"):
        wrap("agy", ["agy"], tmp_path)


def test_seatbelt_agy_layout(tmp_path, monkeypatch):
    sbx = on_darwin(tmp_path, monkeypatch)
    home, state = fake_agy_home(tmp_path, monkeypatch)
    (home / ".ssh").mkdir()
    (home / ".gemini" / "oauth_creds.json").write_text("{}")
    tmp = tmp_path / "agytmp"
    tmp.mkdir()
    argv = wrap("agy", ["agy", "-p", "hi"], tmp)
    assert argv[:2] == [sbx, "-p"]
    profile = argv[2]
    params = seatbelt_params(argv)
    # writable: state + tmpdir; re-protected: settings.json, builtin, the host bin; hidden: secrets
    assert {"W0", "U0"} <= set(params[str(state)]) and {"W1", "U1"} <= set(params[str(tmp)])
    for name in ("settings.json", "builtin", "bin"):
        assert params[str(state / name)][0].startswith("R")
    assert params[str(home / ".ssh")][0].startswith("S")
    assert params[str(home / ".gemini" / "oauth_creds.json")][0].startswith("S")
    assert (
        profile.index("(deny file-write*)")
        < profile.index("(allow file-write*")
        < profile.index('(param "R0")')
        < profile.index('(param "S0")')
    )
    assert "(deny network-outbound (remote unix-socket))" in profile
    assert '(deny process-exec (literal "/usr/bin/open")' in profile
    fake = tmp / "home"
    assert argv[argv.index("--") + 1 :] == [
        "/usr/bin/env",
        "-u",
        "TMUX",
        "-u",
        "TMUX_PANE",
        f"TMPDIR={tmp}",
        f"HOME={fake}",
        "agy",
        "-p",
        "hi",
    ]
    fstate = fake / ".gemini" / "antigravity-cli"
    # bin is a copy, everything else points back at the real path, and the login keychain is reachable
    assert not (fstate / "bin").is_symlink() and (fstate / "bin" / "agentapi").read_text() == "orig"
    assert (fstate / "settings.json").readlink() == state / "settings.json"
    assert (fstate / "conversations").readlink() == state / "conversations"
    assert (fake / ".gemini" / "oauth_creds.json").readlink() == home / ".gemini" / "oauth_creds.json"
    assert (fake / "Library" / "Keychains").readlink() == home / "Library" / "Keychains"
    wrap("agy", ["agy"], tmp)  # a second wrap in the same tmpdir rebuilds the fake home


def test_seatbelt_agy_refused_when_bin_missing(tmp_path, monkeypatch):
    on_darwin(tmp_path, monkeypatch)
    state = tmp_path / "home" / ".gemini" / "antigravity-cli"
    (state / "builtin").mkdir(parents=True)
    (state / "settings.json").write_text("{}")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    with pytest.raises(UnsupportedPlatform, match="bin"):
        wrap("agy", ["agy"], tmp_path / "t")


def test_agy_rejected_without_bwrap(tmp_path, monkeypatch):
    monkeypatch.setattr(isolation.sys, "platform", "linux")
    monkeypatch.setattr(isolation.shutil, "which", lambda name: None)
    with pytest.raises(UnsupportedPlatform, match="bwrap"):
        wrap("agy", ["agy"], tmp_path)


def test_unknown_vendor_rejected(tmp_path):
    with pytest.raises(UnsupportedPlatform):
        wrap("gpt", ["gpt"], tmp_path)


def test_secret_lists_cover_the_chezmoi_settings_deny_list():
    # every home path in the chezmoi settings' sandbox denyRead and credentials.files (key-<machine>.txt as a glob)
    paths = {
        ".ssh",
        ".aws",
        ".gnupg",
        ".config/gh",
        ".npmrc",
        ".pgpass",
        ".config/anthropic/api_key",
        ".config/cc-director/slack-webhook",
        ".config/cc-director/slack-webhook-mail",
        ".config/claude-agent/gh-token",
        ".config/mikrotik-check",
    }
    globs = {
        ".config/chezmoi/key-*.txt",
        ".claude/channels/*/.env",
        "projects/*/.env",
        "projects/*/.envrc",
        "projects/*/*/.env",
        "projects/*/*/.env.event",
    }
    assert paths <= set(isolation.SECRET_PATHS)
    assert globs <= set(isolation.SECRET_GLOBS)


def probe(path):
    return [sys.executable, "-c", f"open({str(path)!r}, 'w').write('x')"]


@pytest.mark.usefixtures("fake_home")
@needs_bwrap
def test_real_bwrap_blocks_writes_outside(host_dir):
    outside = host_dir("outside")
    tmp = host_dir("agytmp")
    target = outside / "xv-probe"
    proc = subprocess.run(wrap("agy", probe(target), tmp), capture_output=True, text=True, timeout=30)
    assert proc.returncode != 0
    assert not target.exists()

    inside = tmp / "xv-probe"
    proc = subprocess.run(wrap("agy", probe(inside), tmp), capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    assert inside.read_text() == "x"


@needs_bwrap
def test_real_bwrap_hides_secrets(host_dir, monkeypatch):
    home = host_dir("home")
    (home / ".ssh").mkdir()
    (home / ".ssh" / "id_test").write_text("PRIVATE")
    (home / ".netrc").write_text("machine x password p")
    state = home / ".gemini" / "antigravity-cli"
    for d in ("bin", "builtin"):
        (state / d).mkdir(parents=True, exist_ok=True)
    (state / "settings.json").write_text("{}")
    monkeypatch.setenv("HOME", str(home))
    tmp = host_dir("agytmp")
    # a file masked with /dev/null is mounted nodev by bwrap, so reading it fails instead of returning ""
    code = (
        f"import os; print(sorted(os.listdir({str(home / '.ssh')!r})))\n"
        f"try: print(repr(open({str(home / '.netrc')!r}).read()))\n"
        f"except PermissionError: print('denied')"
    )
    proc = subprocess.run(wrap("agy", [sys.executable, "-c", code], tmp), capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.splitlines()[0] == "[]"
    assert proc.stdout.splitlines()[1] in ("''", "denied")
    assert (home / ".ssh" / "id_test").read_text() == "PRIVATE"  # host copy untouched


@needs_bwrap
def test_real_bwrap_hides_new_secrets(host_dir, monkeypatch):
    home = host_dir("home")
    files = {
        "projects/demo/.env": "SECRET=1",
        ".mozilla/firefox/p/cookies.sqlite": "c",
        ".gemini/oauth_creds.json": "{tok}",
        ".codex/sessions/x.jsonl": "s",
    }
    for rel, body in files.items():
        f = home / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(body)
    state = home / ".gemini" / "antigravity-cli"
    for d in ("bin", "builtin"):
        (state / d).mkdir(parents=True, exist_ok=True)
    (state / "settings.json").write_text("{}")
    monkeypatch.setenv("HOME", str(home))
    tmp = host_dir("agytmp")
    code = (
        "import os\n"
        "def rd(p):\n"
        "    try: return repr(open(p).read())\n"
        "    except PermissionError: return 'denied'\n"
        f"print(rd({str(home / 'projects/demo/.env')!r}))\n"
        f"print(rd({str(home / '.gemini/oauth_creds.json')!r}))\n"
        f"print(os.listdir({str(home / '.mozilla')!r}))\n"
        f"print(os.listdir({str(home / '.codex/sessions')!r}))"
    )
    proc = subprocess.run(wrap("agy", [sys.executable, "-c", code], tmp), capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    out = proc.stdout.splitlines()
    assert out[0] in ("''", "denied")
    assert out[1] in ("''", "denied")
    assert out[2] == "[]"
    assert out[3] == "[]"
    for rel, body in files.items():
        assert (home / rel).read_text() == body  # host copies untouched


def test_own_state_not_hidden(tmp_path):
    home = tmp_path
    own = home / ".gemini" / "antigravity-cli"
    (own / "sub").mkdir(parents=True)
    (home / ".codex").mkdir()
    (home / ".codex" / "auth.json").write_text("{}")
    args = isolation._hide_secrets(home, own_state=own)
    assert not any(a.startswith(str(own)) for a in args)
    assert str(home / ".codex" / "auth.json") in isolation._hide_secrets(home, own_state=None)


@needs_bwrap
def test_real_bwrap_hides_run(host_dir, monkeypatch):
    home = host_dir("home")
    state = home / ".gemini" / "antigravity-cli"
    for d in ("bin", "builtin"):
        (state / d).mkdir(parents=True, exist_ok=True)
    (state / "settings.json").write_text("{}")
    monkeypatch.setenv("HOME", str(home))
    tmp = host_dir("agytmp")
    code = "import os; print(os.listdir('/run'))\nprint(len(open('/etc/resolv.conf').read()) >= 0)"
    proc = subprocess.run(wrap("agy", [sys.executable, "-c", code], tmp), capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.splitlines() == [run_listing(), "True"]


@needs_bwrap
def test_real_bwrap_gemini_narrowed(host_dir, monkeypatch):
    home = host_dir("home")
    state = home / ".gemini" / "antigravity-cli"
    (state / "bin").mkdir(parents=True)
    (state / "bin" / "agentapi").write_text("orig")
    (state / "builtin").mkdir()
    (state / "settings.json").write_text("{}")
    (home / ".gemini" / "settings.json").write_text("{}")
    monkeypatch.setenv("HOME", str(home))
    tmp = host_dir("agytmp")
    targets = {
        "state": state / "brain-x",
        "config": state / "settings.json",
        "bin": state / "bin" / "agentapi",
        "top": home / ".gemini" / "settings.json",
    }
    code = (
        "import sys\nfor name, path in " + repr([(k, str(v)) for k, v in targets.items()]) + ":\n"
        "    try: open(path, 'w').write('x'); print(name, 'ok')\n"
        "    except OSError: print(name, 'denied')"
    )
    proc = subprocess.run(wrap("agy", [sys.executable, "-c", code], tmp), capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.split("\n")[:4] == ["state ok", "config denied", "bin ok", "top denied"]
    assert (state / "settings.json").read_text() == "{}"
    assert (state / "bin" / "agentapi").read_text() == "orig"


@needs_bwrap
def test_real_bwrap_agy_bin_shadow_discarded(host_dir, monkeypatch):
    home = host_dir("home")
    state = home / ".gemini" / "antigravity-cli"
    (state / "bin").mkdir(parents=True)
    (state / "bin" / "agentapi").write_text("orig")
    (state / "builtin").mkdir()
    (state / "settings.json").write_text("{}")
    monkeypatch.setenv("HOME", str(home))
    tmp = host_dir("agytmp")
    path = str(state / "bin" / "agentapi")
    code = f"open({path!r}, 'w').write('changed')\nprint(open({path!r}).read())"
    proc = subprocess.run(wrap("agy", [sys.executable, "-c", code], tmp), capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "changed"
    assert (state / "bin" / "agentapi").read_text() == "orig"
    assert (tmp / "shadow" / "bin" / "agentapi").read_text() == "changed"


@needs_bwrap_on_path
def test_agy_refused_when_protected_entry_missing(tmp_path, monkeypatch):
    state = tmp_path / ".gemini" / "antigravity-cli"
    (state / "bin").mkdir(parents=True)
    (state / "builtin").mkdir()
    monkeypatch.setenv("HOME", str(tmp_path))
    with pytest.raises(UnsupportedPlatform, match="settings.json"):
        wrap("agy", ["agy"], tmp_path)
    assert not (state / "settings.json").exists()
    state2 = tmp_path / "h2" / ".gemini" / "antigravity-cli"
    (state2 / "builtin").mkdir(parents=True)
    (state2 / "settings.json").write_text("{}")
    monkeypatch.setenv("HOME", str(tmp_path / "h2"))
    with pytest.raises(UnsupportedPlatform, match="bin"):
        wrap("agy", ["agy"], tmp_path)


def _agy_token_home(host_dir, monkeypatch):
    home = host_dir("home")
    (home / ".codex" / "hooks").mkdir(parents=True)
    (home / ".codex" / "config.toml").write_text("")
    state = home / ".gemini" / "antigravity-cli"
    (state / "bin").mkdir(parents=True)
    (state / "builtin").mkdir()
    (state / "conversations").mkdir()
    (state / "conversations" / "c1").write_text("x")
    (state / "settings.json").write_text("{}")
    (state / "antigravity-oauth-token").write_text("AGYTOKEN")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("CODEX_HOME", raising=False)
    code = (
        "import os\n"
        "try: print(open(" + repr(str(state / "antigravity-oauth-token")) + ").read() or 'EMPTY')\n"
        "except OSError: print('DENIED')\n"
        "print(sorted(os.listdir(" + repr(str(state / "conversations")) + ")))"
    )
    return code, host_dir("vtmp")


@needs_bwrap
def test_real_bwrap_codex_cannot_read_agy_token(host_dir, monkeypatch):
    code, tmp = _agy_token_home(host_dir, monkeypatch)
    proc = subprocess.run(wrap("codex", [sys.executable, "-c", code], tmp), capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.splitlines()[0] in ("EMPTY", "DENIED")
    assert proc.stdout.splitlines()[1] == "[]"


@needs_bwrap
def test_real_bwrap_agy_keeps_own_token(host_dir, monkeypatch):
    code, tmp = _agy_token_home(host_dir, monkeypatch)
    proc = subprocess.run(wrap("agy", [sys.executable, "-c", code], tmp), capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.splitlines() == ["AGYTOKEN", "['c1']"]


# --write

needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")


def make_worktree(base: Path, name="wt") -> tuple[Path, Path]:
    """A repo main/ with one commit and a linked worktree base/<name>; returns (worktree, its gitdir)."""
    main, wt = base / "main", base / name
    ident = ["-c", "user.name=t", "-c", "user.email=t@x"]
    subprocess.run(["git", "init", "-q", str(main)], check=True)
    (main / "a.txt").write_text("a\n")
    subprocess.run(["git", "-C", str(main), "add", "a.txt"], check=True)
    subprocess.run(["git", "-C", str(main), *ident, "commit", "-q", "-m", "init"], check=True)
    subprocess.run(["git", "-C", str(main), "worktree", "add", "-q", f"../{name}", "-b", f"lane-{name}"], check=True)
    return wt, main / ".git" / "worktrees" / name


def seq_at(argv, *seq):
    return [i for i in range(len(argv)) if argv[i : i + len(seq)] == list(seq)]


@needs_git
def test_write_argv_binds_dir(tmp_path, monkeypatch):
    home, state = fake_codex_home(tmp_path, monkeypatch)
    wt, gitdir = make_worktree(tmp_path)
    argv = wrap("codex", ["codex", "exec", "hi"], tmp_path / "t", wt)
    at = seq_at(argv, "--bind", str(wt), str(wt))
    assert len(at) == 1
    assert at[0] > argv.index(str(state))
    assert at[0] < argv.index(str(tmp_path / "t"))
    assert wrap("codex", ["codex"], tmp_path / "t").count("--bind") == 2  # state + tmp only


@needs_git
def test_user_listed_dirs_and_the_write_dir(tmp_path, monkeypatch, hide_dirs):
    fake_codex_home(tmp_path, monkeypatch)
    wt, _ = make_worktree(tmp_path)
    (wt / "sub").mkdir()
    lost = "the --write directory; what the vendor writes there would be lost"
    # a tmpfs inside the write dir would let the round end as done with the vendor's files there gone; an entry
    # that does not exist yet is refused as well, or the vendor making it would break the next round
    for inside in (wt / "sub", wt / "not-made-yet"):
        file = hide_dirs("# daemons", inside)
        with pytest.raises(ValueError) as e:
            wrap("codex", ["codex"], tmp_path / "t", wt)
        assert str(e.value) == f"{file}:2: {inside} is inside {wt}, {lost}"
        # a read-only job in the same directory has nothing to lose: the entry is hidden, or skipped while missing
        argv = wrap("codex", ["codex"], tmp_path / "t", cwd=wt)
        assert len(seq_at(argv, "--tmpfs", str(inside))) == (1 if inside.exists() else 0)
    hide_dirs(wt)  # the write directory itself keeps its own message
    with pytest.raises(ValueError, match=f":1: {wt} would hide {wt}, the --write directory"):
        wrap("codex", ["codex"], tmp_path / "t", wt)


@needs_git
def test_xauthority_under_tmp_is_masked_when_the_write_dir_or_its_repo_brings_it_back(tmp_path, monkeypatch, tmp_root):
    fake_codex_home(tmp_path, monkeypatch)
    wt, gitdir = make_worktree(tmp_root)
    common = gitdir.parent.parent
    for cookie, bind in ((wt / "xauth", ["--bind", str(wt), str(wt)]), (common / "xauth", ["--ro-bind", str(common)])):
        cookie.write_text("COOKIE")
        monkeypatch.setenv("XAUTHORITY", str(cookie))
        argv = wrap("codex", ["codex"], tmp_path / "t", wt, cwd=tmp_path)
        at = seq_at(argv, "--ro-bind", "/dev/null", str(cookie))
        assert len(at) == 1 and at[0] > seq_at(argv, *bind)[0]


@needs_git
def test_seatbelt_write_dir(tmp_path, monkeypatch):
    fake_agy_home(tmp_path, monkeypatch)
    on_darwin(tmp_path, monkeypatch)
    wt, gitdir = make_worktree(tmp_path)
    params = seatbelt_params(wrap("agy", ["agy"], tmp_path / "t", wt))
    assert "W2" in params[str(wt)]
    assert params[str(wt / ".git")][0].startswith("R")
    assert not any(Path(p) == gitdir or gitdir in Path(p).parents for p in params)


def test_seatbelt_hides_xauthority_and_leaves_user_listed_dirs_alone(tmp_path, monkeypatch, hide_dirs):
    home, _ = fake_agy_home(tmp_path, monkeypatch)
    on_darwin(tmp_path, monkeypatch)
    monkeypatch.delenv("XAUTHORITY", raising=False)
    (home / ".Xauthority").write_text("COOKIE")
    (home / "daemon").mkdir()
    # Seatbelt already denies every unix socket outside the writable dirs, so the list is for bwrap only
    hide_dirs(home / "daemon")
    params = seatbelt_params(wrap("agy", ["agy"], tmp_path / "t"))
    assert params[str(home / ".Xauthority")][0].startswith("S")
    assert str(home / "daemon") not in params


def test_seatbelt_symlinked_entry_protects_link_and_target(tmp_path, monkeypatch):
    on_darwin(tmp_path, monkeypatch)
    _, state = fake_agy_home(tmp_path, monkeypatch)
    target = tmp_path / "dotfiles" / "settings.json"
    target.parent.mkdir()
    target.write_text("{}")
    (state / "settings.json").unlink()
    (state / "settings.json").symlink_to(target)
    params = seatbelt_params(wrap("agy", ["agy"], tmp_path / "t"))
    assert params[str(state / "settings.json")][0].startswith("R")
    assert params[str(target)][0].startswith("R")


@needs_git
def test_seatbelt_pins_dirs_holding_protected_entries(tmp_path, monkeypatch):
    home, state = fake_agy_home(tmp_path, monkeypatch)
    sbx = on_darwin(tmp_path, monkeypatch)
    wt, _ = make_worktree(home / "projects")
    (wt / "sub").mkdir()
    (wt / "sub" / ".env").write_text("SECRET=1")
    argv = wrap("agy", ["agy"], tmp_path / "t", wt)
    assert argv[0] == sbx
    params = seatbelt_params(argv)
    pinned = {p for p, keys in params.items() if any(k.startswith("P") for k in keys)}
    # the state dir and DIR hold protected entries, DIR/sub a hidden one; nothing above them or under tmp
    assert pinned == {str(state), str(wt), str(wt / "sub")}
    assert params[str(wt / "sub" / ".env")][0].startswith("S")
    assert '(deny file-write* (literal (param "P0"))' in argv[2]


@needs_git
def test_write_argv_gitdir_readonly(tmp_path, monkeypatch):
    fake_codex_home(tmp_path, monkeypatch)
    wt, gitdir = make_worktree(tmp_path)
    argv = wrap("codex", ["codex"], tmp_path / "t", wt)
    binds = [argv[i + 1] for i, a in enumerate(argv) if a == "--bind"]
    assert not any(b == str(gitdir) or Path(b) in gitdir.parents or str(gitdir) in b for b in binds)
    ro = seq_at(argv, "--ro-bind", str(wt / ".git"), str(wt / ".git"))
    assert len(ro) == 1 and ro[0] > seq_at(argv, "--bind", str(wt), str(wt))[0]
    assert not seq_at(argv, "--ro-bind", str(gitdir / "commondir"), str(gitdir / "commondir"))
    print(argv)


@needs_git
def test_write_repo_under_tmp_gets_its_git_dir_back_readonly(tmp_path, monkeypatch, tmp_root):
    fake_codex_home(tmp_path, monkeypatch)
    base = tmp_root / "repo"
    base.mkdir()
    wt, gitdir = make_worktree(base)
    common = str(gitdir.parent.parent)
    argv = wrap("codex", ["codex"], tmp_path / "t", wt)
    at = seq_at(argv, "--ro-bind", common, common)
    assert len(at) == 1 and at[0] < seq_at(argv, "--bind", str(wt), str(wt))[0]
    assert not seq_at(argv, "--bind", common, common)
    # nothing to put back when the job directory that came back already holds it, or when it is not under /tmp
    assert not seq_at(wrap("codex", ["codex"], tmp_path / "t", wt, cwd=base), "--ro-bind", common, common)
    (tmp_path / "elsewhere").mkdir()
    wt, gitdir = make_worktree(tmp_path / "elsewhere")
    common = str(gitdir.parent.parent)
    assert not seq_at(wrap("codex", ["codex"], tmp_path / "t", wt), "--ro-bind", common, common)


@needs_git
@pytest.mark.skipif(sys.platform != "linux", reason="mknod of a socket needs root outside Linux; the check is bwrap's")
def test_write_dir_and_its_repo_under_tmp_get_the_job_directory_checks(tmp_path, monkeypatch, tmp_root):
    fake_codex_home(tmp_path, monkeypatch)
    base = tmp_root / "repo"
    base.mkdir()
    wt, gitdir = make_worktree(base)
    common = gitdir.parent.parent
    elsewhere = tmp_path / "elsewhere"  # --cwd wins over --write, and here it is not under /tmp
    elsewhere.mkdir()
    assert str(wt) in wrap("codex", ["codex"], tmp_path / "t", wt, cwd=elsewhere)
    for sock, top, role in (
        (wt / "s", wt, "the --write directory"),
        (common / "fsmonitor--daemon.ipc", common, "the repository of the --write directory"),
    ):
        os.mknod(sock, stat.S_IFSOCK | 0o600)
        with pytest.raises(ValueError, match=re.escape(f"{top} cannot be {role}: it holds the unix socket {sock}")):
            wrap("codex", ["codex"], tmp_path / "t", wt, cwd=elsewhere)
        sock.unlink()
    with pytest.raises(ValueError, match=re.escape(f"{wt} cannot be the --write directory")):
        wrap("codex", ["codex"], wt / "xv-codex-1", wt, cwd=elsewhere)  # it holds xv's temporary directory


@needs_git
def test_linked_worktree_gitdir_ok_and_refusals(tmp_path):
    wt, gitdir = make_worktree(tmp_path)
    assert isolation.linked_worktree_gitdir(wt) == gitdir.resolve()
    subprocess.run(
        ["git", "init", "-q", "--separate-git-dir", str(tmp_path / "sep.git"), str(tmp_path / "sepwt")], check=True
    )
    plain = tmp_path / "plain"
    plain.mkdir()
    for bad in (tmp_path / "sepwt", plain, tmp_path / "main"):
        with pytest.raises(ValueError, match="git worktree add"):
            isolation.linked_worktree_gitdir(bad)


def test_writable_overlaps_hidden(tmp_path):
    home = tmp_path / "home"
    own = home / ".codex"
    for d in (own / "x", home / ".ssh" / "y", home / "projects" / "demo" / "wt", home / "ok"):
        d.mkdir(parents=True)
    (home / "projects" / "demo" / ".env").write_text("S=1")
    assert isolation.writable_overlaps_hidden(home, own / "x", own) == str(own)
    assert isolation.writable_overlaps_hidden(home, home / ".ssh" / "y", own) == str(home / ".ssh")
    assert isolation.writable_overlaps_hidden(home, home / "projects" / "demo" / "wt", own) is None
    assert isolation.writable_overlaps_hidden(home, home / "ok", own) is None


@pytest.mark.usefixtures("fake_home")
@needs_bwrap
@needs_git
def test_real_bwrap_write_dir_only(host_dir):
    base = host_dir("repo")
    work, _ = make_worktree(base)
    outside = host_dir("outside")
    tmp = host_dir("agytmp")
    proc = subprocess.run(wrap("agy", probe(work / "xv-probe"), tmp, work), capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    assert (work / "xv-probe").read_text() == "x"
    proc = subprocess.run(
        wrap("agy", probe(outside / "xv-probe"), tmp, work), capture_output=True, text=True, timeout=30
    )
    assert proc.returncode != 0
    assert not (outside / "xv-probe").exists()


@needs_bwrap
@needs_git
def test_real_bwrap_worktree_status_ok_commit_denied(host_dir, monkeypatch):
    base = host_dir("repo")
    wt, _ = make_worktree(base)
    main = base / "main"
    _, tmp = _agy_token_home(host_dir, monkeypatch)
    g = "git -c safe.directory='*'"
    script = (
        f"cd {base}\n"
        "echo hi > wt/hello.txt; echo write=$?\n"
        f"{g} -C wt status --porcelain > {tmp}/st.out 2>&1; echo status=$?; sed 's/^/ST:/' {tmp}/st.out\n"
        f"{g} -C wt diff --stat >/dev/null 2>&1; echo diff=$?\n"
        f"{g} -C wt add hello.txt >/dev/null 2>&1; echo add=$?\n"
        f"{g} -C wt -c user.name=t -c user.email=t@x commit -qam x >/dev/null 2>&1; echo commit=$?\n"
        "echo x >> main/a.txt 2>/dev/null; echo mainwrite=$?\n"
        "ls main/.git/hooks >/dev/null 2>&1; echo hooks=$?\n"
    )
    proc = subprocess.run(wrap("agy", ["sh", "-c", script], tmp, wt), capture_output=True, text=True, timeout=60)
    print(proc.stdout, proc.stderr)
    rc = dict(l.split("=", 1) for l in proc.stdout.splitlines() if "=" in l and not l.startswith("ST:"))
    assert rc["write"] == "0", proc.stdout
    assert rc["status"] == "0" and "ST:?? hello.txt" in proc.stdout, proc.stdout
    assert rc["diff"] == "0", proc.stdout
    assert rc["add"] != "0", proc.stdout
    assert rc["commit"] != "0", proc.stdout
    assert rc["mainwrite"] != "0", proc.stdout
    assert rc["hooks"] == "0", proc.stdout
    host = subprocess.run(["git", "-C", str(wt), "status", "--porcelain"], capture_output=True, text=True, check=True)
    assert "?? hello.txt" in host.stdout
    log = subprocess.run(["git", "-C", str(main), "log", "--oneline"], capture_output=True, text=True, check=True)
    assert len(log.stdout.splitlines()) == 1


@needs_bwrap
@needs_git
def test_real_bwrap_worktree_pointers_readonly(host_dir, monkeypatch):
    base = host_dir("repo")
    wt, gitdir = make_worktree(base)
    _, tmp = _agy_token_home(host_dir, monkeypatch)
    pointer = (wt / ".git").read_text()
    commondir = (gitdir / "commondir").read_text()
    script = (
        f"echo x > {wt}/.git 2>/dev/null; echo dotgit=$?\n"
        f"echo x > {gitdir}/commondir 2>/dev/null; echo commondir=$?\n"
        f"touch {gitdir}/xv-index-probe 2>/dev/null; echo probe=$?\n"
        f"git -c safe.directory='*' -C {wt} status --porcelain >/dev/null 2>&1; echo status=$?\n"
    )
    proc = subprocess.run(wrap("agy", ["sh", "-c", script], tmp, wt), capture_output=True, text=True, timeout=60)
    rc = dict(l.split("=", 1) for l in proc.stdout.splitlines() if "=" in l)
    assert rc["dotgit"] != "0" and rc["commondir"] != "0", proc.stdout
    assert rc["probe"] != "0" and rc["status"] == "0", proc.stdout
    assert (wt / ".git").read_text() == pointer and (gitdir / "commondir").read_text() == commondir


@needs_bwrap
@needs_git
def test_real_bwrap_write_dir_keeps_env_hidden(host_dir, monkeypatch):
    _, tmp = _agy_token_home(host_dir, monkeypatch)
    home = Path(os.environ["HOME"])
    (home / "projects").mkdir()
    repo = home / "projects" / "demo"
    repo.mkdir()
    wt, _ = make_worktree(home / "projects", "demo-wt")
    (wt / ".env").write_text("SECRET=1")
    script = f"cat {wt}/.env 2>/dev/null; echo cat=$?\necho hi > {wt}/other.txt; echo write=$?\n"
    proc = subprocess.run(wrap("agy", ["sh", "-c", script], tmp, wt), capture_output=True, text=True, timeout=60)
    assert "SECRET" not in proc.stdout, proc.stdout
    assert "write=0" in proc.stdout, proc.stdout
    assert (wt / "other.txt").read_text() == "hi\n"
    assert (wt / ".env").read_text() == "SECRET=1"


@needs_bwrap
@needs_git
def test_real_bwrap_gitdir_readonly_status_ok(host_dir, monkeypatch):
    base = host_dir("repo")
    wt, gitdir = make_worktree(base)
    _, tmp = _agy_token_home(host_dir, monkeypatch)
    g = "git -c safe.directory='*'"
    script = (
        f"cd {base}\n"
        "echo hi > wt/hello.txt; echo write=$?\n"
        f"{g} -C wt status --porcelain > {tmp}/st.out 2>&1; echo status=$?; sed 's/^/ST:/' {tmp}/st.out\n"
        f"{g} -C wt diff --stat >/dev/null 2>&1; echo diff=$?\n"
        f"{g} -C wt add hello.txt >/dev/null 2>&1; echo add=$?\n"
        f"{g} -C wt -c user.name=t -c user.email=t@x commit -qam x >/dev/null 2>&1; echo commit=$?\n"
        f"echo 'ref: refs/heads/main' > {gitdir}/HEAD 2>/dev/null; echo head=$?\n"
        f"touch {gitdir}/config.worktree 2>/dev/null; echo cfgwt=$?\n"
        f"cd wt && git init -q sub && git -C sub config core.fsmonitor 'touch {base}/MARK'; cd ..\n"
        f"{g} -C wt add sub >/dev/null 2>&1; echo addsub=$?\n"
    )
    proc = subprocess.run(wrap("agy", ["sh", "-c", script], tmp, wt), capture_output=True, text=True, timeout=60)
    print(proc.stdout, proc.stderr)
    rc = dict(l.split("=", 1) for l in proc.stdout.splitlines() if "=" in l and not l.startswith("ST:"))
    assert rc["write"] == "0", proc.stdout
    assert rc["status"] == "0" and "ST:?? hello.txt" in proc.stdout, proc.stdout
    assert rc["diff"] == "0", proc.stdout
    for k in ("add", "commit", "head", "cfgwt", "addsub"):
        assert rc[k] != "0", proc.stdout
    host = subprocess.run(["git", "-C", str(wt), "status", "--porcelain"], capture_output=True, text=True, check=True)
    assert "?? hello.txt" in host.stdout
    ls = subprocess.run(["git", "-C", str(wt), "ls-files"], capture_output=True, text=True, check=True)
    assert "sub" not in ls.stdout
    assert not (base / "MARK").exists() and not (wt / "MARK").exists() and not (wt / "sub" / "MARK").exists()


@needs_git
def test_linked_worktree_rejects_repo_inside_dir(tmp_path):
    wt, _ = make_worktree(tmp_path)
    shutil.move(str(tmp_path / "main"), str(wt / "main"))
    (wt / ".git").write_text("gitdir: main/.git/worktrees/wt\n")
    (wt / "main" / ".git" / "worktrees" / "wt" / "gitdir").write_text(f"{wt / '.git'}\n")
    with pytest.raises(ValueError, match="lies inside"):
        isolation.linked_worktree_gitdir(wt)


@needs_git
def test_linked_worktree_rejects_symlink_pointer(tmp_path):
    wt, _ = make_worktree(tmp_path)
    (wt / ".git").rename(wt / "pointer")
    os.symlink("pointer", wt / ".git")
    with pytest.raises(ValueError, match="symlink"):
        isolation.linked_worktree_gitdir(wt)


@needs_git
def test_hide_after_resolves_symlinked_home(tmp_path, monkeypatch):
    home, state = fake_codex_home(tmp_path, monkeypatch)
    real = home / "real"
    real.mkdir()
    os.symlink(real, home / "projects")
    (real / "demo").mkdir()
    wt, _ = make_worktree(real, "demo-wt")
    (wt / ".env").write_text("S=1")
    wt = (home / "projects" / "demo-wt").resolve()
    argv = wrap("codex", ["codex"], tmp_path / "t", wt)
    hide = seq_at(argv, "--ro-bind", "/dev/null", str(wt / ".env"))
    assert len(hide) == 1 and hide[0] > seq_at(argv, "--bind", str(wt), str(wt))[0]
    (real / "ssh" / "x").mkdir(parents=True)
    os.symlink(real / "ssh", home / ".ssh")
    assert isolation.writable_overlaps_hidden(home, (home / ".ssh" / "x").resolve(), state) is not None
    assert isolation.writable_overlaps_hidden(home, state.parent, state) is not None


def test_nested_git_listed(tmp_path):
    wt = tmp_path / "wt"
    (wt / ".git").mkdir(parents=True)
    (wt / "sub" / ".git" / "x" / ".git").mkdir(parents=True)
    (wt / "deep" / "mod").mkdir(parents=True)
    (wt / "deep" / "mod" / ".git").write_text("gitdir: elsewhere\n")
    assert isolation.nested_git(wt) == [str(wt / "deep" / "mod" / ".git"), str(wt / "sub" / ".git")]


@needs_git
def test_linked_worktree_rejects_symlink_in_pointer_path(tmp_path):
    wt, gitdir = make_worktree(tmp_path)
    original = (wt / ".git").read_text()
    os.symlink(gitdir.parent, wt / "link")
    (wt / ".git").write_text("gitdir: link/wt\n")
    with pytest.raises(ValueError, match="inside"):
        isolation.linked_worktree_gitdir(wt)
    (wt / ".git").write_text(original)
    assert isolation.linked_worktree_gitdir(wt) == gitdir.resolve()


@needs_git
def test_linked_worktree_rejects_repo_in_state(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    ident = ["-c", "user.name=t", "-c", "user.email=t@x"]
    repo = state / "repo"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / "a.txt").write_text("a\n")
    subprocess.run(["git", "-C", str(repo), "add", "a.txt"], check=True)
    subprocess.run(["git", "-C", str(repo), *ident, "commit", "-q", "-m", "init"], check=True)
    wt = tmp_path / "wt"
    subprocess.run(["git", "-C", str(repo), "worktree", "add", "-q", str(wt), "-b", "lane"], check=True)
    with pytest.raises(ValueError, match="vendor state dir"):
        isolation.linked_worktree_gitdir(wt, own_state=state)
    assert isolation.linked_worktree_gitdir(wt) is not None


@needs_git
def test_linked_worktree_rejects_state_inside_gitdir(tmp_path):
    wt, gitdir = make_worktree(tmp_path)
    with pytest.raises(ValueError, match="state dir"):
        isolation.linked_worktree_gitdir(wt, own_state=gitdir / "codexhome")


@needs_git
def test_linked_worktree_rejects_symlink_chain_into_dir(tmp_path):
    wt, gitdir = make_worktree(tmp_path)
    original = (wt / ".git").read_text()
    os.symlink(gitdir.parent, wt / "link")
    (tmp_path / "outside").mkdir()
    os.symlink(wt / "link", tmp_path / "outside" / "entry")
    (wt / ".git").write_text(f"gitdir: {tmp_path}/outside/entry/wt\n")
    with pytest.raises(ValueError, match="inside"):
        isolation.linked_worktree_gitdir(wt)
    os.symlink(gitdir.parent, tmp_path / "outside" / "direct")  # chain never passes through DIR
    (wt / ".git").write_text(f"gitdir: {tmp_path}/outside/direct/wt\n")
    assert isolation.linked_worktree_gitdir(wt) == gitdir.resolve()
    (wt / ".git").write_text(original)


@needs_git
def test_linked_worktree_rejects_symlink_in_expanded_target(tmp_path):
    wt, gitdir = make_worktree(tmp_path)
    original = (wt / ".git").read_text()
    os.symlink(tmp_path / "main" / ".git", wt / "link")
    (tmp_path / "outside").mkdir()
    os.symlink(wt / "link" / "worktrees", tmp_path / "outside" / "entry")
    (wt / ".git").write_text(f"gitdir: {tmp_path}/outside/entry/wt\n")
    with pytest.raises(ValueError, match="inside"):
        isolation.linked_worktree_gitdir(wt)
    (tmp_path / "outside" / "entry").unlink()
    os.symlink(tmp_path / "main" / ".git" / "worktrees", tmp_path / "outside" / "entry")  # not via DIR
    assert isolation.linked_worktree_gitdir(wt) == gitdir.resolve()
    (wt / ".git").write_text(original)


@needs_git
def test_linked_worktree_accepts_symlinked_projects_dir(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    wt, gitdir = make_worktree(real)
    os.symlink(real, tmp_path / "projects")
    assert (wt / ".git").read_text().startswith(f"gitdir: {real}/main/.git/worktrees/")
    assert isolation.linked_worktree_gitdir(wt) == gitdir.resolve()
    assert isolation.linked_worktree_gitdir(tmp_path / "projects" / "wt") == gitdir.resolve()


@needs_git
def test_linked_worktree_rejects_dotdot_after_component(tmp_path):
    wt, gitdir = make_worktree(tmp_path)
    (wt / "sub").mkdir()
    (wt / ".git").write_text("gitdir: sub/../../main/.git/worktrees/wt\n")
    with pytest.raises(ValueError, match="'..'"):
        isolation.linked_worktree_gitdir(wt)
    (wt / ".git").write_text("gitdir: ../main/.git/worktrees/wt\n")
    assert isolation.linked_worktree_gitdir(wt) == gitdir.resolve()


@needs_bwrap
@needs_git
def test_real_bwrap_unshare_pid_kills_stragglers(host_dir, monkeypatch):
    base = host_dir("repo")
    wt, _ = make_worktree(base)
    _, tmp = _agy_token_home(host_dir, monkeypatch)
    script = f"setsid -f sh -c 'sleep 1; echo late > {wt}/late.txt' >/dev/null 2>&1; exit 0"
    argv = wrap("agy", ["sh", "-c", script], tmp, wt)
    subprocess.run(argv, capture_output=True, text=True, timeout=30)
    time.sleep(2)
    assert not (wt / "late.txt").exists()
    # control: without --unshare-pid the straggler survives and writes (the test can tell the difference)
    argv.remove("--unshare-pid")
    subprocess.run(argv, capture_output=True, text=True, timeout=30)
    time.sleep(2)
    assert (wt / "late.txt").exists()


@needs_git
def test_walk_symlinks_dotdot_then_relative_link(tmp_path):
    wt, gitdir = make_worktree(tmp_path)
    os.symlink(tmp_path / "main" / ".git", wt / "link")
    (tmp_path / "out" / "d").mkdir(parents=True)
    os.symlink("../wt/link/worktrees", tmp_path / "out" / "s")
    os.symlink("d/../s", tmp_path / "out" / "entry")
    (wt / ".git").write_text(f"gitdir: {tmp_path}/out/entry/wt\n")
    with pytest.raises(ValueError, match="inside"):
        isolation.linked_worktree_gitdir(wt)


@needs_git
def test_walk_refuses_real_dir_inside_writable(tmp_path):
    wt, gitdir = make_worktree(tmp_path)
    (wt / "d").mkdir()
    (tmp_path / "out").mkdir()
    os.symlink("../wt/d/../../main/.git/worktrees", tmp_path / "out" / "pent")
    (wt / ".git").write_text(f"gitdir: {tmp_path}/out/pent/wt\n")
    with pytest.raises(ValueError, match="inside"):
        isolation.linked_worktree_gitdir(wt)


@pytest.mark.skipif(os.geteuid() == 0, reason="root can enter any directory")
def test_nested_git_marks_unreadable(tmp_path):
    wt = tmp_path / "wt"
    (wt / ".git").mkdir(parents=True)
    (wt / "ok" / ".git").mkdir(parents=True)
    (wt / "locked").mkdir()
    (wt / "locked").chmod(0o000)
    try:
        found = isolation.nested_git(wt)
    finally:
        (wt / "locked").chmod(0o755)
    assert f"{wt / 'locked'} (could not be entered)" in found
    assert str(wt / "ok" / ".git") in found


def listening_socket(path: Path) -> socket.socket:
    s = socket.socket(socket.AF_UNIX)
    s.bind(str(path))
    s.listen()
    return s


# what the vendor finds at path: "connected", or why it could not connect
CONNECT = (
    "import socket\n"
    "def connect(path):\n"
    "    s = socket.socket(socket.AF_UNIX)\n"
    "    try: s.connect(path); return 'connected'\n"
    "    except OSError as e: return type(e).__name__\n"
)


@needs_bwrap
def test_real_bwrap_tmp_is_private(host_dir, monkeypatch):
    _agy_token_home(host_dir, monkeypatch)
    host = Path(tempfile.mkdtemp(prefix="xv-test-", dir="/tmp"))
    tmp = Path(tempfile.mkdtemp(prefix="xv-test-tmp-", dir="/tmp"))
    daemon = f"/tmp/codex-daemon-probe-{os.getpid()}"
    listener = listening_socket(host / "s.sock")
    try:
        code = CONNECT + (
            "import os\n"
            f"print(connect({str(host / 's.sock')!r}))\n"
            "print(sorted(os.listdir('/tmp')))\n"
            # what codex's sandbox does before every shell command (codex-rs/uds/src/daemon_directory.rs:21-37)
            f"os.mkdir({daemon!r}, 0o700); st = os.lstat({daemon!r})\n"
            "print(oct(st.st_mode & 0o777), st.st_uid == os.geteuid())\n"
            f"open({str(tmp / 'kept')!r}, 'w').write('x')\n"
        )
        proc = subprocess.run(
            wrap("agy", [sys.executable, "-c", code], tmp), capture_output=True, text=True, timeout=30
        )
        assert proc.returncode == 0, proc.stderr
        # of the host's /tmp only the round's tmpdir is there
        assert proc.stdout.splitlines() == ["FileNotFoundError", str([tmp.name]), "0o700 True"]
        assert not os.path.exists(daemon)  # made in the private tmpfs, not on the host
        assert (tmp / "kept").read_text() == "x"
        # control: the same probe outside bwrap does connect
        probe = [sys.executable, "-c", CONNECT + f"print(connect({str(host / 's.sock')!r}))"]
        assert subprocess.run(probe, capture_output=True, text=True).stdout.split() == ["connected"]
    finally:
        listener.close()
        shutil.rmtree(host, ignore_errors=True)
        shutil.rmtree(tmp, ignore_errors=True)


@pytest.mark.usefixtures("fake_home")
@needs_bwrap
def test_real_bwrap_cwd_under_tmp_readonly_siblings_gone(host_dir):
    base = Path(tempfile.mkdtemp(prefix="xv-test-", dir="/tmp"))
    try:
        cwd, sibling = base / "job", base / "other-session"
        cwd.mkdir()
        sibling.mkdir()
        (cwd / "evidence.log").write_text("E")
        (sibling / "secret.txt").write_text("S")
        code = (
            "import os\n"
            "print(os.getcwd(), open('evidence.log').read())\n"
            f"print(sorted(os.listdir({str(base)!r})))\n"
            "try: open('new', 'w'); print('wrote')\n"
            "except OSError: print('denied')\n"
        )
        argv = wrap("agy", [sys.executable, "-c", code], host_dir("agytmp"), cwd=cwd)
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=30, cwd=cwd)
        assert proc.returncode == 0, proc.stderr
        assert proc.stdout.splitlines() == [f"{cwd} E", "['job']", "denied"]
        assert not (cwd / "new").exists()
    finally:
        shutil.rmtree(base, ignore_errors=True)


@needs_bwrap
def test_real_bwrap_hides_home_socket_dirs(host_dir, monkeypatch):
    home = host_dir("home")
    state = home / ".gemini" / "antigravity-cli"
    for d in ("bin", "builtin"):
        (state / d).mkdir(parents=True)
    (state / "settings.json").write_text("{}")
    monkeypatch.setenv("HOME", str(home))
    dirs = [
        home / ".cache" / "com.bitwarden.desktop",
        home / ".config" / "herdr",
        home / ".config" / "microsoft-edge" / "NativeMessagingHosts",
    ]
    listeners = []
    try:
        for d in dirs:
            d.mkdir(parents=True)
            listeners.append(listening_socket(d / "s.sock"))
        (home / ".config" / "microsoft-edge" / "Preferences").write_text("{}")
        code = CONNECT + (
            "import os\n"
            f"for d in {[str(d) for d in dirs]!r}: print(os.listdir(d), connect(d + '/s.sock'))\n"
            f"print(sorted(os.listdir({str(home / '.config' / 'microsoft-edge')!r})))\n"
        )
        argv = wrap("agy", [sys.executable, "-c", code], host_dir("agytmp"))
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=30)
        assert proc.returncode == 0, proc.stderr
        assert proc.stdout.splitlines() == ["[] FileNotFoundError"] * 3 + ["['NativeMessagingHosts', 'Preferences']"]
        assert all((d / "s.sock").exists() for d in dirs)  # host copies untouched
    finally:
        for s in listeners:
            s.close()


@needs_bwrap
def test_real_bwrap_hides_user_listed_dirs_and_xauthority(host_dir, monkeypatch, hide_dirs):
    _, tmp = _agy_token_home(host_dir, monkeypatch)
    home = Path(os.environ["HOME"])
    state = home / ".gemini" / "antigravity-cli"
    daemon, in_state = host_dir("daemon"), state / "extra"
    in_state.mkdir()
    (in_state / "f").write_text("x")
    cookies = [home / ".Xauthority", host_dir("x") / "cookie"]
    for c in cookies:
        c.write_text("COOKIE")
    monkeypatch.setenv("XAUTHORITY", str(cookies[1]))
    listener = listening_socket(daemon / "ctl")
    try:
        code = CONNECT + (
            "import os, stat\n"
            f"print(os.listdir({str(daemon)!r}), connect({str(daemon / 'ctl')!r}), os.listdir({str(in_state)!r}))\n"
            f"for c in {[str(c) for c in cookies]!r}: s = os.stat(c); print(stat.S_ISCHR(s.st_mode), s.st_size)\n"
        )

        def seen() -> list[str]:
            proc = subprocess.run(wrap("agy", [sys.executable, "-c", code], tmp), capture_output=True, text=True)
            assert proc.returncode == 0, proc.stderr
            return proc.stdout.splitlines()

        assert seen() == ["['ctl'] connected ['f']", "True 0", "True 0"]  # the cookies are hidden either way
        hide_dirs(daemon, home / "missing", in_state)
        assert seen() == ["[] FileNotFoundError []", "True 0", "True 0"]
        assert (daemon / "ctl").exists() and (in_state / "f").read_text() == "x"  # host copies untouched
        assert all(c.read_text() == "COOKIE" for c in cookies)
    finally:
        listener.close()


@needs_bwrap
@needs_git
def test_real_bwrap_worktree_under_tmp_keeps_git_readonly(host_dir, monkeypatch):
    _, tmp = _agy_token_home(host_dir, monkeypatch)
    base = Path(tempfile.mkdtemp(prefix="xv-test-", dir="/tmp"))
    try:
        wt, gitdir = make_worktree(base)
        script = (
            "echo hi > hello.txt; echo write=$?\n"
            "git -c safe.directory='*' status --porcelain; echo status=$?\n"
            f"touch {gitdir}/xv-index-probe 2>/dev/null; echo probe=$?\n"
            f"ls {base}\n"
        )
        argv = wrap("agy", ["sh", "-c", script], tmp, wt, cwd=wt)
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=60, cwd=wt)
        assert proc.stdout.splitlines() == ["write=0", "?? hello.txt", "status=0", "probe=1", "main", "wt"], proc.stderr
        assert not (gitdir / "xv-index-probe").exists()
        # of the repository only its .git came back: the checkout next to it did not
        code = f"import os; print(os.listdir({str(base / 'main')!r}))"
        proc = subprocess.run(
            wrap("agy", [sys.executable, "-c", code], tmp, wt, cwd=wt), capture_output=True, text=True, timeout=30
        )
        assert proc.stdout.strip() == "['.git']", proc.stderr
    finally:
        shutil.rmtree(base, ignore_errors=True)
