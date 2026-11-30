#!/usr/bin/env python3
"""brain-setup — cross-platform installer for the Ai-Brain wiring.

The one installer on every platform (ROADMAP 3G retired the shell and
PowerShell scripts on 2026-08-25). Interactive by default; scripted with flags.

Usage:
    python brain-setup.py                  # interactive — prompts for everything
    python brain-setup.py --non-interactive --vault PATH --claude-dir DIR [DIR ...]
    python brain-setup.py --non-interactive --vault PATH --with-antigravity   # agy plugin only

Stdlib only — no dependencies on PyPI packages. Works on macOS, Windows, Linux.
"""

from __future__ import annotations

import argparse
import codecs
import json
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path

REPO_DIR = Path(__file__).resolve().parent
HOOKS_DIR = REPO_DIR / "hooks"
# The Antigravity CLI's hook scripts; its plugin's hooks.json runs them by absolute path.
AGY_HOOKS_DIR = REPO_DIR / "antigravity" / "hooks"
MCP_SERVER_DIR = REPO_DIR / "mcp-server"
TEMPLATES_DIR = REPO_DIR / "templates"
VENV_DIR = MCP_SERVER_DIR / ".venv"

# The settings.json merge is shared with brain-uninstall.py, which must apply the
# same ownership predicate, so the algorithm cannot fork again — see
# brain_settings_merge.py's docstring. sys.path[0] is already REPO_DIR when
# this file is run as a script; the insert covers every other invocation shape.
sys.path.insert(0, str(REPO_DIR))
import brain_settings_merge  # noqa: E402  (must follow the REPO_DIR sys.path setup)

IS_WINDOWS = platform.system() == "Windows"
VENV_PY = VENV_DIR / ("Scripts/python.exe" if IS_WINDOWS else "bin/python")
VENV_PIP = VENV_DIR / ("Scripts/pip.exe" if IS_WINDOWS else "bin/pip")

# Per-config-dir files this installer generates. The launcher is the model-facing
# one (every platform); the batch file is hook-facing (Windows only); brain.cmd is
# the retired model-facing wrapper, named so the upgrade path can remove it.
AGENT_LAUNCHER_NAME = "brain-agent.py"
LAUNCH_CMD_NAME = "brain-launch.cmd"
LEGACY_BRAIN_CMD_NAME = "brain.cmd"

MANAGED_MARKER = brain_settings_merge.MANAGED_MARKER

# Mirror mcp-server/pyproject.toml `requires-python`. Bump both together.
MIN_PY = (3, 11)
_VERSION_GATE = f"import sys; sys.exit(0 if sys.version_info >= {MIN_PY} else 1)"

# Newest minor the dependency tree has wheels for. fastembed needs onnxruntime,
# which ships per-minor wheels months after a CPython release: on 2026-10-10 a
# python.org 3.15 install took over python3, find_python3() picked it, and pip
# died with ResolutionImpossible. Interpreters above this are a last resort, and
# a venv built on one is rebuilt once a supported one appears. Bump this when
# onnxruntime publishes wheels for the next minor.
MAX_PY = (3, 14)
_CEILING_GATE = f"import sys; sys.exit(0 if sys.version_info[:2] <= {MAX_PY} else 1)"


# ---------- output helpers ----------

# Windows consoles and pipes still default to cp1252, and this script prints
# box-drawing rules, arrows and a check mark. On 2026-08-18 (Windows 11,
# Python 3.14) a bare print() of the "installing into ..." rule died with
# UnicodeEncodeError *after* the venv install succeeded but *before* any config
# dir was written -- a half-done install that reported a traceback instead of a
# reason. Force UTF-8 where the stream allows it and degrade to replacement
# characters otherwise; an installer must never abort over a glyph.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, OSError, ValueError):
        pass


def info(msg: str) -> None:
    print(msg)

def step(n: int, total: int, msg: str) -> None:
    print(f"[{n}/{total}] {msg}")

def warn(msg: str) -> None:
    print(f"WARNING: {msg}", file=sys.stderr)

def die(msg: str, code: int = 1) -> None:
    print(f"ERROR: {msg}", file=sys.stderr)
    sys.exit(code)


# ---------- discovery ----------

def default_vault() -> Path:
    # Prefer a path outside macOS TCC-protected folders (~/Documents, ~/Desktop,
    # ~/Downloads, iCloud Drive): per-host-app permission denials there surface as
    # confusing selective PermissionErrors and phantom index corruption. Fall back
    # to the legacy Documents location only when a vault already lives there.
    preferred = Path.home() / "Vaults" / "Ai-Brain"
    legacy = Path.home() / "Documents" / "Vaults" / "Ai-Brain"
    if not preferred.exists() and legacy.exists():
        return legacy
    return preferred


def discover_claude_dirs() -> list[Path]:
    """Return existing ~/.claude* directories, sorted."""
    home = Path.home()
    found = sorted(p for p in home.glob(".claude*") if p.is_dir())
    return found


def _python_candidates() -> tuple[list[str], list[str]]:
    """Return (newest Python in MIN_PY..MAX_PY, newest Python above MAX_PY).

    Prefers version-suffixed binaries (python3.14, py -3.14, ...) over generic
    `python3` because system pythons on some platforms are pinned to old releases
    that fail the brain-mcp install — most notably macOS /usr/bin/python3, which
    is still 3.9 and would shadow a perfectly good Homebrew 3.14 on PATH.
    Either element is [] when nothing qualifies.
    """
    minors = range(20, MIN_PY[1] - 1, -1)
    candidates: list[list[str]] = []
    if IS_WINDOWS:
        candidates += [["py", f"-3.{m}"] for m in minors]
        candidates += [["py", "-3"], ["python3"], ["python"]]
    else:
        candidates += [[f"python3.{m}"] for m in minors]
        candidates += [["python3"], ["python"]]
    too_new: list[str] = []
    for cmd in candidates:
        if not shutil.which(cmd[0]):
            continue
        try:
            res = subprocess.run(
                cmd + ["-c", _VERSION_GATE],
                capture_output=True, check=False, timeout=10,
            )
            if res.returncode != 0:
                continue
            res = subprocess.run(
                cmd + ["-c", _CEILING_GATE],
                capture_output=True, check=False, timeout=10,
            )
            if res.returncode == 0:
                return cmd, too_new
            too_new = too_new or cmd
        except (OSError, subprocess.TimeoutExpired):
            continue
    return [], too_new


def find_python3() -> list[str]:
    """Return a command-prefix that runs Python >= MIN_PY, preferring <= MAX_PY."""
    supported, too_new = _python_candidates()
    if supported:
        return supported
    if too_new:
        warn(f"only Python newer than {MAX_PY[0]}.{MAX_PY[1]} found ({' '.join(too_new)}); "
             f"its dependency wheels may not exist yet. If pip fails, install "
             f"Python {MAX_PY[0]}.{MAX_PY[1]} and re-run.")
    return too_new


# ---------- prompts ----------

def clean_path(raw: str) -> str:
    """Strip whitespace and one layer of surrounding quotes.

    Windows Explorer's "Copy as path" wraps the result in double quotes; users on
    any shell often paste single- or double-quoted paths. Treat the quotes as
    decoration, not part of the path.
    """
    s = raw.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"'):
        s = s[1:-1].strip()
    return s


