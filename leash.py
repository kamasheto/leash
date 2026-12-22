#!/usr/bin/env python3
"""leash - run a coding agent sandboxed with nono, scoped to the current
project, honoring a .gitignore-style .leash file for deny rules.

The only external dependencies are `git` and `nono`.

By default every generated profile also denies the agent `.git/` and the
`git` command outright (see GIT_DENY / GIT_COMMAND_POLICY).
Pass --with git to opt out of that for a session.

Network access is limited by default: only the LLM APIs the agent itself
needs are reachable, so it can't send project files anywhere else.
Pass --with net to lift that for a session.

Toolchains such as bun get the paths and hosts they need with --with <name>
(see TOOLCHAINS); --with takes a comma-separated list, e.g. --with bun,git.

Install: ./cli install
"""

import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Optional

MIN_PYTHON = (3, 9)
if sys.version_info < MIN_PYTHON:
    sys.exit(f"leash: needs Python {'.'.join(map(str, MIN_PYTHON))}+ "
             f"(found {sys.version.split()[0]} at {sys.executable})")

# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

# Days to keep session logs; 0 discards nono's log output.
LOG_RETENTION = 14

# Seconds between progress dots in install/update/uninstall steps.
PROGRESS_DOTS_DELAY = 0.1

# Per-project deny-list (.gitignore syntax) and leash's per-project state dir.
IGNORE_FILE = ".leash"
STATE_DIR = ".leash-agents"

# Directory names never searched for nested .leash / .leash-agents files
# (dependency, build and cache dirs that can be huge). Skipping one only means
# a .leash inside it is ignored: the root .leash still applies there, and
# nested files can only add denials, so this never opens anything up.
NESTED_SKIP_DIRS = {
    "node_modules", ".venv", "venv", "__pycache__", ".tox", ".nox",
    ".mypy_cache", ".pytest_cache", ".ruff_cache", ".gradle", ".next",
    "target",
}

# nono network profile (from nono's built-in network-policy.json) set unless
# --with net is passed. Outbound traffic then goes through nono's filtering
# proxy: `minimal` allows the LLM APIs (api.anthropic.com, api.openai.com, ...)
# so the agent still works, and denies every other host. `network.block`
# would also cut the agent off from its own API.
NET_PROFILE = "minimal"

# Extra hosts each tool needs on top of NET_PROFILE (added as
# network.allow_domain, so --with net makes them moot). codex signed in with a
# ChatGPT account talks to chatgpt.com, not api.openai.com, and refreshes its
# login token at auth.openai.com (without it, an expired token fails with a 401).
NET_ALLOW_DOMAINS = {"codex": ["chatgpt.com", "auth.openai.com"]}

# Toolchains the agent may use, enabled per session with --with <name>
# (comma-separated, e.g. --with bun,git). Each one adds filesystem grants
# (read / allow = read+write / write, like extra.json) and allowed hosts
# (network.allow_domain, moot with --with net). Grants on leash's protected
# paths are dropped as usual. "git" and "net" are reserved: --with git lifts
# the git protections (GIT_DENY / GIT_COMMAND_POLICY), --with net the network
# filter (NET_PROFILE).
TOOLCHAINS = {
    "bun": {
        "read": ["$HOME/.bun/bin"],
        "allow": ["$HOME/.bun/install/cache"],
        "allow_domain": ["registry.npmjs.org"],
    },
}

# Repo-relative paths denied in every generated profile, regardless of .leash
# or .leash-agents/<tool>.extra.json - no absorbed grant can re-open them:
#   .leash / .leash-agents  so the agent can't read or rewrite its own rules
ALWAYS_DENY = (IGNORE_FILE, STATE_DIR)

# Added to ALWAYS_DENY unless --with git is passed:
#   .git  so committed copies of denied files can't be read from the object
#         database, and so the agent can't plant hooks or .git/config
#         (core.fsmonitor, aliases, filter drivers, ...) that later run
#         unsandboxed
GIT_DENY = (".git",)

# nono tool-sandbox policy blocking every `git` invocation made through PATH,
# set unless --with git is passed. Denying .git alone already stops git from
# reading the repo; this makes the failure explicit ("tool-sandbox denied
# git") instead of a confusing permission error. The catch-all deny rule is
# evaluated before any allow rule, so a base profile can't widen it.
GIT_COMMAND_POLICY = {
    "commands": {
        "git": {
            "from": {
                "session": {
                    "sandbox": {},  # required by nono; git never gets this far
                    "invocation_policy": {
                        "default": "deny",
                        "deny": [{
                            "argv": {"prefix": []},
                            "reason": "leash: git is disabled inside the sandbox"
                        }],
                    },
                },
            },
        },
    },
}

quote = shlex.quote  # for dropping a variable into a run_cmd() command string


# ---------------------------------------------------------------------------
# Paths - every filesystem location leash cares about for one (tool, project)
# pair, computed once in main() and threaded through the rest of the module.
# ---------------------------------------------------------------------------

