# Read-only isolation for vendor CLIs. agy and codex share one bubblewrap layout (_bwrap): read-only root,
# writable own state dir with config-like entries re-protected, writable tmpdir, secrets and sockets hidden.
# codex's own inner sandbox (-s read-only) stays as a second layer. --unshare-pid gives the vendor its own pid
# namespace: leftover background processes die with bwrap and host pids (/proc/<pid>/root) are invisible.
# XV_NO_PIDNS=1 (read-only jobs only) drops it where a fresh /proc cannot be mounted, e.g. a Docker container.
# On macOS agy gets the same layout as a Seatbelt profile run by sandbox-exec (_seatbelt). codex runs unwrapped off
# Linux: on macOS its own -s read-only is itself a Seatbelt sandbox, and Seatbelt cannot be applied twice.
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path


class UnsupportedPlatform(Exception):
    pass


# Home-relative credential paths hidden from the sandboxed vendor: SSH and GPG keys, cloud, Kubernetes and GitHub CLI
# logins, git / npm / Postgres / netrc credentials, and the Claude Code and codex login tokens.
SECRET_PATHS = (
    ".ssh",
    ".aws",
    ".gnupg",
    ".config/gh",
    ".kube",
    ".git-credentials",
    ".npmrc",
    ".pgpass",
    ".netrc",
    ".claude/.credentials.json",
    ".codex/auth.json",
    # agy login token and conversation store; agy itself keeps them via own_state
    ".gemini/antigravity-cli/antigravity-oauth-token",
    ".gemini/antigravity-cli/conversations",
    # Gemini OAuth tokens and account list
    ".gemini/oauth_creds.json",
    ".gemini/google_accounts.json",
    # browser profiles (cookies, saved logins)
    ".mozilla",
    ".config/google-chrome",
    ".config/chromium",
    ".config/BraveSoftware",
    # Bitwarden CLI session / vault data
    ".config/Bitwarden CLI",
    # gcloud credentials, Docker registry logins, pass(1) password store
    ".config/gcloud",
    ".docker/config.json",
    ".password-store",
    # Claude Code account state and conversation transcripts
    ".claude.json",
    ".claude/projects",
    # the X11 cookie: with it a program can reach the display (keystrokes, screen); see also _xauthority
    ".Xauthority",
    # codex conversation transcripts and prompt history
    ".codex/sessions",
    ".codex/history.jsonl",
    # macOS browser profiles and Bitwarden CLI data
    "Library/Application Support/Google/Chrome",
    "Library/Application Support/Chromium",
    "Library/Application Support/BraveSoftware",
    "Library/Application Support/Firefox",
    "Library/Cookies",
    "Library/Application Support/Bitwarden CLI",
    # the rest of the chezmoi settings' sandbox denyRead / credentials list: API key, webhooks, agent PAT, router logins
    ".config/anthropic/api_key",
    ".config/cc-director/slack-webhook",
    ".config/cc-director/slack-webhook-mail",
    ".config/claude-agent/gh-token",
    ".config/mikrotik-check",
)

# Home-relative glob patterns for secret files: per-project .env, .env.* and .envrc, the chezmoi age key per machine,
# and Claude Code channel plugin .env files.
SECRET_GLOBS = (
    "projects/*/.env",
    "projects/*/.env.*",
    "projects/*/*/.env",
    "projects/*/*/.env.event",
    "projects/*/.envrc",
    ".config/chezmoi/key-*.txt",
    ".claude/channels/*/.env",
)

# Under ~/.gemini/antigravity-cli: config (hooks / MCP) and built-in skills stay read-only. bin/ (the agentapi
# launcher script) is a per-round throwaway copy: agy rewrites bin/agentapi before every run_command, so a
# read-only bin fails every shell command, while the host's bin/ must not be changed (a later unsandboxed run loads it).
STATE_READONLY = ("settings.json", "builtin")
STATE_SHADOW = ("bin",)

# Under ~/.codex (or $CODEX_HOME): config, instructions and hook / rule / skill / plugin / agent dirs that a
# later unsandboxed codex run would load. *.config.toml profile files are added at wrap time.
CODEX_STATE_READONLY = ("config.toml", "AGENTS.md", "hooks", "rules", "skills", "plugins", "agents")
CODEX_STATE_REQUIRED = ("config.toml", "hooks")