def prompt(label: str, default: str | None = None) -> str:
    suffix = f" [{default}]" if default else ""
    while True:
        try:
            raw = input(f"{label}{suffix}: ").strip()
        except EOFError:
            print()
            return default or ""
        if raw:
            return raw
        if default is not None:
            return default
        print("(value required)")


def prompt_yes_no(label: str, default: bool = True) -> bool:
    d = "Y/n" if default else "y/N"
    while True:
        try:
            raw = input(f"{label} [{d}]: ").strip().lower()
        except EOFError:
            print()
            return default
        if not raw:
            return default
        if raw in ("y", "yes"):
            return True
        if raw in ("n", "no"):
            return False


def prompt_vault(initial: Path | None) -> Path:
    while True:
        raw = prompt("Vault root (must contain or will contain a Brain/ subdir)",
                     default=str(initial) if initial else None)
        chosen = Path(clean_path(raw)).expanduser()
        if chosen.exists() and chosen.is_dir():
            return chosen.resolve()
        if not chosen.exists():
            if prompt_yes_no(f"  {chosen} does not exist — create it?", default=False):
                chosen.mkdir(parents=True, exist_ok=True)
                return chosen.resolve()
        else:
            print(f"  {chosen} exists but is not a directory.")


def prompt_claude_dirs(detected: list[Path]) -> list[Path]:
    if detected:
        info("Detected Claude config dirs:")
        for i, d in enumerate(detected, 1):
            info(f"  {i}. {d}")
        info("Enter numbers separated by commas to install into those dirs,")
        info("or type a custom path (or 'all' to install into every detected dir).")
        raw = prompt("Choice", default="all")
    else:
        info("No ~/.claude* directories found. Enter the path you'd like to install into")
        info("(it will be created if it doesn't exist; e.g. ~/.claude or ~/.claude-personal).")
        raw = prompt("Claude config dir", default=str(Path.home() / ".claude"))

    chosen: list[Path] = []
    if raw.strip().lower() == "all" and detected:
        return detected

    for token in raw.split(","):
        token = clean_path(token)
        if not token:
            continue
        if token.isdigit() and detected:
            idx = int(token) - 1
            if 0 <= idx < len(detected):
                chosen.append(detected[idx])
                continue
            warn(f"  out-of-range selection: {token}")
            continue
        p = Path(token).expanduser().resolve()
        if not p.exists():
            if prompt_yes_no(f"  {p} does not exist — create it?", default=True):
                p.mkdir(parents=True, exist_ok=True)
            else:
                continue
        chosen.append(p)

    if not chosen:
        die("no Claude config dirs selected")
    return chosen


# ---------- install steps ----------

def _venv_is_healthy() -> bool:
    """Sanity-check an existing venv: interpreter runs at MIN_PY+ AND pip's shebang is valid.

    After the repo is renamed (e.g. AiBrain → Ai-Brain), console scripts keep the
    old absolute shebang and fail to exec with a confusing FileNotFoundError. We
    detect that here so the venv gets rebuilt instead of poisoning step 2. The
    version check catches a separate trap: a venv built against a too-old Python
    (e.g. macOS /usr/bin/python3 == 3.9) passes a bare `import sys` test but later
    fails `pip install brain-mcp` because pyproject demands >= 3.11.
    """
    if not VENV_PY.exists() or not VENV_PIP.exists():
        return False
    try:
        res = subprocess.run(
            [str(VENV_PY), "-c", _VERSION_GATE],
            capture_output=True, check=False, timeout=10,
        )
        if res.returncode != 0:
            return False
        # Above the ceiling: rebuild if a supported interpreter is now available.
        res = subprocess.run(
            [str(VENV_PY), "-c", _CEILING_GATE],
            capture_output=True, check=False, timeout=10,
        )
        if res.returncode != 0 and _python_candidates()[0]:
            return False
        res = subprocess.run(
            [str(VENV_PIP), "--version"],
            capture_output=True, check=False, timeout=10,
        )
        return res.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def ensure_venv(num: int, total: int) -> None:
    if _venv_is_healthy():
        return
    # Everything that can refuse runs BEFORE the stale venv is removed: a failed
    # interpreter lookup or a locked executable must leave the old venv in place,
    # not a machine with no venv at all.
    py = find_python3()
    if not py:
        die(f"no Python >= {MIN_PY[0]}.{MIN_PY[1]} found on PATH. Install it and re-run.")
    if VENV_DIR.exists():
        refuse_if_locked(locked_venv_scripts())
        step(num, total, f"rebuilding stale venv at {VENV_DIR}")
        shutil.rmtree(VENV_DIR)
    else:
        step(num, total, f"creating Python venv at {VENV_DIR}")
    res = subprocess.run(py + ["-m", "venv", str(VENV_DIR)], check=False)
    if res.returncode != 0:
        die(f"venv creation failed (exit {res.returncode})")
    # `python -m pip`, not pip.exe: on Windows pip.exe cannot replace itself.
    subprocess.run([str(VENV_PY), "-m", "pip", "install", "--quiet", "--upgrade", "pip"],
                   check=False)


LOCKED_SCRIPTS_HINT = """  pip uninstalls brain_mcp before writing the replacement, so installing
  now would remove the package and then fail to put it back, leaving the
  venv with no brain_mcp at all.

  Close other Claude Code sessions, stop any running MCP server, and let a
  background `brain reindex` finish. Then re-run this installer."""


def locked_venv_scripts():
    """Brain console scripts in the venv that another process is holding open.

    This is the exact precondition that breaks the install below. pip uninstalls
    brain_mcp *before* writing its replacement, so a `brain.exe` held open by a
    live MCP server, a background `brain reindex`, or another session's hook makes
    the write fail after the removal already succeeded -- leaving the venv with no
    brain_mcp at all. That is strictly worse than not having run setup, and it is
    how a 2026-09-07 machine bring-up lost its package mid-repair.

    Opening for append is a real write-lock probe, not a guess from a process
    list: it asks the OS the same question pip is about to ask, needs no psutil,
    and keeps this file stdlib-only. POSIX unlinks and recreates a running
    executable happily, so there is nothing to probe there.
    """
    if not IS_WINDOWS:
        return []
    locked = []
    for exe in sorted(VENV_PY.parent.glob("brain*.exe")):
        try:
            with open(exe, "ab"):
                pass
        except OSError:
            locked.append(exe)
    return locked


def refuse_if_locked(locked) -> None:
    """die(code=5) naming the Brain executables `locked_venv_scripts()` found, if any."""
    if locked:
        names = "".join("      " + p.name + "\n" for p in locked)
        die("these Brain executables in the venv are in use by another process:\n"
            + names + "\n" + LOCKED_SCRIPTS_HINT, code=5)


def package_importable():
    """Does the venv still have a working brain_mcp? Asked from a foreign cwd.

    Imports modules that pull in the real dependencies (pyyaml, mcp): a freshly
    rebuilt venv gets brain_mcp from the --no-deps step even when the dependency
    install then fails, and a bare `import brain_mcp` would call that intact.
    """
    if not VENV_PY.exists():
        return False
    cwd = os.environ.get("TEMP") if IS_WINDOWS else "/tmp"
    res = subprocess.run(
        [str(VENV_PY), "-c", "import brain_mcp.vault, brain_mcp.server"],
        cwd=cwd or str(REPO_DIR), capture_output=True, check=False,
    )
    return res.returncode == 0