class Paths:
    def __init__(self, tool: str, project_root: Path, with_git: bool, with_net: bool,
                 toolchains: tuple = ()):
        self.tool = tool
        self.project_root = project_root
        self.with_git = with_git
        self.with_net = with_net
        self.toolchains = tuple(sorted(set(toolchains)))
        self.ignore_path = project_root / IGNORE_FILE
        self.profile_path = project_root / STATE_DIR / f"{tool}.profile.json"
        self.hash_path = project_root / STATE_DIR / f"{tool}.ignore.sha256"
        self.extra_path = project_root / STATE_DIR / f"{tool}.extra.json"
        self.schema_path = project_root / STATE_DIR / "nono-profile.schema.json"
        self.logs_dir = Path(__file__).resolve().parent / ".logs"
        now = datetime.now()
        self.log_path = Path(os.devnull) if LOG_RETENTION == 0 else self.logs_dir / (
            f"{now:%Y-%m-%d-%H-%M-%S}-{now.microsecond // 1000:03d}"
            f"-{slugify(project_root.name)}-{tool}.nono.log")
        self.profile_name = f"leash-{tool}-{slugify(project_root.name)}"


def slugify(name: str) -> str:
    return re.sub(r"[^a-zA-Z0-9]+", "-", name).strip("-")


def prune_logs(logs_dir: Path) -> None:
    """Create logs_dir and delete session logs older than LOG_RETENTION days
    (all of them when it's 0)."""
    logs_dir.mkdir(parents=True, exist_ok=True)
    cutoff = time.time() - LOG_RETENTION * 24 * 60 * 60
    for log in logs_dir.glob("*.nono.log"):
        if log.stat().st_mtime < cutoff:
            log.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def die(message: str) -> None:
    print(f"leash: {message}", file=sys.stderr)
    sys.exit(1)


def usage() -> None:
    print("""usage: leash [--with <names>] <tool> [args...]
       leash [--verbose] install|update|uninstall

Runs <tool> (e.g. claude, codex) sandboxed with nono, scoped to this
project. Respects `.leash` (.gitignore syntax) to deny access to
specific files/dirs. Requires a nono profile named <tool> to extend
(see: nono profile list).

options (must come before <tool>):
  --with <names>  comma-separated list of what to allow this session:
                    git  let the agent use git and read .git/
                    net  allow network access beyond the agent's own API
                    {toolchains}  toolchain paths and hosts (see TOOLCHAINS)
  --verbose       install/update/uninstall: show the output of the commands
                  they run (hidden by default unless a command fails)

examples:
  leash claude
  leash --with git claude --resume
  leash --with net claude
  leash --with bun,git claude
  leash codex
  leash install
  leash update
  leash uninstall""".replace("{toolchains}", ", ".join(sorted(TOOLCHAINS)) or "(none defined)"))


def require_cmd(name: str) -> None:
    from shutil import which
    if which(name) is None:
        die(f"'{name}' is required but not found in PATH.")


def run_cmd(cmd: str, **kwargs) -> subprocess.CompletedProcess:
    """Run a normal-looking bash command string, e.g. run_cmd(f"git -C {quote(root)} status").

    Splits it with shlex (so quoted arguments, e.g. from quote(), survive intact)
    and hands the resulting argv straight to subprocess.run - no shell involved.
    """
    return subprocess.run(shlex.split(cmd), **kwargs)


def write_atomic(path: Path, text: str) -> None:
    """Write via a temp file + rename, so a reader never sees a partial file."""
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".leash-tmp-")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(text)
        os.replace(tmp_name, path)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise


def unique_sorted(items: list[str]) -> list[str]:
    return sorted({item for item in items if item})


# ---------------------------------------------------------------------------
# install subcommand
# ---------------------------------------------------------------------------

# Base nono profiles leash knows how to fetch, keyed by the tool they're for
# (the README's install instructions).
NONO_PACKS = {"claude": "nolabs-ai/claude", "codex": "nolabs-ai/codex"}


def base_profile(tool: str) -> str:
    """The nono profile a tool's generated profile extends. nono only finds
    an installed pack by its full <namespace>/<name>; a bare name matches
    built-in and user profiles only."""
    return NONO_PACKS.get(tool, tool)


# Arguments leash puts right after the tool name, before the user's own. nono
# is the sandbox, so codex's own sandbox and daemon are turned off (they can't
# work inside nono anyway); codex still asks before acting when it sees fit.
TOOL_ARGS = {
    "codex": ["--no-daemon", "--sandbox", "danger-full-access", "--ask-for-approval", "on-request"],
}


def step_prompt(question: str) -> str:
    return f"🦮 {question} (Y/n) "


