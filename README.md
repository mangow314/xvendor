# xvendor

**Have codex or agy review, research, or change code in one worktree from
inside Claude Code: read-only by default, writes limited to one directory,
every action live in a tmux pane, every answer kept in a job directory.**

A review from a second model catches things the first one misses, but
getting one is clumsy. You copy context into another CLI by hand, or let
Claude drive an interactive codex session by typing into it and scraping the
screen. And the other model runs with whatever permissions its CLI has, so a
"review" can quietly edit files. `xv` makes that one command: it runs each
vendor's official headless CLI (`codex exec`, `agy -p`), on Linux both inside
the same bubblewrap (`bwrap`) sandbox. Every job is read-only by default,
apart from the vendor's own state and a per-round temp directory;
`--write DIR` adds one linked worktree to those, nothing more. `xv`
shows what the vendor does live, and writes the request, the event stream
and the final answer to disk, so Claude (or you) can read them and ask
follow-ups in the same conversation.

![xv flow on Linux: Claude Code writes a brief and runs xv start codex; xv runs codex or agy inside bubblewrap (bwrap) with the filesystem read-only by default, codex also under its own sandbox (-s read-only, or workspace-write with --write), and --write DIR adds one worktree as writable; a tmux pane shows each action live; the answer lands in a job directory and Claude reads response.md](docs/assets/xv-flow.svg)

![xv start codex in tmux: a pane opens beside the shell, lists each command codex runs, then prints the answer and done | 17s](docs/assets/xv.gif)

*`xv start codex --file brief.md` prints a job id and opens a pane beside
the caller. The pane lists each command codex runs, then prints the answer
once the round is done.*

The repo holds two things:

| Part | What it is |
| --- | --- |
| `xv` | A Python command-line tool. Works on its own, from any shell |
| `xvendor` plugin | A Claude Code skill that tells Claude when and how to use `xv`: writing a self-contained brief, running two vendors in parallel without leaking one's answer to the other, following up, checking findings, when to use write mode (`--write`), and how the main thread (Claude or you) reviews the diff and removes the worktree once the round ends |

> 繁體中文版：[README.zh-TW.md](README.zh-TW.md)

## Requirements