def install_brain_mcp(num: int, total: int) -> None:
    step(num, total, "installing brain-mcp into venv")

    # Refuse BEFORE touching anything. A refused install leaves a working Brain;
    # a half-done one leaves no Brain. See locked_venv_scripts().
    refuse_if_locked(locked_venv_scripts())

    # Two-step: `--force-reinstall --no-deps` catches local source edits (the
    # pyproject version doesn't bump on every edit, so pip would otherwise skip).
    # The second plain install pulls mcp/pyyaml/fastembed/numpy on first run and
    # is near-instant on subsequent runs. Collapsing to a single --force-reinstall
    # would re-extract ~300 MB of deps every time.
    try:
        subprocess.run(
            [str(VENV_PIP), "install", "--quiet", "--force-reinstall", "--no-deps",
             str(MCP_SERVER_DIR)],
            check=True,
        )
        subprocess.run([str(VENV_PIP), "install", "--quiet", str(MCP_SERVER_DIR)], check=True)
    except subprocess.CalledProcessError as exc:
        # A traceback is the wrong output here: the one thing the operator needs to
        # know is whether the venv still has a Brain, and pip's own error has already
        # scrolled past above. The preflight catches the common cause; this covers the
        # rest (a full disk, a half-built wheel, a lock taken during the install).
        if package_importable():
            state = ("brain_mcp is still importable, so the previous install is intact "
                     "and nothing was lost.")
        else:
            state = ("brain_mcp is NOT importable -- the venv no longer has the package. "
                     "Re-run this installer once nothing is holding the venv open.")
        die("pip failed (exit " + str(exc.returncode) + ") installing brain-mcp.\n  "
            + state, code=5)

    # The `dev` extra (pytest) is installed SEPARATELY and non-fatally, on purpose.
    # It has to be installed for run_tests() to have anything to run -- until
    # 2026-08-25 no installer installed it, so a fresh venv could not run the suite
    # at all, and a test that had never passed on macOS or Linux sat red through a
    # whole review cycle without anyone seeing it.
    #
    # But it must not be able to FAIL the install: a machine that has the real
    # dependencies in its pip cache and not pytest would otherwise lose its memory
    # system over a testing convenience. A missing pytest degrades to a skipped
    # self-test, which run_tests() reports honestly.
    res = subprocess.run(
        [str(VENV_PIP), "install", "--quiet", f"{MCP_SERVER_DIR}[dev]"],
        check=False, capture_output=True, text=True,
    )
    if res.returncode != 0:
        warn("could not install the 'dev' extra (pytest); the self-test step will be skipped.")


def sanity_import(num: int, total: int, vault_root: Path) -> None:
    step(num, total, "import smoke test from foreign cwd")
    env = os.environ.copy()
    env["BRAIN_VAULT"] = str(vault_root)
    cwd = os.environ.get("TEMP") if IS_WINDOWS else "/tmp"
    res = subprocess.run(
        [str(VENV_PY), "-c", "from brain_mcp import vault, server, embed, compact"],
        env=env, cwd=cwd or str(REPO_DIR), check=False,
    )
    if res.returncode != 0:
        die("brain_mcp module failed to import from a foreign cwd. Aborting.", code=2)


def warm_embedder(num: int, total: int, vault_root: Path) -> None:
    # embed.py pins a stable, machine-local cache (%LOCALAPPDATA%\Ai-Brain\fastembed on
    # Windows, ~/.cache/ai-brain/fastembed elsewhere) so this one-time download lands
    # there and every later load is offline — no per-recall HuggingFace round-trip, which
    # when slow/unreachable previously hung brain_recall. Override the location with
    # BRAIN_EMBED_CACHE; force-online model updates with BRAIN_EMBED_OFFLINE=0.
    step(num, total, "warming up embedding model (one-time ONNX download, ~65MB)")
    env = os.environ.copy()
    env["BRAIN_VAULT"] = str(vault_root)
    env.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
    res = subprocess.run(
        [str(VENV_PY), "-c", "from brain_mcp.embed import EmbedIndex; EmbedIndex.warm()"],
        env=env, check=False,
    )
    if res.returncode != 0:
        warn("embed warm-up failed; vector recall will fall back to ripgrep until resolved.")


def run_tests(num: int, total: int, skip: bool) -> tuple[bool, str]:
    """Run the package's own test suite against the source tree.

    Returns (ok, reason). A failure never blocks the install -- by this point the
    venv is built and the wiring still needs to land -- but it is reported loudly
    and makes the process exit nonzero, the same contract a refused settings.json
    already has. Silence is what this step exists to end.
    """
    if skip:
        step(num, total, "self-test skipped (--skip-tests)")
        return True, "skipped"
    tests_dir = MCP_SERVER_DIR / "tests"
    if not tests_dir.is_dir():
        step(num, total, "self-test skipped (no tests/ in this checkout)")
        return True, "no tests"

    step(num, total, "running the test suite")
    # conftest.py builds a throwaway vault and points BRAIN_VAULT at it. Drop any
    # inherited value so the suite cannot be steered at -- or write into -- the
    # user's real vault. Drop every other BRAIN_* knob too, and CLAUDE_PROJECT_DIR:
    # a user's `BRAIN_BUNDLE_BUDGET_KB=48` in settings.json reached this suite when
    # setup ran from a Claude Code session and failed four budget tests, which would
    # have exited 4 over a green checkout (2026-09-29).
    env = {k: v for k, v in os.environ.items()
           if not k.startswith("BRAIN_") and k != "CLAUDE_PROJECT_DIR"}
    try:
        res = subprocess.run(
            [str(VENV_PY), "-m", "pytest", "-q"],
            cwd=str(MCP_SERVER_DIR), env=env,
            capture_output=True, text=True, check=False, timeout=900,
        )
    except subprocess.TimeoutExpired:
        warn("the test suite timed out after 15 minutes; skipping.")
        return False, "timed out"
    except OSError as exc:
        warn(f"could not run the test suite: {exc}")
        return False, str(exc)

    out = (res.stdout or "") + (res.stderr or "")
    if "No module named pytest" in out:
        step(num, total, "self-test skipped (pytest not installed)")
        return True, "pytest missing"
    if res.returncode == 5:  # pytest's "no tests collected"
        warn("the test suite collected no tests.")
        return True, "no tests collected"
    if res.returncode != 0:
        info("")
        for line in out.strip().splitlines()[-25:]:
            info(f"       {line}")
        info("")
        return False, f"pytest exited {res.returncode}"

    summary = next(
        (ln.strip() for ln in reversed(out.strip().splitlines()) if "passed" in ln or "skipped" in ln),
        "",
    )
    if summary:
        info(f"       {summary}")
    return True, ""


def ensure_brain_layout(vault_root: Path) -> None:
    for sub in ("user", "feedback", "references", "projects"):
        (vault_root / "Brain" / sub).mkdir(parents=True, exist_ok=True)


def _slashed(path: Path) -> str:
    """Forward slashes on Windows: Claude Code often runs Bash-tool commands through
    Git Bash, which eats single backslashes. Forward slashes work in cmd.exe, bash
    and python.exe alike. POSIX paths are returned untouched."""
    return str(path).replace("\\", "/") if IS_WINDOWS else str(path)