# Inside _bwrap this is a private, empty, writable tmpfs: programs on the host keep listening sockets all over the
# real one (X11, tmux, a codex app-server, Claude Code, Chromium's SingletonSocket), and a read-only mount does not
# stop connect(). codex's sandbox also has to create <this>/codex-daemon-<uid> (a fixed path, whatever TMPDIR says)
# before every shell command: while /tmp was the host's, read-only, every command of a job failed with "error
# building bubblewrap command: Read-only file system (os error 30)" unless a codex outside xv had made the directory
# (codex 0.171.0 to 0.177.1, 2026-12-11).
TMP = "/tmp"

# Home-relative glob patterns for directories that hold listening sockets of desktop programs, hidden like the ones
# under /run: the Bitwarden desktop app's own directory, the sockets it puts into the native-messaging directory of
# each Chromium-family browser (Flatpak installs included), and herdr's.
SOCKET_DIRS = (
    ".cache/com.bitwarden.desktop",
    ".config/herdr",
    ".config/*/NativeMessagingHosts",
    ".var/app/*/config/*/NativeMessagingHosts",
    ".var/app/*/.mozilla/native-messaging-hosts",
)

# Directories of this machine that xv cannot know about (a daemon's control socket in a project directory): the
# user lists them in this file under $XDG_CONFIG_HOME (default ~/.config), one absolute path per line, and _bwrap
# hides each one that exists. Blank lines and lines that start with # are skipped. A file and not an environment
# variable, so that every xv call applies it, whatever environment its caller happens to have.
HIDE_DIRS_FILE = "xvendor/hide-dirs"

# Only the system copy: a sandbox-exec earlier on PATH could be anything.
SANDBOX_EXEC = "/usr/bin/sandbox-exec"

# Programs that hand work to something outside the sandbox (LaunchServices, AppleEvents, launchd) or read the
# screen or clipboard. Seatbelt cannot stop the services themselves: denying their mach-lookup or appleevent-send
# left `open` and `osascript` working (measured on macOS 26.5, 2026-10-15). Denying the programs is friction against
# copy-paste payloads only; a program calling the same APIs directly is not stopped.
EXEC_DENY = (
    "/usr/bin/open",
    "/usr/bin/osascript",
    "/usr/bin/osacompile",
    "/usr/bin/automator",
    "/usr/bin/shortcuts",
    "/bin/launchctl",
    "/usr/sbin/screencapture",
    "/usr/bin/pbpaste",
    "/usr/bin/pbcopy",
)
# The one unix socket outside the writable dirs a vendor needs: DNS resolution goes through mDNSResponder.
UNIX_SOCKET_ALLOW = ("/private/var/run/mDNSResponder",)


def check(vendor: str) -> None:
    """Raise UnsupportedPlatform when vendor cannot be run read-only here (R3: refuse, never degrade)."""
    if vendor not in ("codex", "agy"):
        raise UnsupportedPlatform(f"no isolation defined for vendor {vendor!r}")
    if vendor == "codex" and sys.platform != "linux":
        return
    if sys.platform == "darwin":
        if not os.path.exists(SANDBOX_EXEC):
            raise UnsupportedPlatform(f"{vendor} needs {SANDBOX_EXEC} for read-only isolation; not found")
        return
    if sys.platform != "linux":
        raise UnsupportedPlatform(f"{vendor} needs bubblewrap for read-only isolation; not available on {sys.platform}")
    if shutil.which("bwrap") is None:
        raise UnsupportedPlatform(f"{vendor} needs bubblewrap (bwrap) for read-only isolation; bwrap not found")