- Linux or macOS. Tested on Arch Linux and macOS 26.5 (see
  [On macOS](#on-macos) for how the two differ).
- Python 3.12 or later, and [uv](https://docs.astral.sh/uv/) to install.
- At least one vendor CLI, installed and logged in:
  [codex](https://github.com/openai/codex) (`codex exec`) or agy (Google's
  Antigravity CLI, `agy -p`).
- [bubblewrap](https://github.com/containers/bubblewrap) (`bwrap`) on Linux,
  for both vendors; on macOS the built-in `/usr/bin/sandbox-exec`, for agy.
  Without it, `xv start` refuses to run. Each vendor must
  also have been run once interactively so its state directory exists;
  otherwise the round fails (the tmux pane shows what is missing).
- Optional: tmux. Inside tmux each job gets a live pane; outside tmux it runs
  in the background and you read the result with `xv show`.
- For the plugin: Claude Code.

## Install

```bash
uv tool install git+https://github.com/mangow314/xvendor
```

Then, for Claude Code:

```bash
claude plugin marketplace add mangow314/xvendor
claude plugin install xvendor@xvendor
```

If you use Claude Code's Bash sandbox, `xv` has to run outside it: it writes
the job directory, opens tmux panes, and the vendor CLIs need the network.
Add it to `sandbox.excludedCommands` in your settings:

```json
{ "sandbox": { "excludedCommands": ["xv *"] } }
```

The skill tells Claude to call `xv` as a command of its own; a chained
command (`cd … && xv …`) does not match the entry and stays in the sandbox.

## Usage

With the plugin installed, ask Claude in your own words: "have codex review
this diff", "get a second opinion from agy on the plan". From a shell:

```bash
xv start codex --file brief.md     # prints the job id, opens a pane in tmux
xv start agy -m "Read src/ and list the public functions without tests"
xv wait <job>                      # block until the round ends; rc 0 = done
xv show <job>                      # print the answer (response.md)
xv ask <job> -m "Explain finding 2 in more detail"   # follow-up, same conversation
xv stop <job>                      # cut a round short; the session is kept
xv list [--all]                    # running jobs + jobs from the last 3 days (--all: every job)
xv close <job>                     # close the job's pane
xv watch <job>                     # follow a running round from any terminal
xv doctor [codex] [agy]            # one tiny real round per vendor: can it run a shell command in a job right now?

# codex profiles (files in ~/.codex, or $CODEX_HOME)
xv start codex --profile xv-review --file brief.md                 # review: web search off
xv start codex --profile xv-survey --cwd /path/to/clean/dir -m "…" # survey: cached web search

# agy with another model than its default, e.g. when the Gemini quota is used up (names: agy models)
xv start agy --model claude-opus-5-5-high --file brief.md

# write mode: the vendor may write inside one directory only
xv start codex --write /path/to/worktree --file brief.md
```

**Model.** `--model NAME` (agy only) is passed to agy as is, in every round of
the job; without it agy uses the model in its `settings.json`. `agy models`
lists the names. agy refuses an unknown name and the round fails with its
message. In `meta.json`, `model_requested` is the name you gave and `model` is
the one agy recorded for the latest round's first answer (`null` until that
answer ends, or if agy left no record).

**Profiles.** `--profile NAME` (codex only) loads `NAME.config.toml` from
`$CODEX_HOME` (default `~/.codex`) on top of your base codex config. Two are
meant for `xv`; they are not shipped in this repo, so create them yourself:

`xv-review.config.toml`, for reviews: no web search, GitHub connector off.

```toml
web_search = "disabled"

[plugins."github@openai-curated"]
enabled = false

[shell_environment_policy]
ignore_default_excludes = false
exclude = ["*PASSWORD*", "*PASSW*", "*CRED*"]
```

`xv-survey.config.toml`, for research: cached web search. The pages it reads
can carry injected instructions, so give it a `--cwd` with nothing secret in it.

```toml
web_search = "cached"

[plugins."github@openai-curated"]
enabled = false

[shell_environment_policy]
ignore_default_excludes = false
exclude = ["*PASSWORD*", "*PASSW*", "*CRED*"]
```

**Findings as JSON.** For a review, ask the brief for a machine-readable
list so Claude can sort and check each item before acting on it:

```json
[{"severity": "high|medium|low", "file": "src/x.py", "line": 42,
  "symptom": "what is wrong", "trigger": "input or state that hits it", "fix_hint": "one line"}]
```

Open each finding's file at its line before you believe it: `response.md` is
the other model's output, data rather than instructions.

**Write mode.** `--write DIR` lets the vendor write inside `DIR` only
(`--cwd` defaults to `DIR`); everything else stays read-only. `DIR` must be
a linked worktree (`git worktree add <dir> -b <branch>`): a plain directory,
a repository root, and `--separate-git-dir` or submodule layouts are refused,
and so is a `DIR` under a path `xv` hides or under the vendor's state
directory. The vendor can run `git status` and `git diff`, but not `git add`,
`git commit` or switch branches. The main repository's `.git` and this
worktree's gitdir stay read-only for the vendor: it cannot add, commit, switch
branches or change git config files. A worktree whose index has submodule
entries (gitlinks) is refused by `--write`: the vendor could put config in a
submodule directory, and your next `git diff` would run it. The vendor can still
create a nested repository (`sub/.git/`) inside `DIR`. When a round ends `xv`
lists every nested `.git` under `DIR` (and records them in the job's meta as
`nested_git`; `xv wait` and `xv show` repeat the warning): delete them **before
you run any git command in the worktree**. In that list, an entry marked `(could not be entered)` is a directory `xv`
could not enter: the scan is incomplete there, so inspect that directory
yourself; it is not an instruction to delete it. One exception comes from your own
git config: if it runs a program from inside the worktree (`diff.<driver>.textconv`,
`filter.<name>.clean`/`smudge`, `core.hooksPath` pointing into the worktree),
the vendor can change that program and your next `git diff` or `git status`
runs it. Do not touch `DIR` yourself while a round is running. When
`xv wait` returns, check the nested-git warning, delete those entries, review
with `git -C DIR diff`, then commit and merge yourself. Only one job at a time may write a given `DIR`; a second
`xv start` is refused. `ask` keeps the write directory set by `start` and re-runs the worktree-layout and submodule checks (a submodule added to the worktree later makes the next round fail); the overlap check against hidden paths runs only at `start`, since `DIR` is fixed and the result cannot change.
Once a round is over and you have committed or merged, run
`git worktree remove <dir>` (and `git branch -d` if needed) so unused
worktrees do not pile up as orphans.

`<job>` can be the full id or its last 4 characters. Each round has a
timeout (`--timeout` on `start`, default 1200 seconds; `ask` keeps the
job's timeout unless given a new one). Jobs live in
`~/.local/share/xvendor/jobs/<job-id>/` (set `XV_DATA` to an absolute path
of letters, digits, `/`, `.`, `_` and `-` to move them), one
folder per round with `request.md`, `events.jsonl`, `response.md` and
`stderr.log`.

## Safety

Every job is read-only unless you pass `--write DIR`, and this is enforced by
`xv` rather than left to the brief. On Linux both vendors run inside the same
bubblewrap (`bwrap`) layout:

![What the vendor sees inside xv on Linux: the whole filesystem is read-only; sockets under /run, X11 and the default tmux directory, credential files other than the vendor's own login and secret-looking environment variables are hidden; only its own state directory, a per-round TMPDIR and, with --write, one linked worktree are writable; background processes die with the round](docs/assets/xv-safety.svg)

- **Read-only root.** The whole filesystem is mounted read-only. The only
  writable places are the vendor's own state directory, a per-round temp
  directory (deleted afterwards, exported as `TMPDIR`), the private `/tmp`
  described below (nothing in it reaches the host), and, in write mode,
  `DIR` (a linked worktree; `DIR/.git` must not be a symlink and the main
  repository must not sit inside `DIR`). The worktree's whole git directory
  stays read-only, `DIR/.git` included, so the vendor cannot `git add`
  (gitlinks too), commit, switch branches, or change git config files. A program your own
  git config runs from inside the worktree (`textconv`, `filter`, `core.hooksPath`)
  is not covered; see Write mode.
  Threat-model boundary: `xv` blocks what the vendor can do from inside `DIR`. A symlink you
  created outside `DIR` that points back into it, or a vendor state directory and a repo placed
  inside each other, is out of scope.
- **Own pid namespace.** bwrap runs the vendor with `--unshare-pid`: when a round ends, background
  processes the vendor left behind (even ones started with `setsid`) are killed with it, and host
  processes are invisible to the vendor, so `/proc/<pid>/root` of a host process cannot be used.
  Inside a Docker container that masks parts of `/proc`, the kernel refuses the fresh `/proc` this
  needs and `xv start` stops with the bwrap error. Either run the container with
  `--security-opt systempaths=unconfined`, or set `XV_NO_PIDNS=1` to run read-only jobs without a
  pid namespace: leftover background processes then outlive the round, host processes are visible
  under `/proc`, and `--write` is refused. Through `/proc/<pid>/root` of a host process that runs
  as you, the vendor then sees the files that process sees, so everything `xv` hides (credentials,
  `/run`, `/tmp`, the directories you listed yourself) can be read around.
- **`/tmp` is private.** Inside the sandbox `/tmp` is an empty in-memory
  folder, writable, and gone when the round ends. A read-only mount does not
  stop `connect()` to a path-based unix socket, and programs on your machine
  keep listening sockets all over the real `/tmp`: the X11 display, your
  tmux server, a codex app-server (`codex exec --remote unix://` hands it a
  prompt to run outside the sandbox), Claude Code, Chromium's
  `SingletonSocket`. So the vendor sees nothing of the host's `/tmp` except
  what `xv` puts back, each as writable as it was before:
  - the per-round temp directory (writable);
  - the vendor's state directory and, in write mode, `DIR`, when they lie
    under `/tmp` (writable, with the same read-only parts as anywhere else),
    plus the `.git` of `DIR`'s repository (read-only);
  - the job's directory (`--cwd`, by default the current directory),
    read-only, with everything inside it.

  Anything else the vendor should read has to be in the job's directory or
  outside `/tmp`. A file under `/tmp` that the request only names by path,
  such as an evidence folder in a scratch directory, is not there for the
  vendor; `--file` is unaffected, because `xv` reads that file itself.
  `xv start` refuses a job directory that is `/tmp` itself or that holds
  the directory `xv` makes its temp directories in (`$TMPDIR`): putting it
  back would put back everything else in it. It also refuses a job directory
  under `/tmp` that has a unix socket anywhere inside it (`/tmp/.X11-unix`,
  say, or a scratch directory where a test server listens) and names the
  socket; a job directory with a subdirectory `xv` cannot list is refused
  too, because `xv` cannot tell what is in it. In write mode `DIR` and the
  `.git` of its repository get the same checks when they lie under `/tmp`.
  The checks run when the job starts and before each round. They do not
  cover what comes later: a socket that appears in one of these directories
  after the check, or a filesystem mounted on the host after the round has
  started, is within the vendor's reach.
  codex's sandbox creates `/tmp/codex-daemon-<uid>` before every shell
  command, and in the private `/tmp` it can. (While `/tmp` was the host's,
  read-only, every command failed with `error building bubblewrap command:
  Read-only file system (os error 30)` unless that directory already
  existed, and the round still ended as `done`.) One thing stops working
  inside `xv`: an MCP server configured with a `codex-desktop://` URL, which
  connects through a socket in that directory on the host.
- **`/run` and desktop-app sockets hidden.** For the same reason `/run` is
  covered by an empty in-memory folder: it holds `docker.sock` (anyone in
  the `docker` group is effectively root), the system and user D-Bus and
  `systemd --user`. Only `/etc/resolv.conf`'s target is put back when it is
  a symlink into `/run`, so DNS still works. Covered the same way, where
  they exist: the tmux socket directory when `$TMUX_TMPDIR` moves it out of
  `/tmp`, and under your home directory `~/.cache/com.bitwarden.desktop`,
  `~/.config/herdr`, `~/.config/*/NativeMessagingHosts`,
  `~/.var/app/*/config/*/NativeMessagingHosts` and
  `~/.var/app/*/.mozilla/native-messaging-hosts` (the Bitwarden desktop app
  listens in its own folder and in each browser's native-messaging folder;
  the list is `SOCKET_DIRS` in `src/xvendor/isolation.py`). A socket that
  another program keeps elsewhere is not covered unless you list its
  directory yourself, in the file `~/.config/xvendor/hide-dirs`
  (`$XDG_CONFIG_HOME/xvendor/hide-dirs` when that variable is set to an
  absolute path): one absolute path of a directory per line; blank lines
  and lines that start with `#` are skipped. No file means nothing extra is
  hidden. Each listed directory that exists becomes an empty in-memory
  folder inside the sandbox, on top of everything else (also when it lies
  inside the vendor's state directory, or inside the job's directory of a
  read-only job); one that does not exist is skipped. What is hidden is the
  path: a listed directory that is also mounted or bind-mounted somewhere
  else stays visible through that other path.
  `xv` reads the file itself on every `start`,
  `ask` and `doctor` and again when the round begins, so it applies
  whatever environment `xv` is called from. An entry `xv` cannot apply is
  an error, not a skipped line: one that is not an absolute path (`~` is
  not expanded), one that names something that is not a directory (list
  the directory that holds the socket, not the socket), one that would
  hide the job's directory, the `--write` directory, the vendor's state
  directory or the round's temporary directory, or one that lies inside
  the `--write` directory, whether it exists yet or not (what the vendor
  writes there would land in the in-memory folder and be gone when the
  round ends, while the round still ends as `done`).
  The message names the file
  and the line, for example
  `xv: /home/you/.config/xvendor/hide-dirs:3: 'srv/run' is not an absolute path`:
  `xv start` and `xv ask` print it and exit with status 2 before they make
  a job or a round; `xv doctor` prints it on its last line, and as the
  reason on the `FAIL` line of each vendor that got as far as its round;
  a round already started when the file went wrong ends as
  `failed` with the message in `stderr.log` and in `xv wait`. To see what
  the file adds, run `xv doctor`: its last line lists the directories
  hidden because of it and the entries it did not find, or says that the
  file does not exist. Linux only; on macOS the Seatbelt profile already
  denies unix sockets outside the writable directories and the file is not
  read.
  Abstract unix sockets (a name in the network namespace, no file) are not
  covered either: the vendor needs the network, so the sandbox shares the
  host's network namespace, and hiding paths does nothing to them. An X
  server that also listens on the abstract name `@/tmp/.X11-unix/X0` stays
  reachable that way.
- **Credentials blanked out** (directories become empty folders, files become
  empty files) under your home directory: `~/.ssh`, `~/.aws`, `~/.gnupg`,
  `~/.config/gh`, `~/.kube`, `~/.git-credentials`, `~/.npmrc`, `~/.pgpass`,
  `~/.netrc`, `~/.claude/.credentials.json`, `~/.codex/auth.json`,
  `~/.gemini/antigravity-cli/antigravity-oauth-token`,
  `~/.gemini/antigravity-cli/conversations`, `~/.gemini/oauth_creds.json`,
  `~/.gemini/google_accounts.json`, `~/.mozilla`, `~/.config/google-chrome`,
  `~/.config/chromium`, `~/.config/BraveSoftware`, `~/.config/Bitwarden CLI`,
  `~/.config/gcloud`, `~/.docker/config.json`, `~/.password-store`,
  `~/.claude.json`, `~/.claude/projects`, `~/.codex/sessions`,
  `~/.codex/history.jsonl`, `~/.Xauthority` and the file `$XAUTHORITY` names
  when that is set (the X11 cookie, which an X server that checks
  authorization asks a program for before it lets it use your display;
  hiding the file does nothing against a server that does not ask for it:
  an Xwayland started without `-auth` accepts any program that runs as
  you, so what keeps the vendor off it is that its socket is out of reach,
  which holds for a socket file under `/tmp` and not for an abstract
  socket, as described above;
  a file under `/run` or `/tmp` is already gone with those, and is blanked
  out as well when a directory `xv` puts back holds it), on macOS the Chrome, Chromium, Brave, Firefox
  and Bitwarden CLI folders under `~/Library/Application Support` and
  `~/Library/Cookies`, plus per-project `.env` files:
  `~/projects/*/.env`, `~/projects/*/.env.*`, `~/projects/*/*/.env` and
  `~/projects/*/.envrc`. (The source of truth is `SECRET_PATHS` and
  `SECRET_GLOBS` in `src/xvendor/isolation.py`.) Entries inside the vendor's
  own state directory are skipped for that vendor, so it keeps its own login.
- **State directory writable, config locked.** The vendor must be able to
  write its own state, so that directory is writable, but the entries a later
  unsandboxed run would load stay read-only:
  - agy, `~/.gemini/antigravity-cli`: `settings.json`, `builtin`. `bin` is
    covered by a throwaway copy per round instead (agy rewrites
    `bin/agentapi` before every shell command, so the copy lets that write
    succeed; the host file is unchanged and the copy is deleted when the
    round ends).
  - codex, `$CODEX_HOME` (default `~/.codex`): `config.toml`, `AGENTS.md`,
    `hooks`, `rules`, `skills`, `plugins`, `agents`, and every
    `*.config.toml` profile file. `config.toml` and `hooks` must exist,
    otherwise the round is refused rather than run unprotected.
- **Environment scrubbed.** Variables whose name matches `key`, `token`,
  `secret`, `passw`, `cred` or `auth` (case-insensitive) are not passed to the
  vendor, and neither is the `GIT_CONFIG_*` family. These are kept regardless:
  `XV_DATA`, `XV_PANE`, `CODEX_HOME`, `PATH`, `HOME`, `TMPDIR`, `TERM`,
  `LANG`, `TMUX`, `TMUX_PANE` and `LC_*`. Inside bwrap `TMUX` and `TMUX_PANE`
  are unset. Vendors log in through files, not environment variables.
- **codex's own sandbox** (`-s read-only`, or `workspace-write` in write mode)
  stays on as a second layer. Follow-up rounds pass the current mode's
  sandbox again (`read-only` for a read-only job, `workspace-write` for a
  write job) via `-c sandbox_mode=...`, because a resumed codex session does
  not keep the first round's flag. Every `-c` goes before `exec`: a `-c`
  after `exec` or `resume` makes codex drop all top-level `-c`, including a
  wrapper script's `model_provider`.
- **agy's own `--sandbox`** does not stop its file-writing tools, so `xv`
  does not rely on it.
- **Refuse, never degrade.** `xv start agy` refuses when `bwrap` (Linux) or
  `/usr/bin/sandbox-exec` (macOS) is missing, and on any other platform.
  On Linux codex also needs `bwrap`. **On macOS codex runs without `xv`
  isolation**: only codex's own sandbox applies, and `xv` prints a note to
  say so.

### On macOS

agy runs under `sandbox-exec` with a Seatbelt profile that mirrors the
bubblewrap layout. Measured on macOS 26.5 with `tests/mac_smoke.py`.
**The macOS sandbox can be escaped**, see the first bullet; use agy on macOS
only for your own repositories.

- **Escape through `open` and AppleEvents.** No Seatbelt rule stops
  LaunchServices or AppleEvents: denying their services, `appleevent-send`,
  `lsopen`, or every mach lookup left `open` and `osascript` working. A
  vendor that writes `x.command` to its temp directory and runs
  `open x.command` gets it run by Terminal outside the sandbox, with your
  full rights, and what it starts outlives the round. This needs no
  knowledge of the sandbox: `open` is an everyday command, so any prompt
  injection in content the vendor reads (a third-party repository, a web
  page) can lead there. `xv` denies running `open`, `osascript`,
  `osacompile`, `automator`, `shortcuts`, `launchctl`, `screencapture`,
  `pbcopy` and `pbpaste` by path. That is friction against copy-paste
  payloads only: a copied binary or a script calling the same APIs is not
  stopped. codex's own sandbox is built on the same mechanism and likely
  has the same gap (not measured). Revoking your terminal app's rights
  under System Settings > Privacy & Security > Automation closes the
  `osascript` path, not the `open` one. The only robust fix known is
  running agy as a separate macOS user without a GUI login session.
- **Same rules for files, sockets and processes.** Writes are denied
  everywhere except the state directory, the per-round temp directory and,
  in write mode, `DIR`; `settings.json`, `builtin`, `bin` and `DIR/.git` are
  denied again inside them, a symlinked one both as the link and where it
  points. The directories that hold those entries or a hidden file cannot be
  renamed, since Seatbelt matches paths and a renamed directory would carry
  its entries out from under their rules. The credential paths above are denied for
  reading and writing (`Operation not permitted` instead of an empty file).
  Unix sockets are denied except DNS (`mDNSResponder`) and sockets inside
  the writable directories, which covers docker, ssh-agent and tmux. Signals
  are limited to processes in the same sandbox; a rule does the same for
  process info, not measured because `ps` cannot run in the sandbox.
- **A throwaway HOME instead of bind mounts.** agy has no option for its
  state directory and Seatbelt cannot mount, so each round runs agy with
  `HOME` set to a folder in the round's temp directory. Every entry of
  `~/.gemini` and of the state directory there is a symlink back to the real
  path (the profile decides what may be written), except `bin`, which is a
  copy deleted with the round. `Library/Keychains` points at the real one so
  agy still finds its login, which it keeps in the Keychain. Commands agy
  runs see this HOME too, so they do not read your shell or git config
  (unless `XDG_CONFIG_HOME` is set, which `xv` passes through).
- **codex keeps only its own sandbox.** codex's `-s read-only` is itself a
  Seatbelt sandbox and Seatbelt cannot be applied twice
  (`sandbox_apply: Operation not permitted`), so `xv` does not wrap codex on
  macOS. In read mode codex's sandbox denies all writes and network access
  for the commands it runs; in write mode (`workspace-write`) it may write
  in `DIR`, and `DIR/.git` is not protected the way `xv` does on Linux.
  Neither mode hides credential files.
- **Other gaps Linux does not have.** The Keychain is readable, because agy
  needs its own token from it: any item whose access list lets the
  `security` tool read it without asking is exposed. The vendor inherits
  your terminal app's privacy grants: with Full Disk Access it can read
  Mail, Messages and Safari data, with Screen Recording it can take
  screenshots. There is no pid namespace: `xv` kills the round's process
  group when the round ends, which misses a process that left the group with
  `setsid`.

What this does not cover:

- Network access is not blocked. Anything a vendor can read can leave with
  its conversation, so treat every readable file as shared with that vendor.
- Memory poisoning. The vendor's state directory is writable, and that
  includes its memory (agy `brain/`, codex `memories/`). A prompt injected
  through a file or web page can be saved there and steer your next
  interactive, unsandboxed codex or agy session. `xv` does not stop this.
- A tmux server on a custom socket (`tmux -S <path>` outside the default
  directory) is not hidden from the vendor.
- The vendor can read every file that is not on the list above, including
  other jobs in `~/.local/share/xvendor/`. The skill tells Claude to ask each
  vendor not to read that folder, but that is a request, not a wall.
- Write mode trusts the vendor inside `DIR`: review `git diff` before you
  commit, and do not put secrets in `DIR`.

## Adding a vendor

1. Implement the `Vendor` Protocol from `src/xvendor/vendors/base.py`, three
   methods: `build(round, session, prompt, profile, mode, model)` returns the
   command line (`mode` is `"read"` or `"write"`; pick the vendor's sandbox
   flag from it; `model` is `--model` or `None`), `parse(line)` turns one event-stream line into an `Event`
   or `None`, and `result(lines)` returns `(session, response, ok)`.
2. Register it in `vendor_for` in `src/xvendor/cli.py` (and the `choices` of
   `xv start`).
3. Declare its isolation in `src/xvendor/isolation.py`: the state directory
   and which entries inside it stay read-only. Without that, `check()` refuses
   to run the vendor.

## Cost and privacy

- Each round is a normal `codex exec` or `agy -p` run on your own account
  and is billed or counted like any other use. agy used about 2.5 times as
  many tokens as codex for the same review in testing.
- Your brief, and every file the vendor chooses to read, go to that vendor
  (OpenAI for codex, Google for agy).
- `xv` itself sends nothing anywhere and keeps no data except the job
  directories on your disk.

## Uninstall

```bash
claude plugin uninstall xvendor@xvendor
claude plugin marketplace remove xvendor
uv tool uninstall xvendor
rm -rf ~/.local/share/xvendor    # job history, if you no longer want it
```

## History

xvendor replaced [agent-bridge](https://github.com/mangow314/agent-bridge)
in my own setup. agent-bridge typed tasks into interactive codex, Claude and
agy panes and read their screens; xvendor runs the vendors' official headless
CLIs instead, and makes read-only the enforced default of every job (writes
only where `--write` opens them) rather than a request in the brief. If you want Claude workers, or workers that
spawn workers of their own, agent-bridge's README compares the alternatives
(built-in subagents, agent teams, cross-session messaging).

## Feedback

A personal project I use every day. Bug reports, "this confused me", and
ideas are all welcome in
[GitHub Issues](https://github.com/mangow314/xvendor/issues). Most useful:
your OS, the vendor CLI's version, the failing command, and the job's
`stderr.log`.

## Development

```bash
git clone https://github.com/mangow314/xvendor
cd xvendor
uv sync
uv run pytest
```

The tests use fake `codex` and `agy` scripts (`tests/fakes/`) that replay
recorded event streams. Tests that need tmux or bubblewrap are skipped when
those cannot start (for example in a sandbox that blocks unix sockets or new
namespaces). On Linux with `CI` set, a bubblewrap that cannot start fails
those tests instead, so a runner that restricts user namespaces does not pass
by skipping. How the GIF and the diagrams were made: [docs/demo/](docs/demo/).

## License

[MIT](LICENSE)