def render_agent_launcher(vault_root: Path) -> str:
    """The model-facing entry point: a Python file, on purpose, on every platform.

    No shell ever re-parses the model's arguments on the way in. The previous
    Windows shape, a `brain.cmd` wrapper forwarding `%*`, was a command-injection
    hole: cmd.exe re-expands `%*` after Git Bash has finished quoting, so a query
    argument of `x"&echo pwned` ran `echo pwned` as a second command through the
    pre-approved wrapper (the BatBadBut class, CVE-2024-24576) -- and cmd expanded
    any `%VAR%` inside arguments too. The previous POSIX shape,
    `BRAIN_AGENT_SURFACE=1 BRAIN_VAULT="..." "/venv/bin/brain"`, had the opposite
    problem: Claude Code's allow-rule matcher does not reliably match past a
    leading `VAR=value` assignment, so the rule may never have applied. A Python
    launcher run by the venv interpreter has neither: python.exe receives argv
    already split, the two variables are set from inside the process, and the
    approved prefix is two plain quoted paths.

    The vault path is embedded with repr(), so backslashes and quotes are Python
    literals rather than escape sequences. The launcher must be run by the venv's
    python -- that is what the pre-approved command names -- so `brain_mcp` imports
    without any sys.path manipulation.
    """
    return (
        "#!/usr/bin/env python3\n"
        f"# {MANAGED_MARKER}\n"
        "# Generated by brain-setup.py - do not edit by hand. Re-run brain-setup.py to regenerate.\n"
        '"""The pre-approved Brain CLI entry point for this Claude config dir.\n'
        "\n"
        "Run by the venv's python (the approved command is `\"<venv python>\" \"<this file>\"`),\n"
        "so `brain_mcp` imports with no sys.path games. It is a Python file rather than a\n"
        "batch or shell wrapper so that no shell re-parses the model's arguments: cmd.exe\n"
        "re-expands `%*` after the caller has quoted it, which turned `x\"&echo pwned` into a\n"
        "second command (BatBadBut, CVE-2024-24576). Python receives argv already split,\n"
        "and nothing here reads it.\n"
        "\n"
        "BRAIN_AGENT_SURFACE=1 makes the CLI refuse --file, --from-pi and --from-cherryd,\n"
        "and `doctor --cwd`: this invocation runs unattended, so it may not read arbitrary\n"
        "local files into the vault or point doctor's git calls at another directory. Operators run the venv's `brain` executable directly and keep the full CLI.\n"
        '"""\n'
        "import os\n"
        "\n"
        f"os.environ[\"BRAIN_VAULT\"] = {str(vault_root)!r}\n"
        'os.environ["BRAIN_AGENT_SURFACE"] = "1"\n'
        "\n"
        "from brain_mcp.cli import main  # noqa: E402  (the environment must be set first)\n"
        "\n"
        'if __name__ == "__main__":\n'
        "    main()\n"
    )


def write_agent_launcher(claude_dir: Path, vault_root: Path) -> Path:
    launcher = claude_dir / AGENT_LAUNCHER_NAME
    _write_managed(launcher, render_agent_launcher(vault_root))
    return launcher


def check_install_paths(claude_dir: Path, vault_root: Path) -> None:
    """Raise brain_settings_merge.UnsafePathError for a path a generated command embeds.

    Covers the vault, venv python, hooks dir, config dir and the launcher paths
    derived from it. Called once up front in main(), so a bad path fails before
    anything is written, and again at the entry points that embed paths.
    """
    for path, label in (
        (vault_root, "vault path"),
        (VENV_PY, "venv python path"),
        (HOOKS_DIR, "hooks directory"),
        (claude_dir, "Claude config directory"),
        (claude_dir / AGENT_LAUNCHER_NAME, "launcher path"),
        (claude_dir / LAUNCH_CMD_NAME, "launcher path"),
    ):
        brain_settings_merge.validate_command_path(path, label)


def brain_cmd_token(claude_dir: Path, vault_root: Path) -> str:
    """The invocation substituted for __BRAIN_CMD__ in the rendered templates.

    `"<venv python>" "<config-dir>/brain-agent.py"` on every platform: two quoted
    paths, no env-var prefix, no `.cmd`. Writing the launcher is a side effect on
    purpose -- the token must never name a file that does not exist. This string is
    also what `permissions.allow` pre-approves (one rule per agent subcommand), so
    everything it runs is unattended; the launcher carries BRAIN_AGENT_SURFACE=1 for
    exactly that reason, and an invocation that bypasses it is simply not
    pre-approved and prompts like any other command.
    """
    check_install_paths(claude_dir, vault_root)
    launcher = write_agent_launcher(claude_dir, vault_root)
    return f'"{_slashed(VENV_PY)}" "{_slashed(launcher)}"'


def _write_managed(path: Path, text: str, encoding: str = "utf-8") -> None:
    """Write a file we own; back up a hand-written one first and say so.

    A global CLAUDE.md the user wrote themselves is their configuration, not ours
    to replace silently. The marker is how we tell the difference -- see
    brain_settings_merge.write_managed_text.
    """
    backup = brain_settings_merge.write_managed_text(path, text, encoding=encoding)
    if backup is not None:
        info(f"       existing {path.name} had no managed-by marker (not ours) -- backed it up to")
        info(f"         {backup}")


def render_global_claude_md(claude_dir: Path, vault_root: Path, cmd: str) -> None:
    template = (TEMPLATES_DIR / "global-CLAUDE.md").read_text(encoding="utf-8")
    rendered = template.replace("__BRAIN_VAULT__", str(vault_root)).replace("__BRAIN_CMD__", cmd)
    _write_managed(claude_dir / "CLAUDE.md", rendered)


def copy_brain_skill(claude_dir: Path, cmd: str) -> None:
    src = TEMPLATES_DIR / "skills" / "brain" / "SKILL.md"
    dst_dir = claude_dir / "skills" / "brain"
    dst_dir.mkdir(parents=True, exist_ok=True)
    template = src.read_text(encoding="utf-8")
    _write_managed(dst_dir / "SKILL.md", template.replace("__BRAIN_CMD__", cmd))


class LauncherError(Exception):
    """A generated launcher cannot be written for this install's paths."""


def batch_file_encoding() -> str:
    """The codepage cmd.exe reads a batch file in.

    That is the OEM codepage (cp437, cp850, cp936, ...), not UTF-8 and not the
    ANSI codepage Python's locale reports. A `.cmd` written as UTF-8 with a
    non-ASCII path in it sets BRAIN_VAULT to a directory that does not exist, and
    every hook then fails silently. Falls back to the ANSI codepage when the OEM
    query is unavailable -- still a real Windows codepage -- and to ASCII off
    Windows, where a batch file is never executed anyway.
    """
    if not IS_WINDOWS:
        return "ascii"
    try:
        import ctypes

        oem = ctypes.windll.kernel32.GetOEMCP()  # type: ignore[attr-defined]
        if oem:
            return codecs.lookup(f"cp{oem}").name
    except (AttributeError, OSError, LookupError, ValueError):
        pass
    return "mbcs"


def _batch_literal(path: Path) -> str:
    """A path baked into a batch line: `%` doubled so cmd does not expand it.

    A bare `%` in a batch file is a variable reference, so a vault at `D:\\v%1x`
    would splice the hook's first argument into BRAIN_VAULT. Only applied to the
    paths we bake in -- `%*`, `%~1` and `%ERRORLEVEL%` are meant to expand.
    """
    return str(path).replace("%", "%%")