def pidns_error() -> str | None:
    """bwrap's error when it cannot run with its own pid namespace here, else None. Docker masks parts of /proc
    (/proc/kcore, /proc/keys), and the kernel then refuses the fresh /proc mount a new pid namespace needs."""
    probe = subprocess.run(
        ["bwrap", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--unshare-pid", "true"],
        capture_output=True,
        text=True,
    )
    if probe.returncode == 0:
        return None
    return probe.stderr.strip() or f"rc={probe.returncode}"


def _secret_items(home: Path, own_state: Path | None) -> list[tuple[Path, list[str]]]:
    """(path, bwrap args) masking SECRET_PATHS / SECRET_GLOBS under home, skipping anything inside own_state."""
    out = []
    home = home.resolve()
    if own_state is not None:
        own_state = own_state.resolve()
    paths = [home / rel for rel in SECRET_PATHS]
    for pattern in SECRET_GLOBS:
        paths += [p for p in home.glob(pattern) if p.is_file()]
    if (xauth := _xauthority()) is not None:
        paths.append(xauth)
    # a symlinked dir must mask the real path the vendor can also reach; $XAUTHORITY often names ~/.Xauthority again
    for p in dict.fromkeys(p.resolve() for p in paths):
        if own_state is not None and p.is_relative_to(own_state):
            continue
        if p.is_dir():
            out.append((p, ["--tmpfs", str(p)]))
        elif p.is_file():
            out.append((p, ["--ro-bind", "/dev/null", str(p)]))
    return out


def _xauthority() -> Path | None:
    """The file $XAUTHORITY names, resolved, or None: where a session keeps the X11 cookie when not in ~/.Xauthority."""
    raw = os.environ.get("XAUTHORITY")
    return Path(raw).resolve() if raw and Path(raw).is_file() else None


def hide_dirs_file() -> Path:
    """The file where the user lists more directories to hide (see HIDE_DIRS_FILE). A relative $XDG_CONFIG_HOME
    is ignored, as the XDG base directory specification says: it would name a file in the job's directory."""
    base = os.environ.get("XDG_CONFIG_HOME")
    return (Path(base) if base and os.path.isabs(base) else Path.home() / ".config") / HIDE_DIRS_FILE


def user_hide_dirs(
    state: Path | None = None, tmpdir: Path | None = None, cwd: Path | None = None, writable: Path | None = None
) -> tuple[list[Path], list[str]]:
    """(the directories hide_dirs_file() lists that exist, resolved; the entries that do not exist). No file, no
    directories. The arguments are what a job cannot run without. Raises ValueError, worded '<file>:<line>: <why>',
    when the file cannot be read, when an entry is not an absolute path, when it exists and is not a directory, or
    when it holds one of the arguments: skipping it would leave in view what the user meant to hide. An entry
    inside writable is refused too, existing or not: the round would end as done with what the vendor wrote
    there gone."""
    file = hide_dirs_file()
    try:
        lines = file.read_text(encoding="utf-8", errors="replace").splitlines()
    except FileNotFoundError:
        return [], []
    except OSError as e:
        raise ValueError(f"{file}: cannot read the list of directories to hide: {e.strerror}") from None
    needed = (
        (state, "the vendor's state directory"),
        (tmpdir, "xv's temporary directory"),
        (cwd, "the job's directory"),
        (writable, "the --write directory"),
    )
    hidden: list[Path] = []
    missing: list[str] = []
    for n, line in enumerate(lines, 1):
        raw = line.strip()
        if not raw or raw.startswith("#"):
            continue
        if not os.path.isabs(raw):
            raise ValueError(f"{file}:{n}: {raw!r} is not an absolute path")
        d = Path(raw).resolve()
        if writable is not None and d != (w := writable.resolve()) and d.is_relative_to(w):
            raise ValueError(
                f"{file}:{n}: {d} is inside {writable}, the --write directory; what the vendor writes there would be lost"
            )
        if not d.exists():
            missing.append(raw)
            continue
        if not d.is_dir():
            raise ValueError(f"{file}:{n}: {raw} is not a directory; list the directory that holds it")
        for path, role in needed:
            if path is not None and path.resolve().is_relative_to(d):
                raise ValueError(f"{file}:{n}: {d} would hide {path}, {role}")
        hidden.append(d)
    return hidden, missing


def _hide_secrets(home: Path, own_state: Path | None) -> list[str]:
    """bwrap args masking SECRET_PATHS / SECRET_GLOBS under home, skipping anything inside own_state."""
    return [a for _, args in _secret_items(home, own_state) for a in args]


def writable_overlaps_hidden(home: Path, writable: Path, own_state: Path) -> str | None:
    """The path that writable (already resolved) equals or sits under among own_state and the paths xv hides
    from the vendor, or None."""
    state = own_state.resolve()
    if writable.is_relative_to(state) or state.is_relative_to(writable):
        return str(own_state)
    return _under_hidden(home, writable)


def _under_hidden(home: Path, path: Path) -> str | None:
    """The SECRET_PATHS / SECRET_GLOBS entry that path (already resolved) equals or sits under, or None."""
    home = home.resolve()
    for rel in SECRET_PATHS:
        if path.is_relative_to((home / rel).resolve()):
            return str(home / rel)
    for pattern in SECRET_GLOBS:
        for p in home.glob(pattern):
            if path.is_relative_to(p.resolve()):
                return str(p)
    return None


def state_dir(vendor: str) -> Path:
    """The vendor's own writable state dir."""
    if vendor == "codex":
        return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    return Path.home() / ".gemini" / "antigravity-cli"


def tmp_cwd_error(path: Path, tmpdir: Path, role: str = "the job's directory") -> str | None:
    """Why _bwrap will not put path (already resolved) back into its private /tmp, or None. tmpdir is xv's temporary
    directory for the round, or the directory it will be made in, resolved too. role names what path is to the job:
    its directory, the --write directory or that directory's repository."""
    if not path.is_relative_to(TMP):
        return None
    if path == Path(TMP) or tmpdir.is_relative_to(path):
        return (
            f"{path} cannot be {role}: {TMP} is private inside the sandbox, and xv puts single directories "
            f"back into it, not {TMP} itself or a directory that holds everyone's temporary files; use a subdirectory"
        )
    # a socket directory of the host (X11, tmux, a codex app-server), or a directory above one, must not come back
    try:
        found = _socket_under(path)
    except OSError as e:
        # a directory that can be entered but not listed can still hold a socket with a known name
        return f"{path} cannot be {role}: xv could not look for unix sockets in it: {e}"
    if found:
        return (
            f"{path} cannot be {role}: it holds the unix socket {found}, which the vendor could "
            f"connect to once xv puts the directory back into the sandbox's private {TMP}"
        )
    return None


def _socket_under(top: Path) -> str | None:
    """The path of a unix socket somewhere under top, or None. Raises OSError for a directory it cannot list."""
    stack = [str(top)]
    while stack:
        try:
            entries = list(os.scandir(stack.pop()))
        except FileNotFoundError:  # gone since its parent was listed
            continue
        for e in entries:
            if e.is_dir(follow_symlinks=False):
                stack.append(e.path)
            elif not e.is_file(follow_symlinks=False) and not e.is_symlink():
                try:
                    if stat.S_ISSOCK(e.stat(follow_symlinks=False).st_mode):
                        return e.path
                except OSError:  # gone since the listing
                    continue
    return None


def wrap(
    vendor: str,
    argv: list[str],
    tmpdir: Path,
    writable: Path | None = None,
    pidns: bool = True,
    cwd: Path | None = None,
) -> list[str]:
    """Return argv wrapped so the vendor CLI cannot write outside its own state dirs (spec R3),
    plus writable when given (--write mode). pidns=False leaves out bwrap's --unshare-pid. cwd (already resolved)
    is the directory the job runs in: bwrap puts it back, read-only, when it lies under its private /tmp."""
    check(vendor)
    if vendor == "codex":
        if sys.platform != "linux":
            print(f"xv: codex runs without xv isolation on {sys.platform}", file=sys.stderr)
            return list(argv)
        state = state_dir("codex")
        protect = list(CODEX_STATE_READONLY)
        extra = sorted(p.name for p in state.glob("*.config.toml")) if state.is_dir() else []
        return _bwrap(
            "codex", argv, tmpdir, state, protect + extra, CODEX_STATE_REQUIRED, state, writable, pidns=pidns, cwd=cwd
        )
    state = state_dir("agy")
    if sys.platform == "darwin":
        return _seatbelt(
            "agy",
            argv,
            tmpdir,
            state,
            STATE_READONLY + STATE_SHADOW,
            STATE_READONLY + STATE_SHADOW,
            writable,
            fake_home=True,
        )
    return _bwrap(
        "agy",
        argv,
        tmpdir,
        state,
        STATE_READONLY,
        STATE_READONLY + STATE_SHADOW,
        state,
        writable,
        shadow_entries=STATE_SHADOW,
        pidns=pidns,
        cwd=cwd,
    )


def _walk_symlinks_outside(start: Path, forbidden: Path) -> None:
    """Resolve start component by component (like realpath); raise ValueError if any symlink met on the way
    lives inside forbidden (resolved), because the vendor could re-point it."""
    parts = list(Path(os.path.abspath(start)).parts)  # ('/', 'a', 'b', ...)
    cur = Path(parts.pop(0))
    hops = 0
    while parts:
        part = parts.pop(0)
        if part == ".":
            continue
        if part == "..":
            cur = cur.parent  # cur is always a physical path here, so .parent is the real parent
            if Path(os.path.realpath(cur)).is_relative_to(forbidden):
                raise ValueError(f"{cur} lies inside {forbidden} on the gitdir path")
            continue
        cur = cur / part
        if Path(os.path.realpath(cur)).is_relative_to(forbidden):
            raise ValueError(f"{cur} lies inside {forbidden} on the gitdir path")  # real dir or symlink alike
        while cur.is_symlink():
            hops += 1
            if hops > 40:
                raise ValueError(f"too many symlinks resolving {start}")
            if Path(os.path.realpath(cur.parent)).is_relative_to(forbidden):
                raise ValueError(f"{cur} is a symlink inside {forbidden} on the gitdir path")
            target = os.readlink(cur)
            if os.path.isabs(target):
                parts = list(Path(target).parts)[1:] + parts
                cur = Path("/")
            else:
                parts = list(Path(target).parts) + parts
                cur = cur.parent
            break  # the pushed-back parts are consumed by the outer loop


def linked_worktree_gitdir(writable: Path, own_state: Path | None = None) -> Path:
    """The gitdir of the linked worktree at writable (its index lives there). Raise ValueError unless writable/.git
    is a pointer file to <repo>/.git/worktrees/<name> whose commondir leads back to <repo>/.git."""

    def bad(why: str) -> ValueError:
        return ValueError(f"--write needs a linked worktree (git worktree add): {why}")

    dotgit = writable / ".git"
    if dotgit.is_symlink():
        raise bad(f"{dotgit} is a symlink")
    if not dotgit.is_file():
        raise bad(f"{dotgit} is not a worktree pointer")
    text = dotgit.read_text(encoding="utf-8", errors="replace").strip()
    if not text.startswith("gitdir:"):
        raise bad(f"{dotgit} has no gitdir line")
    ptext = text.removeprefix("gitdir:").strip()
    parts = list(Path(ptext).parts)
    while parts and parts[0] == "..":
        parts.pop(0)
    if ".." in parts:
        raise bad(f"{dotgit} has a '..' after a real path component")
    raw = Path(os.path.join(writable, ptext))
    try:
        _walk_symlinks_outside(raw, writable.resolve())
    except ValueError as e:
        raise bad(str(e)) from None
    gitdir = raw.resolve()
    if not gitdir.is_dir():
        raise bad(f"{dotgit} points at {gitdir}, which is not a directory")
    if gitdir.parent.name != "worktrees" or gitdir.parent.parent.name != ".git":
        raise bad(f"{gitdir} is not under <repo>/.git/worktrees/")
    commondir = gitdir / "commondir"
    if not commondir.is_file():
        raise bad(f"{commondir} is missing")
    if (gitdir / commondir.read_text(encoding="utf-8", errors="replace").strip()).resolve() != gitdir.parent.parent:
        raise bad(f"{commondir} does not lead back to {gitdir.parent.parent}")
    common = gitdir.parent.parent
    if common.is_relative_to(writable.resolve()):
        raise bad(f"{common} lies inside {writable}: the repository itself would become writable")
    if own_state is not None and common.is_relative_to(own_state.resolve()):
        raise bad(f"{common} lies inside the vendor state dir {own_state}, which is writable for the vendor")
    if own_state is not None and own_state.resolve().is_relative_to(common):
        raise bad(
            f"the vendor state dir {own_state} lies inside {common}, which would make the repository metadata writable"
        )
    if hit := _under_hidden(Path.home(), common):
        raise bad(f"{common} lies inside {hit}, which xv hides from the vendor")
    return gitdir


def has_gitlinks(writable: Path) -> bool:
    """True when the index of writable has submodule entries (mode 160000). Raise ValueError if git fails."""
    ls = subprocess.run(["git", "-C", str(writable), "ls-files", "-s"], capture_output=True, text=True)
    if ls.returncode != 0:
        first = ls.stderr.strip().splitlines()[:1]
        raise ValueError(f"git ls-files failed in {writable}: {first[0] if first else ''}")
    return any(line.startswith("160000 ") for line in ls.stdout.splitlines())


def nested_git(writable: Path) -> list[str]:
    """Every .git directory or file under writable other than writable/.git itself (sorted), plus directories
    that could not be entered. Does not descend into a .git directory and does not follow symlinks."""
    top = writable / ".git"
    found: list[str] = []
    errs: list[OSError] = []
    for root, dirs, files in os.walk(writable, followlinks=False, onerror=errs.append):
        for d in list(dirs):
            if d == ".git":
                dirs.remove(d)
                if Path(root) / d != top:
                    found.append(str(Path(root) / d))
        found += [str(Path(root) / f) for f in files if f == ".git" and Path(root) / f != top]
    found += [f"{e.filename} (could not be entered)" for e in errs if e.filename]
    return sorted(found)


def _bwrap(
    vendor: str,
    argv: list[str],
    tmpdir: Path,
    state: Path,
    readonly_entries,
    required_entries,
    own_state: Path,
    writable: Path | None = None,
    shadow_entries=(),
    pidns: bool = True,
    cwd: Path | None = None,
) -> list[str]:
    """Shared bwrap line: read-only root, private /tmp, hidden sockets and secrets, writable state dir with its
    config-like entries re-protected, writable tmpdir. Layout measured for agy 2026-10-12."""
    # A read-only mount does not stop connect() to path-based unix sockets. /tmp becomes an empty tmpfs (see TMP):
    # of the host's, the vendor sees only what the binds below put back, each as writable as it was before. The
    # job's own directory comes first, so that every mask and writable bind nested in it still lands on top.
    tmpdir = tmpdir.resolve()  # TMPDIR may be a symlink; the paths it is compared with below are resolved
    hide = ["--tmpfs", TMP]
    back = cwd if cwd is not None and cwd.is_relative_to(TMP) else None
    if back is not None:
        if why := tmp_cwd_error(back, tmpdir):
            raise ValueError(why)
        hide += ["--ro-bind", str(back), str(back)]

    def in_view(path: str) -> bool:
        return not Path(path).is_relative_to(TMP) or (back is not None and Path(path).is_relative_to(back))

    # Hide the whole of /run too: docker.sock, the system and user D-Bus, systemd --user and the like live there.
    if os.path.isdir("/run"):
        hide += ["--tmpfs", "/run"]
        # /etc/resolv.conf may be a symlink into /run (systemd-resolved); re-expose just that file so DNS
        # still works. bwrap mounts in order, so this bind lands on top of the tmpfs above.
        real = os.path.realpath("/etc/resolv.conf")
        if real.startswith("/run/") and os.path.isfile(real):
            hide += ["--ro-bind", real, real]
    # The tmux socket dir sits under /tmp unless TMUX_TMPDIR moves it.
    d = f"{os.environ.get('TMUX_TMPDIR') or TMP}/tmux-{os.getuid()}"
    if os.path.isdir(d) and in_view(d):
        hide += ["--tmpfs", d]
    for pattern in SOCKET_DIRS:
        for p in sorted(Path.home().glob(pattern)):
            if p.is_dir():
                hide += ["--tmpfs", str(p.resolve())]
    # the vendor reads whatever it is told to (web pages can carry injected instructions), and what it
    # reads can leave with the conversation: blank out credentials. Placed before the --bind entries below.
    # secrets that sit inside the writable dir (a worktree under ~/projects/<x>/) are masked after the --bind below
    hide_after = []
    xauth = _xauthority()
    # $XAUTHORITY under /run or the private /tmp is gone with them, unless one of these binds brings back a
    # directory that holds it: then its mask has to come after that bind (hide_last)
    brought_back = [back, tmpdir]
    xauth_gone = None
    for path, args in _secret_items(Path.home(), own_state):
        if path == xauth and (path.is_relative_to("/run") or path.is_relative_to(TMP)):
            xauth_gone = path
        elif writable is not None and path.is_relative_to(writable):
            hide_after += args
        else:
            hide += args
    # Inside the writable state dir, re-protect what a later unsandboxed run would load or execute.
    protect = []
    for rel in readonly_entries:
        p = str(state / rel)
        if not os.path.exists(p):
            if rel in required_entries:
                # a missing entry would be creatable inside the writable state dir and loaded by a later
                # unsandboxed run; refuse instead of running unprotected (R3)
                raise UnsupportedPlatform(f"{p} is missing; create it (or run {vendor} once) so it exists, then retry")
            continue
        protect += ["--ro-bind", p, p]
    # Entries the vendor must be able to write but whose host copy must not change: bind a throwaway copy.
    for rel in shadow_entries:
        src = state / rel
        if not os.path.exists(src):
            if rel in required_entries:
                raise UnsupportedPlatform(
                    f"{src} is missing; create it (or run {vendor} once) so it exists, then retry"
                )
            continue
        dst = tmpdir / "shadow" / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.rmtree(dst, ignore_errors=True)  # a tmpdir reused by a second wrap() starts from a fresh copy
        shutil.copytree(src, dst, symlinks=True)
        protect += ["--bind", str(dst), str(src)]
    tmp = str(tmpdir)
    write = []
    if writable is not None:
        # The whole gitdir stays read-only (part of the ro root): index, HEAD and config.worktree cannot change, so
        # the vendor cannot add (gitlinks included), commit, switch branches or plant config the host's git would
        # read. DIR/.git is ro-bound back after the --bind of DIR.
        common = linked_worktree_gitdir(writable, own_state).parent.parent
        # what comes back from the host's /tmp here gets the same checks as the job's directory
        for path, role in ((writable, "the --write directory"), (common, "the repository of the --write directory")):
            if not in_view(str(path)) and (why := tmp_cwd_error(path, tmpdir, role)):
                raise ValueError(why)
        if not in_view(str(common)):
            write += ["--ro-bind", str(common), str(common)]  # git in DIR reads the repository through it
        write += ["--bind", str(writable), str(writable), "--ro-bind", str(writable / ".git"), str(writable / ".git")]
        write += hide_after
        brought_back += [writable, common]
    hide_last = []
    if xauth_gone is not None and any(b is not None and xauth_gone.is_relative_to(b) for b in brought_back):
        hide_last += ["--ro-bind", "/dev/null", str(xauth_gone)]
    # The user's own list goes last, on top of every bind above, so that none of them brings a listed directory
    # back. A listed directory that holds something the job cannot run without is refused instead.
    user_hide = [a for d in user_hide_dirs(state, tmpdir, cwd, writable)[0] for a in ("--tmpfs", str(d))]
    return [
        "bwrap",
        "--ro-bind",
        "/",
        "/",
        "--dev",
        "/dev",
        "--proc",
        "/proc",
        *hide,
        "--bind",
        str(state),
        str(state),
        *protect,
        *write,
        "--bind",
        tmp,
        tmp,
        *hide_last,
        *user_hide,
        "--setenv",
        "TMPDIR",
        tmp,
        "--unsetenv",
        "TMUX",
        "--unsetenv",
        "TMUX_PANE",
        *(["--unshare-pid"] if pidns else []),
        "--die-with-parent",
        "--",
        *argv,
    ]


def _fake_home(tmpdir: Path, state: Path) -> Path:
    """Per-round HOME for agy on macOS, standing in for bwrap's bind mounts (agy has no flag for its state dir):
    each entry of the real ~/.gemini and of the state dir is a symlink back to the real path, and the profile
    decides what may be written there; bin/ is a throwaway copy instead. Library/Keychains points at the real
    one so agy still finds its login token (the Security framework looks it up under $HOME)."""
    home = tmpdir / "home"
    shutil.rmtree(home, ignore_errors=True)  # a tmpdir reused by a second wrap() starts fresh
    fstate = home / state.relative_to(Path.home())
    fstate.mkdir(parents=True)
    for e in state.parent.iterdir():
        if e.name != state.name:
            (fstate.parent / e.name).symlink_to(e)
    for e in state.iterdir():
        if e.name in STATE_SHADOW:
            shutil.copytree(e, fstate / e.name, symlinks=True)
        else:
            (fstate / e.name).symlink_to(e)
    (home / "Library").mkdir()
    (home / "Library" / "Keychains").symlink_to(Path.home() / "Library" / "Keychains")
    return home


def _seatbelt(
    vendor: str,
    argv: list[str],
    tmpdir: Path,
    state: Path,
    readonly_entries,
    required_entries,
    writable: Path | None = None,
    fake_home: bool = False,
) -> list[str]:
    """sandbox-exec line for macOS, the _bwrap layout as a Seatbelt profile. Paths go in as -D parameters, so the
    profile text needs no quoting, and are resolved first because Seatbelt matches the resolved path."""
    protect = []
    for rel in readonly_entries:
        p = state / rel
        if not os.path.exists(p):
            if rel in required_entries:
                raise UnsupportedPlatform(f"{p} is missing; create it (or run {vendor} once) so it exists, then retry")
            continue
        protect.append(p)
    allow = [state, tmpdir]
    if writable is not None:
        linked_worktree_gitdir(writable, state)  # validate only; the gitdir is outside every allowed path
        allow.append(writable)
        protect.append(writable / ".git")
    hide = [p for p, _ in _secret_items(Path.home(), state)]
    env = ["/usr/bin/env", "-u", "TMUX", "-u", "TMUX_PANE", f"TMPDIR={tmpdir}"]
    if fake_home:
        env.append(f"HOME={_fake_home(tmpdir, state)}")

    allow = [Path(os.path.realpath(p)) for p in allow]
    # A symlinked entry is protected both where it points and as the link itself, or the vendor could replace the
    # link with a file of its own (measured on macOS 26.5).
    named = [Path(os.path.realpath(p.parent)) / p.name for p in protect]
    protect = list(dict.fromkeys([*named, *(Path(os.path.realpath(p)) for p in protect)]))
    # Seatbelt matches paths, not mounts: renaming a writable dir that holds a protected or hidden entry moves the
    # entry out from under its rule (measured: rename the state dir out, edit, rename back). Pin those dirs.
    pins = {
        a
        for root in allow
        for p in [*named, *hide]
        if p != root and p.is_relative_to(root)
        for a in [p.parent, *p.parent.parents]
        if a.is_relative_to(root)
    }

    params: list[str] = []

    def refs(key: str, paths, form: str = "{}", match: str = "subpath") -> str:
        out = []
        for i, p in enumerate(paths):
            params.extend(["-D", f"{key}{i}={p}"])
            out.append(form.format(f'({match} (param "{key}{i}"))'))
        return " ".join(out)

    # Later rules win: writes are denied, then allowed under the writable dirs, then denied again for the
    # protected entries inside them.
    rules = [
        "(version 1)",
        "(allow default)",
        "(deny file-write*)",
        f'(allow file-write* (subpath "/dev") {refs("W", allow)})',
    ]
    if protect:
        rules.append(f"(deny file-write* {refs('R', protect)})")
    if pins:
        rules.append(f"(deny file-write* {refs('P', sorted(pins), match='literal')})")
    if hide:
        rules.append(f"(deny file-read* file-write* {refs('S', hide)})")
    # A read-only file system does not stop connect() to a unix socket (docker, tmux, ssh-agent): deny them all
    # but DNS and the writable dirs.
    sockets = " ".join(f'(remote unix-socket (subpath "{s}"))' for s in UNIX_SOCKET_ALLOW)
    rules += [
        "(deny network-outbound (remote unix-socket))",
        f"(allow network-outbound {sockets} {refs('U', allow, '(remote unix-socket {})')})",
        "(deny process-exec " + " ".join(f'(literal "{x}")' for x in EXEC_DENY) + ")",
        # no pid namespace here: at least keep the vendor away from processes outside its sandbox
        "(deny signal)",
        "(allow signal (target same-sandbox))",
        "(deny process-info*)",
        "(allow process-info* (target same-sandbox))",
    ]
    return [SANDBOX_EXEC, "-p", "\n".join(rules), *params, "--", *env, *argv]