def terminal_rows(text: str) -> int:
    """How many terminal rows `text` wraps onto (emoji outside the BMP, like
    🦮, are two columns wide)."""
    from shutil import get_terminal_size
    width = len(text) + sum(ord(c) > 0xFFFF for c in text)
    return max(1, -(-width // get_terminal_size().columns))


def confirm(question: str) -> bool:
    """Asks a y/n question on a 🦮 line; Enter means yes, and EOF (no
    terminal) means no. The answer is redrawn as Y or n on the question's own
    line; a no ends that line with 🛑, a yes leaves it open for run_step."""
    prompt = step_prompt(question)
    try:
        typed = input(prompt)
        echoed = sys.stdin.isatty()  # the terminal echoed the answer and Enter
    except EOFError:
        typed, echoed = "n", False
    yes = typed.strip().lower() in ("", "y", "yes")
    shown = "Y" if yes else "n"
    if echoed and sys.stdout.isatty():
        # Back up over the echoed answer and Enter to redraw the line.
        sys.stdout.write(f"\033[{terminal_rows(prompt + typed)}A\r\033[J{prompt}{shown}")
    else:
        sys.stdout.write(shown)
    print("" if yes else " 🛑", end="" if yes else "\n", flush=True)
    return yes


class ProgressLine:
    """The 🦮 line of a step whose action is running: it grows a dot every
    half second, and output printed via print_above lands above it, so it
    stays the bottom line of the terminal until end() adds ✅ or ❌. Without
    a terminal it can't be redrawn, so output just follows it."""

    def __init__(self, text: str):
        self.text = text
        self.at_bottom = True  # False once output has followed it (no terminal)
        self.tty = sys.stdout.isatty()
        self.lock = threading.Lock()

    def add(self, s: str) -> None:
        with self.lock:
            self.text += s
            if self.at_bottom:
                sys.stdout.write(s)
                sys.stdout.flush()

    def print_above(self, output: str) -> None:
        output = output if output.endswith("\n") else output + "\n"
        with self.lock:
            if self.tty:
                up = terminal_rows(self.text) - 1
                cursor_up = f"\033[{up}A" if up else ""
                sys.stdout.write(f"{cursor_up}\r\033[J{output}{self.text}")
            elif self.at_bottom:
                sys.stdout.write(f"\n{output}")
                self.at_bottom = False
            else:
                sys.stdout.write(output)
            sys.stdout.flush()

    def end(self, mark: str) -> None:
        with self.lock:
            if not self.at_bottom:
                sys.stdout.write(self.text)
            print(("" if self.text.endswith(" ") else " ") + mark, flush=True)


def run_command(cmd: str, emit) -> bool:
    """Runs `cmd` with stdout and stderr passed line by line to `emit`."""
    read_fd, write_fd = os.pipe()

    def pump() -> None:
        with os.fdopen(read_fd, errors="replace") as out:
            for output_line in out:
                emit(output_line)
    reader = threading.Thread(target=pump, daemon=True)
    reader.start()
    try:
        # No stdin: a command waiting on a prompt nobody can see under the
        # progress line fails instead of hanging.
        return run_cmd(cmd, stdin=subprocess.DEVNULL,
                       stdout=write_fd, stderr=write_fd).returncode == 0
    except FileNotFoundError:
        emit(f"leash: '{shlex.split(cmd)[0]}' is not installed or not in PATH\n")
        return False
    finally:
        os.close(write_fd)
        # Bounded: a background process the command left behind can hold the
        # pipe open.
        reader.join(timeout=2)


def run_step(text: str, action, verbose: bool) -> bool:
    """Runs a step's action on its progress line `text` (see ProgressLine),
    ticking dots until it ends in ✅ or ❌. `action` is a run_cmd command
    string, or a callable that raises OSError on failure. Its output is
    hidden (and shown only if it fails) unless verbose, where it streams
    above the progress line."""
    line = ProgressLine(text)
    line.add(" ")
    output: list[str] = []
    emit = line.print_above if verbose else output.append
    done = threading.Event()

    def tick() -> None:
        while not done.wait(PROGRESS_DOTS_DELAY):
            line.add(".")
    ticker = threading.Thread(target=tick, daemon=True)
    ticker.start()
    try:
        if callable(action):
            try:
                action()
                ok = True
            except OSError as e:
                emit(f"leash: {e}\n")
                ok = False
        else:
            ok = run_command(action, emit)
    finally:
        done.set()
        ticker.join()
    line.end("✅" if ok else "❌")
    if not ok:
        sys.stderr.write("".join(output))
    return ok


def step(question: str, action, verbose: bool = False) -> bool:
    """One install/update/uninstall step on a single line:
        🦮 <question> (Y/n) Y ........ ✅
        🦮 <question> (Y/n) n 🛑
    Returns True only if the step was confirmed and its action succeeded."""
    if not confirm(question):
        return False
    return run_step(step_prompt(question) + "Y", action, verbose)


def has_nono_profile(name: str) -> bool:
    return run_cmd(f"nono profile show {quote(name)}", capture_output=True).returncode == 0


def ensure_nono(verbose: bool = False) -> None:
    """Offers to install nono and the claude/codex base profiles, dying if
    nono is declined or neither profile ends up installed."""
    from shutil import which
    if which("nono") is None:
        if not step("nono is not installed. Install it with `brew install nono`?",
                    "brew install nono", verbose):
            die("nono is required; installation stopped.")

    installed = []
    for tool, pack in NONO_PACKS.items():
        if has_nono_profile(pack) or step(
                f"Install the nono {tool} profile with `nono pull {pack}`?",
                f"nono pull {quote(pack)}", verbose):
            installed.append(tool)
    if not installed:
        die(f"no nono profile for {' or '.join(NONO_PACKS)} is installed; installation stopped.")


def run_install(verbose: bool = False) -> None:
    ensure_nono(verbose)

    # Link to the `cli` symlink next to leash.py rather than leash.py itself.
    self_path = Path(__file__).resolve().parent / "cli"
    bin_dir = Path.home() / ".local" / "bin"
    target = bin_dir / "leash"

    if target.is_symlink() and target.readlink() == self_path:
        print(f"leash: {target} already points at {self_path}")
    else:
        def link() -> None:
            bin_dir.mkdir(parents=True, exist_ok=True)
            target.unlink(missing_ok=True)
            target.symlink_to(self_path)
        action = "Replace" if target.exists() or target.is_symlink() else "Create"
        if not step(f"{action} {target} as a symlink to {self_path}?", link, verbose):
            print(f"leash: no symlink; run {self_path} directly instead.")
            return

    path_env = f":{os.environ.get('PATH', '')}:"
    if f":{bin_dir}:" not in path_env:
        add_bin_dir_to_path()


PATH_MARKER = "# Added by leash: put ~/.local/bin on PATH"
POSIX_PATH_LINE = 'case ":$PATH:" in *":$HOME/.local/bin:"*) ;; *) export PATH="$HOME/.local/bin:$PATH" ;; esac'
FISH_PATH_LINE = "fish_add_path -g $HOME/.local/bin"


def shell_rc_files() -> list[tuple[Path, str]]:
    """The startup files to put ~/.local/bin on PATH in, each with the line to
    add: those of the login shell ($SHELL), created if missing, plus those of
    any other shell (zsh, bash, fish) that's already set up."""
    home = Path.home()
    login_shell = Path(os.environ.get("SHELL", "")).name
    zdotdir = Path(os.environ.get("ZDOTDIR", home))
    # Terminal windows on macOS start bash as a login shell, which reads
    # .bash_profile but not .bashrc.
    bash_rc = home / (".bash_profile" if sys.platform == "darwin" else ".bashrc")
    fish_dir = home / ".config" / "fish"
    candidates = {
        "zsh": (zdotdir / ".zshrc", POSIX_PATH_LINE, (zdotdir / ".zshrc").exists()),
        "bash": (bash_rc, POSIX_PATH_LINE, bash_rc.exists()),
        "fish": (fish_dir / "conf.d" / "leash.fish", FISH_PATH_LINE, fish_dir.exists()),
    }
    return [(rc, line) for shell, (rc, line, set_up) in candidates.items()
            if set_up or shell == login_shell]


def add_bin_dir_to_path() -> None:
    """Offers to append a line putting ~/.local/bin on PATH to each shell
    startup file (see shell_rc_files) that doesn't mention ~/.local/bin yet."""
    manual_hint = 'Add it yourself, e.g.: export PATH="$HOME/.local/bin:$PATH"'
    rc_files = shell_rc_files()
    if not rc_files:
        print(f"leash: warning: ~/.local/bin is not on your PATH and leash doesn't "
              f"know your shell. {manual_hint}")
        return
    pending = [(rc, line) for rc, line in rc_files
               if not rc.exists() or ".local/bin" not in rc.read_text()]
    if not pending:
        print("leash: ~/.local/bin is already in your shell's startup files; "
              "open a new terminal to use 'leash'.")
        return
    def append_path_lines() -> None:
        for rc, line in pending:
            text = rc.read_text() if rc.exists() else ""
            rc.parent.mkdir(parents=True, exist_ok=True)
            separator = "\n" if text and not text.endswith("\n") else ""
            with rc.open("a") as f:
                f.write(f"{separator}\n{PATH_MARKER}\n{line}\n")
    names = ", ".join(str(rc) for rc, _ in pending)
    if not step(f"~/.local/bin is not on your PATH. Add it in {names}?", append_path_lines):
        print(f"leash: left your PATH alone. {manual_hint}")
        return
    print("leash: open a new terminal to use 'leash'.")


# ---------------------------------------------------------------------------
# update subcommand
# ---------------------------------------------------------------------------

def run_update(verbose: bool = False) -> None:
    """Offers, one y/n at a time, to pull leash's own checkout, upgrade nono
    with brew, and update the installed nono packs. A declined or failed step
    doesn't stop the ones after it."""
    leash_root = Path(__file__).resolve().parent
    step(f"Update leash in {leash_root} with `git pull --ff-only`?",
         f"git -C {quote(str(leash_root))} pull --ff-only", verbose)
    step("Upgrade nono with `brew upgrade nono`?", "brew upgrade nono", verbose)
    step("Update the installed nono packs with `nono update`?", "nono update", verbose)


# ---------------------------------------------------------------------------
# uninstall subcommand
# ---------------------------------------------------------------------------

def run_uninstall(verbose: bool = False) -> None:
    """Offers, one y/n at a time, to `brew uninstall nono` and to delete
    leash's own checkout along with the ~/.local/bin/leash symlink pointing
    into it. The PATH line added by install is left alone."""
    from shutil import rmtree
    step("Uninstall nono with `brew uninstall nono`?", "brew uninstall nono", verbose)

    leash_root = Path(__file__).resolve().parent
    link = Path.home() / ".local" / "bin" / "leash"
    owns_link = link.is_symlink() and link.readlink() == leash_root / "cli"
    targets = f"{leash_root}" + (f" and the {link} symlink" if owns_link else "")

    def remove() -> None:
        if owns_link:
            link.unlink()
        rmtree(leash_root)
    step(f"Delete {targets}?", remove, verbose)


# ---------------------------------------------------------------------------
# git-backed .leash resolution
# ---------------------------------------------------------------------------

def leash_git_dir() -> str:
    """The git dir of leash's own checkout (where `leash.py` really lives, past
    the install symlink). It's borrowed as a pattern-matching engine so the
    project being sandboxed doesn't have to be a git repository."""
    leash_root = Path(__file__).resolve().parent
    result = run_cmd(
        f"git -C {quote(str(leash_root))} rev-parse --absolute-git-dir",
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        die(f"{leash_root} is not a git checkout. leash borrows its own repository "
            "to resolve .leash patterns, so install it with 'git clone'.")
    return result.stdout.strip()


def find_nested_dirs(project_root: Path) -> list[str]:
    """Project-relative subdirectories (sorted, never the root itself) that
    hold their own .leash file or .leash-agents/ dir. Their rules are layered
    on top of the root's, but only ever add denials (see build_profile).
    Doesn't descend into .git, .leash-agents or NESTED_SKIP_DIRS, or follow
    symlinks."""
    found = []
    for dirpath, dirnames, filenames in os.walk(project_root):
        has_state_dir = STATE_DIR in dirnames
        dirnames[:] = sorted(
            d for d in dirnames if d not in (".git", STATE_DIR) and d not in NESTED_SKIP_DIRS
        )
        rel = Path(dirpath).relative_to(project_root).as_posix()
        if rel != "." and (IGNORE_FILE in filenames or has_state_dir):
            found.append(rel)
    return sorted(found)


def compute_deny_paths(p: Paths, nested: Optional[list[str]] = None) -> list[str]:
    """Resolve the root .leash, plus every nested one (`nested`, from
    find_nested_dirs, computed if not given), into concrete project-relative
    paths to deny. Each nested .leash is matched on its own, relative to its
    own directory, and its results are added to the root's: unlike nested
    .gitignore files, a nested .leash can't re-include (`!pattern`) what
    another .leash denies, so an agent that plants one can't widen access."""
    if nested is None:
        nested = find_nested_dirs(p.project_root)
    deny = list(ignored_paths(p.project_root, p.ignore_path))
    for rel in nested:
        ignore_path = p.project_root / rel / IGNORE_FILE
        deny.extend(f"{rel}/{path}" for path in ignored_paths(p.project_root / rel, ignore_path))
    return unique_sorted(deny)


def ignored_paths(work_tree: Path, ignore_path: Path) -> list[str]:
    """Paths under `work_tree` (relative to it) matched by `ignore_path`.

    Resolved with git's own gitignore-pattern matcher
    (negation, **, anchoring) instead of reimplementing it. --directory
    collapses whole ignored directories into a single entry.

    git runs against leash's own git dir with the project as its work tree,
    so the project needn't be a git repo. GIT_INDEX_FILE points at a file
    that doesn't exist, giving git an empty index: leash's tracked files
    don't leak into the listing, and every project file counts as
    untracked, so --others covers all of them. ls-files only reads, so
    leash's checkout is never touched.

    No --no-empty-directory: combined with --directory it makes git drop
    ignored files whose parent dir isn't itself ignored (`*.env` would miss
    src/x.env). Without it, though, git also lists a directory whose
    contents are all ignored (`src/` next to `src/x.env`) even though the
    directory itself doesn't match. A directory that really matches is listed
    alone, so any directory entry with entries under it is dropped."""
    if not ignore_path.is_file():
        return []
    with tempfile.TemporaryDirectory(prefix="leash-index-") as tmp:
        out = run_cmd(
            f"git -C {quote(str(work_tree))} --git-dir={quote(leash_git_dir())} "
            f"--work-tree={quote(str(work_tree))} ls-files -z --others "
            f"--directory --ignored --exclude-from={quote(str(ignore_path))}",
            check=True, capture_output=True, text=True,
            env={**os.environ, "GIT_INDEX_FILE": str(Path(tmp) / "index")},
        ).stdout
    entries = [entry for entry in out.split("\0") if entry]
    return [
        entry.rstrip("/") for entry in entries
        if not (entry.endswith("/") and any(e != entry and e.startswith(entry) for e in entries))
    ]


# ---------------------------------------------------------------------------
# .leash-agents/<tool>.extra.json - grants that .leash can't express
# ---------------------------------------------------------------------------

def load_extra(path: Path) -> dict[str, list[str]]:
    empty = {"deny": [], "allow": [], "read": [], "write": []}
    if not path.exists():
        return empty
    try:
        data = json.loads(path.read_text())
    except (json.JSONDecodeError, OSError):
        return empty  # malformed extra file: ignore, same as bash's jq guard
    return {key: list(data.get(key) or []) for key in empty}


def save_extra(path: Path, extra: dict[str, list[str]]) -> None:
    normalized = {key: unique_sorted(values) for key, values in extra.items()}
    write_atomic(path, json.dumps(normalized, indent=2) + "\n")


def append_extra(extra_path: Path, key: str, value: str) -> None:
    extra = load_extra(extra_path)
    extra[key].append(value)
    save_extra(extra_path, extra)


# ---------------------------------------------------------------------------
# Change detection: skip rebuilding the profile when nothing that feeds it
# has changed.
# ---------------------------------------------------------------------------

def hash_or_sentinel(path: Path, sentinel: str) -> str:
    if not path.exists():
        return sentinel
    return hashlib.sha256(path.read_bytes()).hexdigest()


def hash_state(p: Paths, nested: Optional[list[str]] = None) -> str:
    # This script's hash is included so profiles generated by an older leash
    # (e.g. before ALWAYS_DENY / GIT_COMMAND_POLICY changed) get rebuilt. The git and net modes
    # and toolchains are included so changing --with rebuilds the profile.
    # Nested .leash / extra.json files count too, and so does which
    # subdirectories have them (their .leash and .leash-agents get denied).
    if nested is None:
        nested = find_nested_dirs(p.project_root)
    lines = [
        hash_or_sentinel(p.ignore_path, "no-ignore-file"),
        hash_or_sentinel(Path(__file__).resolve(), "no-script"),
        hash_or_sentinel(p.extra_path, "no-extra-file"),
        "with-git" if p.with_git else "no-git",
        "with-net" if p.with_net else "no-net",
        "toolchains: " + ",".join(p.toolchains),
    ]
    for rel in nested:
        lines.append(" ".join((
            rel,
            hash_or_sentinel(p.project_root / rel / IGNORE_FILE, "no-ignore-file"),
            hash_or_sentinel(p.project_root / rel / STATE_DIR / f"{p.tool}.extra.json", "no-extra-file"),
        )))
    return "\n".join(lines)


def needs_rebuild(p: Paths) -> bool:
    if not p.profile_path.exists() or not p.hash_path.exists():
        return True
    return p.hash_path.read_text() != hash_state(p)


# ---------------------------------------------------------------------------
# .gitignore upkeep
# ---------------------------------------------------------------------------

def ensure_gitignore_has_state_dir(project_root: Path) -> None:
    if not (project_root / ".git").exists():
        return  # not a git repo: no .gitignore to keep up
    path = project_root / ".gitignore"
    lines = path.read_text().splitlines() if path.exists() else []
    if f"{STATE_DIR}/" in lines:
        return
    with path.open("a") as f:
        f.write(f"{STATE_DIR}/\n")


# ---------------------------------------------------------------------------
# Profile generation
# ---------------------------------------------------------------------------

def build_profile(p: Paths) -> None:
    if not p.ignore_path.exists():
        p.ignore_path.write_text("""# `.gitignore` syntax deny-list
# list of files to explicitly restrict access to your agent
# only relevant if running your agent behind `leash`
# read more: https://github.com/kamasheto/leash

""")
    (p.project_root / STATE_DIR).mkdir(parents=True, exist_ok=True)
    ensure_gitignore_has_state_dir(p.project_root)

    if not p.schema_path.exists():
        run_cmd(f"nono profile schema -o {quote(str(p.schema_path))}", check=True)

    extra = load_extra(p.extra_path)
    # --with toolchains add their grants alongside extra.json's (same
    # protected-path filtering below).
    for name in p.toolchains:
        for kind in ("read", "allow", "write"):
            extra[kind] = extra[kind] + TOOLCHAINS[name].get(kind, [])
    nested = find_nested_dirs(p.project_root)

    # Nested .leash files and .leash-agents dirs are protected like the
    # root's, so the agent can't read or rewrite a subdirectory's rules.
    protected = list(ALWAYS_DENY if p.with_git else ALWAYS_DENY + GIT_DENY)
    protected.extend(
        f"{rel}/{name}" for rel in nested for name in ALWAYS_DENY
        if (p.project_root / rel / name).exists()
    )
    always_deny = [f"$WORKDIR/{path}" for path in protected]
    deny_raw = [f"$WORKDIR/{path}" for path in compute_deny_paths(p, nested)]
    deny_raw.extend(extra["deny"])
    # From a nested .leash-agents/<tool>.extra.json only denies are taken
    # ($WORKDIR re-anchored at that subdirectory). Its allow/read/write grants
    # are ignored: the agent can create such a file in any subdirectory it can
    # write to, so honoring them would let it grant itself access.
    for rel in nested:
        for path in load_extra(p.project_root / rel / STATE_DIR / f"{p.tool}.extra.json")["deny"]:
            deny_raw.append(f"$WORKDIR/{rel}/" + path.removeprefix("$WORKDIR/")
                            if path.startswith("$WORKDIR/") else path)

    # Grants on (or under) an ALWAYS_DENY path are dropped, so nothing in
    # extra.json - hand-edited or absorbed from a save-profile prompt - can
    # re-open them.
    def is_protected(path: str) -> bool:
        return any(path == d or path.startswith(d + "/") for d in always_deny)

    # Extra allow/read/write grants win over .leash-derived denies for
    # the same path, so paths explicitly allowed at a save-profile prompt
    # don't stay silently denied after being absorbed.
    allow = [path for path in unique_sorted(extra["allow"]) if not is_protected(path)]
    read = [path for path in unique_sorted(extra["read"]) if not is_protected(path)]
    write = [path for path in unique_sorted(extra["write"]) if not is_protected(path)]
    granted = set(allow) | set(read) | set(write)
    deny = unique_sorted([path for path in deny_raw if path not in granted] + always_deny)

    profile = {
        "$schema": "./nono-profile.schema.json",
        "extends": base_profile(p.tool),
        "meta": {
            "name": p.profile_name,
            "description": "Generated by leash. Do not edit by hand; edit .leash instead.",
        },
        "security": {"capability_elevation": True},
    }
    if not p.with_git:
        profile["command_policies"] = GIT_COMMAND_POLICY
    if not p.with_net:
        profile["network"] = {"network_profile": NET_PROFILE}
        domains = list(NET_ALLOW_DOMAINS.get(p.tool, []))
        for name in p.toolchains:
            domains.extend(TOOLCHAINS[name].get("allow_domain", []))
        if domains:
            profile["network"]["allow_domain"] = list(dict.fromkeys(domains))
    filesystem = {"deny": deny}
    if allow:
        filesystem["allow"] = allow
    if read:
        filesystem["read"] = read
    if write:
        filesystem["write"] = write
    profile["filesystem"] = filesystem

    write_atomic(p.profile_path, json.dumps(profile, indent=2) + "\n")
    p.hash_path.write_text(hash_state(p, nested))

    result = run_cmd(f"nono profile validate {quote(str(p.profile_path))}")
    if result.returncode != 0:
        base = base_profile(p.tool)
        if not has_nono_profile(base):
            hint = f"Install it with `nono pull {base}`." if p.tool in NONO_PACKS else "Create it first."
            die(f"nono has no '{base}' profile for {p.tool}. {hint}")
        die("generated profile failed validation (see above). This is a leash bug - please report it.")


# ---------------------------------------------------------------------------
# Absorbing nono's post-session save-profile prompt
#
# nono's own save-profile prompt (shown after a session, for paths the agent
# tried to access) writes its answers to nono's global config, keyed by a
# profile name - either a not-yet-applied draft
# ($cfg_dir/profile-drafts/<name>.json) or, once confirmed, directly into a
# user-level profile ($cfg_dir/profiles/<name>.json). <name> is NOT reliably
# our generated profile's meta.name (p.profile_name): nono attributes a
# given deny rule's save-prompt to whichever profile in the extends chain
# actually owns that rule, so a denial coming from <tool>'s own base/pack
# profile (its default deny groups, e.g. credentials) gets saved under plain
# <tool>, not under our leash-generated name. We check both.
#
# Neither location is ever read by a subsequent `leash` run on its own, so
# left alone those choices are silently discarded every time. We pull them
# back into the project: deny paths under $WORKDIR become .leash
# lines (the preferred, human-readable source of truth); anything that can't
# be expressed there (allow/read/write grants, or paths outside the project)
# falls back to .leash-agents/<tool>.extra.json. Once a draft or promoted file's
# grants are folded in, it's deleted - its content now lives in the project,
# so leaving the global copy around would just get it silently re-absorbed
# on every subsequent run.
# ---------------------------------------------------------------------------

def nono_config_dir() -> Path:
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg) if xdg else Path.home() / ".config"
    return base / "nono"


def append_ignore_line(ignore_path: Path, rel: str) -> None:
    lines = ignore_path.read_text().splitlines() if ignore_path.exists() else []
    if rel in lines:
        return
    with ignore_path.open("a") as f:
        f.write(rel + "\n")


def absorb_from(p: Paths, src: Path, is_draft: bool) -> bool:
    if not src.exists():
        return False
    try:
        data = json.loads(src.read_text())
    except (json.JSONDecodeError, OSError):
        return False  # malformed: ignore, same as bash's `jq empty` guard

    fs = data.get("filesystem") or {}
    deny = fs.get("deny") or []
    allow = fs.get("allow") or []
    read = fs.get("read") or []
    write = fs.get("write") or []
    if not (deny or allow or read or write):
        return False

    for path in deny:
        if path.startswith("$WORKDIR/"):
            append_ignore_line(p.ignore_path, path.removeprefix("$WORKDIR/"))
        else:
            append_extra(p.extra_path, "deny", path)
    for path in allow:
        append_extra(p.extra_path, "allow", path)
    for path in read:
        append_extra(p.extra_path, "read", path)
    for path in write:
        append_extra(p.extra_path, "write", path)

    src.unlink(missing_ok=True)
    if is_draft:
        src.with_suffix(".base").unlink(missing_ok=True)
    return True


def absorb_session_grants(p: Paths) -> None:
    cfg_dir = nono_config_dir()
    absorbed = False

    for name in (p.profile_name, p.tool):
        draft = cfg_dir / "profile-drafts" / f"{name}.json"
        promoted = cfg_dir / "profiles" / f"{name}.json"
        absorbed = absorb_from(p, draft, is_draft=True) or absorbed
        absorbed = absorb_from(p, promoted, is_draft=False) or absorbed

    if not absorbed:
        return
    strip_ignore_lines_covered_by_extra(p)
    print(f"leash: absorbed nono's save-profile choices into {IGNORE_FILE} / {p.extra_path}", file=sys.stderr)
    build_profile(p)


def strip_ignore_lines_covered_by_extra(p: Paths) -> None:
    """If a path was granted via allow/read/write, drop any matching literal
    .leash line so it isn't re-denied on the next rebuild."""
    if not p.ignore_path.exists():
        return
    extra = load_extra(p.extra_path)
    granted = {
        path.removeprefix("$WORKDIR/")
        for path in extra["allow"] + extra["read"] + extra["write"]
        if path.startswith("$WORKDIR/")
    }
    if not granted:
        return
    lines = p.ignore_path.read_text().splitlines()
    kept = [line for line in lines if line not in granted]
    write_atomic(p.ignore_path, "\n".join(kept) + ("\n" if kept else ""))


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------

def main() -> None:
    args = sys.argv[1:]
    if not args:
        usage()
        return

    # leash's own flags come before the tool name; everything after it is
    # passed through to the tool untouched.
    with_git = with_net = verbose = False
    toolchains: list[str] = []
    while args and args[0].startswith("-"):
        flag = args.pop(0)
        if flag == "--with" or flag.startswith("--with="):
            if flag == "--with":
                if not args:
                    die("--with needs a comma-separated list of names (e.g. --with bun,git)")
                value = args.pop(0)
            else:
                value = flag[len("--with="):]
            for name in value.split(","):
                name = name.strip()
                if name == "git":
                    with_git = True
                elif name == "net":
                    with_net = True
                elif name in TOOLCHAINS:
                    toolchains.append(name)
                else:
                    known = ", ".join(["git", "net", *sorted(TOOLCHAINS)])
                    die(f"unknown --with name '{name}' (known: {known})")
        elif flag in ("--with-git", "--with-net"):
            die(f"{flag} is gone: use --with {flag[len('--with-'):]} instead")
        elif flag == "--verbose":
            verbose = True
        elif flag in ("-h", "--help"):
            usage()
            return
        else:
            die(f"unknown option '{flag}' (leash options go before <tool>; see 'leash --help')")
    if not args:
        usage()
        return

    tool, tool_args = args[0], args[1:]

    subcommands = {"install": run_install, "update": run_update, "uninstall": run_uninstall}
    if tool in subcommands:
        if with_git or with_net or toolchains:
            die(f"--with doesn't apply to '{tool}'")
        if tool_args:
            die(f"'{tool}' takes no arguments (leash options go before it; see 'leash --help')")
        # install.sh shows its own copy (with its own re-run command) first.
        if not verbose and not os.environ.get("LEASH_NOTICE_SHOWN"):
            print(f"⚠️  Running in silent mode. To see progress details, re-run this "
                  f"command in verbose mode: `leash --verbose {tool}`\n")
        subcommands[tool](verbose)
        return
    if verbose:
        die("--verbose only applies to install, update and uninstall")

    require_cmd("nono")
    require_cmd("git")
    require_cmd(tool)

    project_root = Path.cwd()
    p = Paths(tool=tool, project_root=project_root, with_git=with_git, with_net=with_net,
              toolchains=tuple(toolchains))

    if with_git:
        print("leash: --with git: the agent can use git and read .git/, including "
              "committed copies of files denied by .leash", file=sys.stderr)
    if with_net:
        print("leash: --with net: the agent can reach any host, so it can send "
              "anything it can read anywhere", file=sys.stderr)

    if p.toolchains:
        print(f"leash: --with {','.join(p.toolchains)}: the agent can use these toolchains' "
              "paths and hosts (see TOOLCHAINS)", file=sys.stderr)

    if needs_rebuild(p):
        build_profile(p)

    tool_cmd = " ".join(quote(arg) for arg in (tool, *TOOL_ARGS.get(tool, []), *tool_args))
    prune_logs(p.logs_dir)
    # -v prints the capability list up front; --log-file keeps its log lines
    # (proxy chatter, mostly) out of the agent's terminal.
    result = run_cmd(
        f"nono run -v --log-file {quote(str(p.log_path))} --allow-cwd "
        f"--profile {quote(str(p.profile_path))} "
        f"--workdir {quote(str(project_root))} -- {tool_cmd}"
    )

    absorb_session_grants(p)

    sys.exit(result.returncode)


if __name__ == "__main__":
    main()