def write_windows_launch_cmd(
    claude_dir: Path, vault_root: Path, encoding: str | None = None,
    hooks_dir: Path | None = None,
) -> Path:
    """Generate the per-install brain-launch.cmd the hook commands run (Windows).

    HOOK-facing only, and it stays a batch file for that reason: its arguments are
    fixed hook names from settings.json, never text a model chose. The model-facing
    launcher is `brain-agent.py`. Raises LauncherError, with a message a user can
    act on, when a path cannot be expressed in the OEM codepage.

    Arguments after the hook name are forwarded (`%2`..`%9`): the preload hooks
    are registered as `<launch.cmd> session_start --part I --parts N` (see
    vault.PRELOAD_PARTS) and a launcher that dropped them would silently deliver
    the whole bundle from every entry, N times over.

    `hooks_dir` is where `%~1.py` is looked up: the repo's `hooks/` for a Claude
    config dir, `antigravity/hooks/` for the Antigravity plugin, which gets its own
    copy of this launcher in its plugin directory (`claude_dir` is then that
    directory). Same body, same encoding, same marker; only the directory differs.
    """
    encoding = encoding or batch_file_encoding()
    hooks_dir = HOOKS_DIR if hooks_dir is None else hooks_dir
    launch_cmd = claude_dir / LAUNCH_CMD_NAME
    check_install_paths(claude_dir, vault_root)
    brain_settings_merge.validate_command_path(hooks_dir, "hooks directory")
    body = (
        "@echo off\r\n"
        f"rem {MANAGED_MARKER}\r\n"
        "rem Generated by brain-setup.py - do not edit by hand. Re-run brain-setup.py to regenerate.\r\n"
        "setlocal\r\n"
        f'set "BRAIN_VAULT={_batch_literal(vault_root)}"\r\n'
        f'"{_batch_literal(VENV_PY)}" "{_batch_literal(hooks_dir)}\\%~1.py" %2 %3 %4 %5 %6 %7 %8 %9\r\n'
        "exit /b %ERRORLEVEL%\r\n"
    )
    try:
        _write_managed(launch_cmd, body, encoding=encoding)
    except UnicodeEncodeError as exc:
        bad = exc.object[exc.start:exc.end]
        raise LauncherError(
            f"cannot write {launch_cmd}: cmd.exe reads batch files in the OEM codepage "
            f"({encoding}), and {bad!r} in one of the baked-in paths (vault, repo, or "
            f"config dir) cannot be encoded there. The hooks would set BRAIN_VAULT to a "
            f"path that does not exist. Move that directory to a path this codepage can "
            f"express (ASCII is always safe) and re-run."
        ) from exc
    return launch_cmd


def merge_settings_json(claude_dir: Path, vault_root: Path, cmd: str) -> tuple[bool, str]:
    """Merge the Brain hook block + permission rule into settings.json.

    Returns (ok, reason). The merge itself — pruning our old entries, APPENDING our
    groups to whatever third-party hooks already exist for the same events, the
    refusal to rewrite an unparseable file, the backup and the atomic write — lives
    in brain_settings_merge so install and uninstall share one implementation.
    """
    settings_path = claude_dir / "settings.json"
    try:
        check_install_paths(claude_dir, vault_root)
    except brain_settings_merge.UnsafePathError as exc:
        warn(str(exc))
        return False, str(exc)
    if IS_WINDOWS:
        try:
            launch_cmd = write_windows_launch_cmd(claude_dir, vault_root)
        except LauncherError as exc:
            warn(str(exc))
            return False, str(exc)
        template_path = TEMPLATES_DIR / "settings.hooks.win.json"
        kwargs = {"brain_launch": str(launch_cmd)}
    else:
        template_path = TEMPLATES_DIR / "settings.hooks.json"
        kwargs = {
            "brain_python": str(VENV_PY),
            "brain_hooks": str(HOOKS_DIR),
            "brain_vault": str(vault_root),
        }

    try:
        report = brain_settings_merge.merge(
            settings_path,
            template_path,
            brain_cmd=cmd,
            **kwargs,
        )
    except brain_settings_merge.SettingsError as exc:
        warn(str(exc))
        for line in brain_settings_merge.REPAIR_HINT.splitlines():
            warn(line.strip())
        return False, str(exc)
    except OSError as exc:
        warn(f"could not write {settings_path}: {exc} (original left unchanged)")
        return False, f"could not write {settings_path}: {exc}"

    if report["auto_memory"] == "disabled":
        info("       Claude Code auto memory disabled (the Brain replaces it; uninstall restores it)")
    if report["backup"]:
        info(f"       backup of previous settings.json: {report['backup']}")
    return True, ""


def _is_default_claude_dir(claude_dir: Path) -> bool:
    """Return True when claude_dir resolves to the Claude CLI's default config dir."""
    default = Path.home() / ".claude"
    try:
        return claude_dir.resolve() == default.resolve()
    except (OSError, RuntimeError):
        return str(claude_dir).rstrip("\\/") == str(default).rstrip("\\/")


def _mcp_config_file(claude_dir: Path) -> Path:
    """Return the .claude.json that `claude mcp` reads/writes for `claude_dir`.

    The default config dir (~/.claude) is special: its user-scope config file
    lives at ~/.claude.json (home), NOT inside ~/.claude/. Custom config dirs
    (set via CLAUDE_CONFIG_DIR) keep a sibling .claude.json inside the dir.
    """
    if _is_default_claude_dir(claude_dir):
        return Path.home() / ".claude.json"
    return claude_dir / ".claude.json"


def register_mcp(claude_dir: Path, vault_root: Path) -> tuple[bool, str]:
    """Register brain as a user-scope MCP server for `claude_dir`.

    Returns (ok, failure_reason). reason is '' on success.
    """
    claude_bin = os.environ.get("CLAUDE_BIN", "claude")
    if not shutil.which(claude_bin):
        return False, f"'{claude_bin}' not on PATH (install Claude Code, or set CLAUDE_BIN)"

    # `claude mcp add --scope user` writes to $CLAUDE_CONFIG_DIR/.claude.json
    # when the env var is set, but to $HOME/.claude.json when it isn't - two
    # different files. When claude_dir is the default location, leave the env
    # var unset so the write lands where a plain `claude` invocation later
    # reads from. For custom dirs each has its own sibling .claude.json.
    env = os.environ.copy()
    if _is_default_claude_dir(claude_dir):
        env.pop("CLAUDE_CONFIG_DIR", None)
    else:
        env["CLAUDE_CONFIG_DIR"] = str(claude_dir)

    # Idempotent: drop any existing 'brain' user-scope server first.
    subprocess.run([claude_bin, "mcp", "remove", "brain", "--scope", "user"],
                   env=env, capture_output=True, check=False)

    res = subprocess.run(
        [claude_bin, "mcp", "add", "brain", "--scope", "user",
         "-e", f"BRAIN_VAULT={vault_root}",
         "--", str(VENV_PY), "-m", "brain_mcp"],
        env=env, capture_output=True, text=True, check=False,
    )
    if res.returncode != 0:
        err = (res.stderr or res.stdout or "").strip()
        return False, f"'claude mcp add' exited {res.returncode}: {err}"

    # Verify the entry actually PERSISTED to the config file `claude` will read
    # from when launched against this dir — not a transient `claude mcp list`
    # snapshot. The old check grepped `claude mcp list`, which passed whenever a
    # 'brain' line appeared at that instant; it silently missed the case where
    # the entry landed in a different config file than the one this dir launches
    # with (e.g. registered the default dir's ~/.claude.json but the user runs
    # Claude under CLAUDE_CONFIG_DIR=.claude-foo). Read mcpServers directly.
    config_file = _mcp_config_file(claude_dir)
    try:
        cfg = json.loads(config_file.read_text(encoding="utf-8")) if config_file.exists() else {}
    except (OSError, json.JSONDecodeError) as e:
        return False, f"could not read {config_file} to verify registration: {e}"
    if "brain" not in (cfg.get("mcpServers") or {}):
        return False, (
            f"'claude mcp add' returned success but 'brain' is not in "
            f"mcpServers of {config_file}"
        )

    return True, ""


def _is_brain_only_mcp_json(path: Path) -> bool:
    """True when `.mcp.json` holds nothing but a Brain registration.

    The file is only ours to delete if we are the only thing in it: a user who
    keeps their own project-scope servers in a `.mcp.json` inside the config dir
    would otherwise lose them to a "cleanup" that never looked.
    """
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, ValueError):
        return False
    if not isinstance(data, dict) or set(data) - {"mcpServers"}:
        return False
    servers = data.get("mcpServers")
    if not isinstance(servers, dict) or set(servers) != {"brain"}:
        return False
    return "brain_mcp" in json.dumps(servers.get("brain"))


def cleanup(claude_dir: Path) -> None:
    """Remove leftovers of earlier install shapes.

    - `.mcp.json`: an early setup wrote one here, but Claude Code only reads that
      file from a project dir, never a config dir, so it never worked. Deleted only
      when it is a Brain-only registration.
    - `brain.cmd`: the retired model-facing wrapper (command injection through
      `%*`, see render_agent_launcher). Its permission rules were pruned by the
      settings merge; the file itself is deleted so nothing can be pointed back at
      it. Only when it says it was generated -- a file we cannot identify is not
      ours to remove.
    """
    stale = claude_dir / ".mcp.json"
    if stale.exists():
        if _is_brain_only_mcp_json(stale):
            try:
                stale.unlink()
                info(f"       removed obsolete {stale.name} (a Brain-only registration that never worked here)")
            except OSError as exc:
                warn(f"could not remove {stale}: {exc}")
        else:
            info(f"       leaving {stale} alone: it is not a Brain-only registration")

    legacy = claude_dir / LEGACY_BRAIN_CMD_NAME
    if legacy.exists():
        if brain_settings_merge.is_generated_launcher(legacy):
            try:
                legacy.unlink()
                info(f"       removed legacy {legacy.name} (superseded by {AGENT_LAUNCHER_NAME}; "
                     f"its permission rules were pruned)")
            except OSError as exc:
                warn(f"could not remove legacy {legacy}: {exc} -- delete it by hand; it is no longer pre-approved")
        else:
            warn(f"{legacy} exists but does not say it was generated by a Brain installer; leaving it alone")


# ---------- Antigravity CLI ----------

def default_antigravity_config_dir() -> Path:
    """Antigravity's global customization root; plugins/ under it is discovered."""
    return Path.home() / ".gemini" / "config"


def default_antigravity_cli_dir() -> Path:
    """Where the Antigravity CLI keeps settings.json (and its permission rules)."""
    return Path.home() / ".gemini" / "antigravity-cli"


def check_antigravity_paths(config_dir: Path, vault_root: Path) -> None:
    """Raise UnsafePathError for any path the generated plugin embeds in a command."""
    plugin_dir = brain_settings_merge.antigravity_plugin_dir(config_dir)
    for path, label in (
        (vault_root, "vault path"),
        (VENV_PY, "venv python path"),
        (AGY_HOOKS_DIR, "Antigravity hooks directory"),
        (plugin_dir, "Antigravity plugin directory"),
    ):
        brain_settings_merge.validate_command_path(path, label)
    if IS_WINDOWS:
        brain_settings_merge.validate_cmd_exe_path(plugin_dir / LAUNCH_CMD_NAME, "launcher path")


def antigravity_hooks_ready() -> bool:
    """True once every hook script hooks.json would run exists in this checkout.

    Until then the plugin ships without hooks.json: a hook pointing at a missing
    script fails on every model call (PreInvocation fires before each one).
    """
    return all((AGY_HOOKS_DIR / f"{name}.py").is_file()
               for name in brain_settings_merge.ANTIGRAVITY_HOOK_SCRIPTS)


def install_antigravity(config_dir: Path, cli_dir: Path, vault_root: Path) -> dict:
    """Write the ai-brain plugin and merge its MCP allow rules. Returns a result dict.

    Same shape as the Claude install: every substituted path validated before
    anything is written, files the format can mark carry MANAGED_MARKER, the JSON
    files are claimed by the plugin's sidecar, and settings.json goes through the
    shared merge (backup, atomic write, refuse an unparseable file).
    """
    plugin_dir = brain_settings_merge.antigravity_plugin_dir(config_dir)
    settings_path = cli_dir / "settings.json"
    result = {"plugin_dir": plugin_dir, "settings": settings_path, "ok": False,
              "reason": "", "plugin_ok": False, "hooks": False}
    info("")
    info(f"━━━ installing the Antigravity plugin into {plugin_dir} ━━━")
    try:
        check_antigravity_paths(config_dir, vault_root)
        hooks = antigravity_hooks_ready()
        files = brain_settings_merge.render_antigravity_plugin(
            TEMPLATES_DIR,
            windows=IS_WINDOWS,
            brain_python=str(VENV_PY),
            brain_vault=str(vault_root),
            brain_hooks=str(AGY_HOOKS_DIR),
            brain_launch=str(plugin_dir / LAUNCH_CMD_NAME),
            include_hooks=hooks,
        )
    except (brain_settings_merge.UnsafePathError, brain_settings_merge.SettingsError) as exc:
        warn(str(exc))
        result["reason"] = str(exc)
        return result
    result["hooks"] = hooks

    step(1, 2, f"writing {plugin_dir}")
    # Recorded before anything lands: the plugin runs the shared venv, and uninstall
    # must know to look here before deleting it.
    brain_settings_merge.record_install(REPO_DIR, plugin_dir, key="antigravity_plugins")
    keep = (LAUNCH_CMD_NAME,) if IS_WINDOWS and hooks else ()
    try:
        report = brain_settings_merge.install_antigravity_plugin(plugin_dir, files, keep=keep)
        if keep:
            try:
                write_windows_launch_cmd(plugin_dir, vault_root, hooks_dir=AGY_HOOKS_DIR)
            except LauncherError:
                # No hooks.json may point at a launcher that was not written: take the
                # plugin back to MCP + rules only, then report the failure.
                files.pop("hooks.json", None)
                brain_settings_merge.install_antigravity_plugin(plugin_dir, files)
                raise
    except (brain_settings_merge.PluginDirError, LauncherError, OSError) as exc:
        warn(str(exc))
        result["reason"] = str(exc)
        return result
    result["plugin_ok"] = True
    tightened = brain_settings_merge.tighten_backups(
        plugin_dir, plugin_dir / "rules", plugin_dir / "skills" / "brain")
    if tightened:
        info(f"       tightened {len(tightened)} existing .brain-backup-* file(s) to owner-only (0600)")
    for backup in report["backups"]:
        info(f"       a file there had no managed-by marker (not ours) -- backed it up to {backup}")
    if report["written"] or report["removed"]:
        info(f"       wrote {len(report['written'])} file(s), removed {len(report['removed'])} stale")
    else:
        info("       already up to date")
    if not hooks:
        info(f"       no hooks.json yet: {AGY_HOOKS_DIR} does not have all of "
             f"{', '.join(n + '.py' for n in brain_settings_merge.ANTIGRAVITY_HOOK_SCRIPTS)}")

    step(2, 2, f"pre-approving the brain_* MCP tools in {settings_path}")
    try:
        merged = brain_settings_merge.merge_antigravity_settings(settings_path)
    except (brain_settings_merge.SettingsError, OSError) as exc:
        warn(str(exc))
        for line in brain_settings_merge.REPAIR_HINT.splitlines():
            warn(line.strip())
        result["reason"] = str(exc)
        return result
    if merged["wrote"]:
        info(f"       added {merged['added']} allow rule(s) for {brain_settings_merge.ANTIGRAVITY_SERVER_ID}")
        if merged["backup"]:
            info(f"       backup of previous settings.json: {merged['backup']}")
    else:
        info("       allow rules already up to date")
    if not shutil.which("agy"):
        info("       Antigravity CLI (agy) not found on PATH; the plugin is installed for when it is.")
    result["ok"] = True
    return result


# ---------- orchestration ----------

def deregister_mcp(claude_dir: Path) -> None:
    """Best-effort removal of a stale user-scope 'brain' MCP registration.

    The CLI-first default means the MCP schemas would just cost ~3k tokens per
    session — remove any registration left by an older setup run so the token
    saving actually lands.
    """
    claude_bin = os.environ.get("CLAUDE_BIN", "claude")
    if not shutil.which(claude_bin):
        return
    env = os.environ.copy()
    if _is_default_claude_dir(claude_dir):
        env.pop("CLAUDE_CONFIG_DIR", None)
    else:
        env["CLAUDE_CONFIG_DIR"] = str(claude_dir)
    subprocess.run([claude_bin, "mcp", "remove", "brain", "--scope", "user"],
                   env=env, capture_output=True, check=False)


def install_one(claude_dir: Path, vault_root: Path, with_mcp: bool) -> dict:
    """Install brain wiring into one Claude config dir.

    Returns a per-step result so the summary can be accurate about which parts of
    the install actually landed — a settings.json we refuse to touch leaves the
    CLAUDE.md and skill correctly installed but no hooks, and saying "installed"
    for that would be a lie.
    """
    info("")
    info(f"━━━ installing into {claude_dir} ━━━")
    claude_dir.mkdir(parents=True, exist_ok=True)
    tightened = brain_settings_merge.tighten_backups(claude_dir, claude_dir / "skills" / "brain")
    if tightened:
        info(f"       tightened {len(tightened)} existing .brain-backup-* file(s) to owner-only (0600)")
    # Recorded first, before any wiring lands: a half-finished install still points
    # at the shared venv, and uninstall must know to look here before deleting it.
    brain_settings_merge.record_install(REPO_DIR, claude_dir)
    ensure_brain_layout(vault_root)

    cmd = brain_cmd_token(claude_dir, vault_root)

    step(1, 5, f"writing {claude_dir}/CLAUDE.md")
    render_global_claude_md(claude_dir, vault_root, cmd)

    step(2, 5, f"writing {claude_dir}/skills/brain/SKILL.md")
    copy_brain_skill(claude_dir, cmd)

    step(3, 5, f"merging hooks into {claude_dir}/settings.json")
    settings_ok, settings_reason = merge_settings_json(claude_dir, vault_root, cmd)

    if with_mcp:
        step(4, 5, "registering brain MCP server (user scope)")
        ok, reason = register_mcp(claude_dir, vault_root)
        if ok:
            info(f"       ✓ registered as user-scope MCP server in {claude_dir}")
    else:
        step(4, 5, "MCP registration skipped (CLI-first default; pass --with-mcp to enable)")
        deregister_mcp(claude_dir)
        ok, reason = True, ""

    step(5, 5, "cleanup")
    cleanup(claude_dir)
    return {
        "claude_dir": claude_dir,
        "mcp_ok": ok,
        "mcp_reason": reason,
        "settings_ok": settings_ok,
        "settings_reason": settings_reason,
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Install the Ai-Brain wiring into one or more Claude Code config dirs.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  python brain-setup.py\n"
            "  python brain-setup.py --vault D:\\Vaults\\Ai-Brain --claude-dir %USERPROFILE%\\.claude-personal\n"
            "  python brain-setup.py --non-interactive --vault ~/Vaults/Ai-Brain \\\n"
            "                        --claude-dir ~/.claude-personal --claude-dir ~/.claude-work\n"
            "\n"
            "The --claude-dir value can be any path. Single-account users use ~/.claude;\n"
            "multi-account users pick their own names (anything starting with .claude is\n"
            "picked up by auto-discovery when --claude-dir is omitted).\n"
        ),
    )
    parser.add_argument("--vault", help="vault root (the directory containing or that will contain Brain/).")
    parser.add_argument("--claude-dir", action="append", default=[],
                        help="Claude config dir to install into. May be repeated.")
    parser.add_argument("--non-interactive", action="store_true",
                        help="fail rather than prompt for missing values; for scripted use.")
    parser.add_argument("--with-mcp", action="store_true",
                        help="also register the brain MCP server with Claude Code "
                             "(default: CLI-first — no MCP registration, and any stale "
                             "user-scope 'brain' entry is removed).")
    parser.add_argument("--with-antigravity", action="store_true",
                        help="also install the ai-brain plugin for the Antigravity CLI (agy) "
                             "and pre-approve its brain_* MCP tools. With "
                             "--non-interactive, --claude-dir becomes optional.")
    parser.add_argument("--antigravity-config-dir",
                        help="Antigravity customization root the plugin goes under "
                             "(<dir>/plugins/ai-brain; default ~/.gemini/config).")
    parser.add_argument("--antigravity-cli-dir",
                        help="Antigravity CLI dir whose settings.json gets the allow rules "
                             "(default ~/.gemini/antigravity-cli).")
    parser.add_argument("--skip-tests", action="store_true",
                        help="skip the self-test step. The suite runs by default and a "
                             "failure makes this installer exit nonzero (the install "
                             "itself still completes).")
    args = parser.parse_args()
    if (args.antigravity_config_dir or args.antigravity_cli_dir) and not args.with_antigravity:
        die("--antigravity-config-dir and --antigravity-cli-dir need --with-antigravity")
    agy_config_dir = (Path(clean_path(args.antigravity_config_dir)).expanduser().resolve()
                      if args.antigravity_config_dir else default_antigravity_config_dir())
    agy_cli_dir = (Path(clean_path(args.antigravity_cli_dir)).expanduser().resolve()
                   if args.antigravity_cli_dir else default_antigravity_cli_dir())

    info("Brain setup")
    info(f"  repo:     {REPO_DIR}")

    # ---- vault ----
    if args.vault:
        vault_root = Path(clean_path(args.vault)).expanduser().resolve()
        if not vault_root.exists():
            if args.non_interactive:
                die(f"vault path does not exist: {vault_root}")
            if not prompt_yes_no(f"vault path {vault_root} does not exist — create it?", default=False):
                die("aborted")
            vault_root.mkdir(parents=True, exist_ok=True)
    elif args.non_interactive:
        die("--vault is required in non-interactive mode")
    else:
        vault_root = prompt_vault(default_vault() if default_vault().exists() else None)
    info(f"  vault:    {vault_root}")

    # ---- claude dirs ----
    if args.claude_dir:
        claude_dirs = []
        for d in args.claude_dir:
            p = Path(clean_path(d)).expanduser().resolve()
            if not p.exists():
                if args.non_interactive:
                    p.mkdir(parents=True, exist_ok=True)
                elif not prompt_yes_no(f"claude config dir {p} does not exist — create it?", default=True):
                    continue
                else:
                    p.mkdir(parents=True, exist_ok=True)
            claude_dirs.append(p)
        if not claude_dirs:
            die("no Claude config dirs to install into")
    elif args.non_interactive and args.with_antigravity:
        claude_dirs = []  # an Antigravity-only install
    elif args.non_interactive:
        die("--claude-dir is required in non-interactive mode")
    else:
        claude_dirs = prompt_claude_dirs(discover_claude_dirs())

    info("  config:   " + (", ".join(str(c) for c in claude_dirs) or "(no Claude config dir)"))
    if args.with_antigravity:
        info(f"  agy:      {brain_settings_merge.antigravity_plugin_dir(agy_config_dir)}")
        info(f"            {agy_cli_dir / 'settings.json'}")
    info("")

    # ---- reject unsafe paths before anything is written ----
    try:
        for cd in claude_dirs:
            check_install_paths(cd, vault_root)
        if args.with_antigravity:
            check_antigravity_paths(agy_config_dir, vault_root)
    except brain_settings_merge.UnsafePathError as exc:
        die(str(exc))

    # ---- shared install (venv, deps, warm-up, self-test — done once regardless of #claude dirs) ----
    info("Preparing brain-mcp")
    ensure_venv(1, 5)
    install_brain_mcp(2, 5)
    sanity_import(3, 5, vault_root)
    warm_embedder(4, 5, vault_root)
    tests_ok, tests_reason = run_tests(5, 5, args.skip_tests)

    # ---- per-claude-dir wiring ----
    results: list[dict] = []
    for cd in claude_dirs:
        results.append(install_one(cd, vault_root, args.with_mcp))
    agy = install_antigravity(agy_config_dir, agy_cli_dir, vault_root) if args.with_antigravity else None

    info("")
    if agy is not None and not agy["ok"]:
        info("✗ ANTIGRAVITY PLUGIN NOT FULLY INSTALLED")
        info(f"    plugin:   {agy['plugin_dir']}  ({'written' if agy['plugin_ok'] else 'NOT written'})")
        info(f"    settings: {agy['settings']}  (allow rules NOT merged)")
        info(f"    reason:   {agy['reason']}")
        info("   Without the allow rules Antigravity prompts for (or, headless, denies) every")
        info("   brain_* tool call. Fix the cause above and re-run with --with-antigravity.")
        info("")
    settings_failures = [r for r in results if not r["settings_ok"]]
    if settings_failures:
        info("✗ PARTIAL INSTALLATION — settings.json was NOT modified for:")
        for r in settings_failures:
            info(f"    {r['claude_dir']}")
            info(f"      reason: {r['settings_reason']}")
        info("")
        info("   These steps DID succeed for those dirs:")
        info("     - the venv and brain-mcp install")
        info("     - <config-dir>/CLAUDE.md")
        info("     - <config-dir>/skills/brain/SKILL.md")
        info(f"     - <config-dir>/{AGENT_LAUNCHER_NAME}")
        info("   These did NOT:")
        info("     - the SessionStart/Stop/PreCompact/... hook wiring (no preload, no")
        info("       checkpoints, no stop-gate)")
        info("     - the Bash(<brain cmd> <subcommand>:*) permission rules (proactive saves will prompt)")
        info("")
        info("   Repair the settings.json listed above and re-run this installer.")
        info("")

    if not tests_ok:
        info(f"✗ SELF-TEST FAILED ({tests_reason}) — the wiring above still installed.")
        info("")
        info("   The Brain will work, but this checkout is not behaving as its own tests")
        info("   expect, so trust it accordingly. Re-run the suite yourself with:")
        info(f"     cd {MCP_SERVER_DIR} && {VENV_PY} -m pytest")
        info("   Re-run this installer with --skip-tests to bypass this step.")
        info("")

    failures = [(r["claude_dir"], r["mcp_reason"]) for r in results if not r["mcp_ok"]]
    if not failures:
        if not settings_failures and (agy is None or agy["ok"]):
            info("✓ Brain installed." if tests_ok else "✓ Brain installed (self-test failed — see above).")
    else:
        info("✓ Brain files installed.")
        info("")
        info("✗ MCP SERVER NOT REGISTERED for these config dir(s) — brain_* tools will NOT appear in Claude Code:")
        for cd, reason in failures:
            info(f"    {cd}")
            info(f"      reason: {reason}")
        info("")
        info("   To fix, ensure Claude Code is installed and on PATH, then for each failed dir above run:")
        for cd, _ in failures:
            if _is_default_claude_dir(cd):
                info(f'     claude mcp add brain --scope user -e "BRAIN_VAULT={vault_root}" -- "{VENV_PY}" -m brain_mcp')
            elif IS_WINDOWS:
                info(f'     $env:CLAUDE_CONFIG_DIR = "{cd}"')
                info(f'     claude mcp add brain --scope user -e "BRAIN_VAULT={vault_root}" -- "{VENV_PY}" -m brain_mcp')
            else:
                info(f'     CLAUDE_CONFIG_DIR="{cd}" claude mcp add brain --scope user -e BRAIN_VAULT="{vault_root}" -- "{VENV_PY}" -m brain_mcp')

    info("")
    info("Next steps:")
    info("  1. Open a new Claude Code session in any project.")
    info("  2. The SessionStart hook should preload the brain context automatically.")
    if args.with_mcp:
        info("  3. The brain_* MCP tools should appear in your tool list.")
    else:
        info("  3. The model drives the Brain via the `brain` CLI (see the installed skill:")
        info("     <config-dir>/skills/brain/SKILL.md — try /brain list in a session).")
    info("  4. To register with LMStudio or another MCP client, point its MCP settings at:")
    info(f"       command: {VENV_PY}")
    info("       args:    -m brain_mcp")
    info(f"       env:     BRAIN_VAULT={vault_root}")
    if agy is not None and agy["ok"]:
        info("  5. Antigravity: open a new agy session; the brain_* tools come from the")
        info(f"     ai-brain plugin (server {brain_settings_merge.ANTIGRAVITY_SERVER_ID}).")

    # A refused settings.json means no hooks: the Brain will not preload, checkpoint,
    # or gate save-promises. Exit nonzero so a scripted install can't call that a win.
    # A failing self-test gets the same treatment for the same reason: the one thing
    # that must not happen to a red suite is that it passes unnoticed.
    if settings_failures:
        sys.exit(1)
    if not tests_ok:
        sys.exit(4)
    # --with-mcp asked for the brain_* tools; a dir that did not get them is a
    # failed request, not a success with a footnote (it exited 0 until 2026-10-01).
    if failures:
        sys.exit(5)
    # --with-antigravity asked for the plugin and its allow rules; either missing is
    # a failed request, the same contract --with-mcp has.
    if agy is not None and not agy["ok"]:
        sys.exit(6)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\naborted")
        sys.exit(130)
