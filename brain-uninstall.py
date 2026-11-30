#!/usr/bin/env python3
"""brain-uninstall — cross-platform uninstaller for the Ai-Brain wiring.

Reverses brain-setup.py (and the setup-{mac,linux,windows} shell scripts).
Stdlib only — no PyPI dependencies. Works on macOS, Windows, Linux.

Usage:
    python brain-uninstall.py                              # interactive
    python brain-uninstall.py --non-interactive --claude-dir DIR [--claude-dir DIR ...]

WHAT THIS TOUCHES
    - unregisters the 'brain' user-scope MCP server for each config dir
    - prunes Brain-owned entries from <config>/settings.json
    - removes <config>/CLAUDE.md ONLY if it carries our managed-by marker
      (hand-edited CLAUDE.md without the marker is left alone)
    - removes <config>/skills/brain/ ONLY if its SKILL.md carries the marker
      (leaves <config>/skills/ for other skills)
    - removes the generated launchers: <config>/brain-agent.py (every platform),
      <config>/brain-launch.cmd and the legacy <config>/brain.cmd (Windows) --
      each only when it says a Brain installer generated it
    - with --with-antigravity: removes the files brain-setup.py wrote into
      <antigravity config>/plugins/ai-brain/ ONLY if its .managed-by-ai-brain.json
      sidecar is there (and the directory once nothing else is left in it), and
      removes exactly the mcp(ai-brain_brain/...) allow rules setup adds to
      <antigravity cli>/settings.json
    - removes <repo>/mcp-server/.venv, unless a remaining install still uses it

WHAT THIS DOES NOT TOUCH
    - the vault (Brain/user, feedback, projects, sessions, activity.md, index)
    - the fastembed ONNX model cache (shared, harmless)
    - the repo itself
"""

from __future__ import annotations

import argparse
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path

REPO_DIR = Path(__file__).resolve().parent
HOOKS_DIR = REPO_DIR / "hooks"
MCP_SERVER_DIR = REPO_DIR / "mcp-server"
VENV_DIR = MCP_SERVER_DIR / ".venv"

# Same shared module the installers use. Install and uninstall MUST agree on which
# hook entries are Brain-owned: a narrower predicate here strands orphan hooks, a
# wider one deletes a third-party hook the user wrote. One predicate, one file.
sys.path.insert(0, str(REPO_DIR))
import brain_settings_merge  # noqa: E402  (must follow the REPO_DIR sys.path setup)

IS_WINDOWS = platform.system() == "Windows"
VENV_PY = VENV_DIR / ("Scripts/python.exe" if IS_WINDOWS else "bin/python")

# One marker, one predicate, shared with the installer: the installer backs up a
# file without it, this script refuses to delete one without it.
MARKER = brain_settings_merge.MANAGED_MARKER

# Every per-config-dir file the installer generates, past and present. `brain.cmd`
# is the retired model-facing wrapper; installs made before 2026-09-01 still have
# one, and until then no uninstaller removed it.
GENERATED_LAUNCHERS = ("brain-agent.py", "brain-launch.cmd", "brain.cmd")


# ---------- output helpers ----------

# Same cp1252 hazard as brain-setup.py: this script prints check marks and
# box-drawing rules, and a Windows console or pipe defaulting to cp1252 turns
# the first one into a UnicodeEncodeError mid-uninstall. Force UTF-8 where the
# stream allows it, degrade to replacement characters otherwise.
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


# ---------- discovery & prompts (same idioms as brain-setup.py) ----------

def discover_claude_dirs() -> list[Path]:
    home = Path.home()
    return sorted(p for p in home.glob(".claude*") if p.is_dir())


def clean_path(raw: str) -> str:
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


def prompt_claude_dirs(detected: list[Path]) -> list[Path]:
    if not detected:
        info("No ~/.claude* directories found. Nothing to uninstall from.")
        info("If you installed into a custom path, pass it with --claude-dir.")
        return []

    info("Detected Claude config dirs:")
    for i, d in enumerate(detected, 1):
        info(f"  {i}. {d}")
    info("Enter numbers separated by commas to uninstall from those dirs,")
    info("or type a custom path (or 'all' to uninstall from every detected dir).")
    raw = prompt("Choice", default="all")

    if raw.strip().lower() == "all":
        return detected

    chosen: list[Path] = []
    for token in raw.split(","):
        token = clean_path(token)
        if not token:
            continue
        if token.isdigit():
            idx = int(token) - 1
            if 0 <= idx < len(detected):
                chosen.append(detected[idx])
                continue
            warn(f"  out-of-range selection: {token}")
            continue
        p = Path(token).expanduser().resolve()
        if not p.exists():
            warn(f"  {p} does not exist — skipping")
            continue
        chosen.append(p)
    return chosen


# ---------- per-step logic ----------

def _is_default_claude_dir(claude_dir: Path) -> bool:
    default = Path.home() / ".claude"
    try:
        return claude_dir.resolve() == default.resolve()
    except (OSError, RuntimeError):
        return str(claude_dir).rstrip("\\/") == str(default).rstrip("\\/")


def unregister_mcp(claude_dir: Path) -> None:
    claude_bin = os.environ.get("CLAUDE_BIN", "claude")
    if not shutil.which(claude_bin):
        info(f"       [warn] '{claude_bin}' not on PATH — skipping MCP unregister.")
        info("         If brain is still registered, remove it manually later:")
        if _is_default_claude_dir(claude_dir):
            info(f"           {claude_bin} mcp remove brain --scope user")
        else:
            if IS_WINDOWS:
                info(f"           $env:CLAUDE_CONFIG_DIR = '{claude_dir}'")
                info(f"           {claude_bin} mcp remove brain --scope user")
            else:
                info(f"           CLAUDE_CONFIG_DIR={claude_dir} {claude_bin} mcp remove brain --scope user")
        return

    env = os.environ.copy()
    if _is_default_claude_dir(claude_dir):
        env.pop("CLAUDE_CONFIG_DIR", None)
    else:
        env["CLAUDE_CONFIG_DIR"] = str(claude_dir)

    res = subprocess.run(
        [claude_bin, "mcp", "remove", "brain", "--scope", "user"],
        env=env, capture_output=True, text=True, check=False,
    )
    if res.returncode == 0:
        info("       ✓ brain MCP server unregistered")
    else:
        info("       (brain was not registered; nothing to remove)")


def prune_settings_hooks(claude_dir: Path) -> None:
    """Remove Brain-owned hooks and the Brain allow-rule from settings.json.

    Third-party hooks registered for the same events are left untouched, including
    malformed ones we cannot interpret. An unparseable settings.json is left exactly
    as found — uninstalling is never a reason to destroy a config file.
    """
    settings_path = claude_dir / "settings.json"
    if not settings_path.exists():
        info("       (no settings.json — nothing to prune)")
        return
    try:
        report = brain_settings_merge.prune(settings_path, brain_hooks=str(HOOKS_DIR))
    except (brain_settings_merge.SettingsError, OSError) as exc:
        info(f"       (leaving settings.json alone: {exc})")
        return
    word = "entry" if report["removed"] == 1 else "entries"
    info(f"       ✓ removed {report['removed']} Brain-owned {word}")
    if report["auto_memory"]:
        info(f"       ✓ Claude Code auto memory setting {report['auto_memory']}")
    if report["backup"]:
        info(f"       backup of previous settings.json: {report['backup']}")


def remove_managed_claude_md(claude_dir: Path) -> None:
    claude_md = claude_dir / "CLAUDE.md"
    if not claude_md.exists():
        info("       (no CLAUDE.md to remove)")
        return
    if brain_settings_merge.has_managed_marker(claude_md):
        try:
            claude_md.unlink()
            info("       ✓ removed (marker present)")
        except OSError as e:
            info(f"       [warn] could not remove {claude_md}: {e}")
            return
        _restore_user_backup(claude_md)
    else:
        info("       [warn] CLAUDE.md has no managed-by marker — leaving it in place.")
        info(f"         (If you want it gone, delete it manually: {claude_md})")


def _restore_user_backup(path: Path) -> None:
    """Put back the user's own file that install backed up before replacing it."""
    backup = brain_settings_merge.newest_user_backup(path)
    if backup is None:
        return
    try:
        brain_settings_merge.atomic_write_bytes(path, backup.read_bytes())
    except OSError as e:
        info(f"       [warn] could not restore {path.name} from {backup.name}: {e}")
        return
    info(f"       ✓ restored your previous {path.name} from {backup.name} (backup kept)")


def remove_brain_skill(claude_dir: Path) -> None:
    """Remove the brain skill we installed, and only that.

    Install writes exactly one file here, SKILL.md. The old version rmtree'd the
    whole directory -- first unconditionally (a user's own skill named `brain` was
    fair game), then behind the marker check, which still took the user's backed-up
    SKILL.md and anything else they kept in the directory with it. Now only our
    SKILL.md goes, the user's backup is restored if there is one, and the directory
    is removed only if nothing else is left in it.
    """
    skill_dir = claude_dir / "skills" / "brain"
    if not skill_dir.exists():
        info("       (not present)")
        return
    skill_md = skill_dir / "SKILL.md"
    if not brain_settings_merge.has_managed_marker(skill_md):
        info("       [warn] skills/brain/SKILL.md has no managed-by marker — leaving it in place.")
        info(f"         (If you want it gone, delete it manually: {skill_dir})")
        return
    try:
        skill_md.unlink()
    except OSError as e:
        info(f"       [warn] could not remove {skill_md}: {e}")
        return
    _restore_user_backup(skill_md)
    if skill_md.exists():
        return  # the user's own skill is back; the directory is theirs
    try:
        skill_dir.rmdir()
    except OSError:
        info(f"       ✓ removed SKILL.md; left {skill_dir} in place (it holds other files)")
        return
    info("       ✓ removed")
    # If skills/ is now empty, tidy it up too. Don't error if it's not.
    skills_root = claude_dir / "skills"
    try:
        if skills_root.is_dir() and not any(skills_root.iterdir()):
            skills_root.rmdir()
    except OSError:
        pass


def remove_generated_launchers(claude_dir: Path) -> None:
    """Delete every launcher a Brain installer generated here, on any platform.

    Includes the legacy `brain.cmd`: it was the model-facing wrapper until the
    command-injection fix replaced it with `brain-agent.py`, and no uninstaller ever
    removed it. A file at one of these names that does not say it was generated is
    left alone and reported.
    """
    found = False
    for name in GENERATED_LAUNCHERS:
        path = claude_dir / name
        if not path.exists():
            continue
        found = True
        if not brain_settings_merge.is_generated_launcher(path):
            info(f"       [warn] {name} does not say it was generated by a Brain installer — leaving it.")
            continue
        try:
            path.unlink()
            info(f"       ✓ removed {name}")
        except OSError as e:
            info(f"       [warn] could not remove {path}: {e}")
    if not found:
        info("       (none present)")


def _candidate_config_dirs() -> list[Path]:
    """Every config dir that might share the venv: ~/.claude*, whatever setup recorded
    in .brain-installs.json (a config dir can be any path), and $CLAUDE_CONFIG_DIR.
    Checking only ~/.claude* deleted the venv out from under an install elsewhere."""
    seen: dict[str, Path] = {}
    env_dir = os.environ.get("CLAUDE_CONFIG_DIR")
    for cand in [*sorted(Path.home().glob(".claude*")),
                 *brain_settings_merge.recorded_installs(REPO_DIR),
                 *([Path(env_dir).expanduser()] if env_dir else [])]:
        try:
            key = str(cand.resolve())
        except OSError:
            key = str(cand)
        seen.setdefault(key, cand)
    return list(seen.values())


def default_antigravity_config_dir() -> Path:
    return Path.home() / ".gemini" / "config"


def default_antigravity_cli_dir() -> Path:
    return Path.home() / ".gemini" / "antigravity-cli"


def _candidate_plugin_dirs(extra: list[Path] = ()) -> list[Path]:
    """Antigravity plugin dirs that might run the venv: the default location, any
    setup recorded, and the one this run was pointed at."""
    seen: dict[str, Path] = {}
    for cand in [brain_settings_merge.antigravity_plugin_dir(default_antigravity_config_dir()),
                 *brain_settings_merge.recorded_installs(REPO_DIR, "antigravity_plugins"),
                 *extra]:
        try:
            key = str(cand.resolve())
        except OSError:
            key = str(cand)
        seen.setdefault(key, cand)
    return list(seen.values())


def _venv_still_referenced(uninstalled: list[Path], extra_plugin_dirs: list[Path] = ()) -> Path | None:
    """Return the first candidate config dir (not in `uninstalled`) whose settings.json,
    CLAUDE.md, skill or brain-launch.cmd still references the venv directory. The
    venv is shared across config dirs — we must not remove it out from under a
    sibling install. Both slash directions: the rendered token is forward-slashed.
    An Antigravity plugin dir counts too: its mcp_config.json runs the venv python.
    """
    venv_variants = {str(VENV_DIR), str(VENV_DIR).replace("\\", "/")}
    uninstalled_resolved = {p.resolve() for p in uninstalled}
    candidates = [(c, ("settings.json", "CLAUDE.md", "skills/brain/SKILL.md", "brain-launch.cmd"))
                  for c in _candidate_config_dirs()]
    candidates += [(p, ("mcp_config.json", "hooks.json", "brain-launch.cmd"))
                   for p in _candidate_plugin_dirs(list(extra_plugin_dirs))]
    for cand, names in candidates:
        if not cand.is_dir():
            continue
        try:
            if cand.resolve() in uninstalled_resolved:
                continue
        except OSError:
            pass
        for probe in (cand / n for n in names):
            if not probe.exists():
                continue
            try:
                text = probe.read_text(encoding="utf-8", errors="replace")
                if any(v in text for v in venv_variants):
                    return cand
            except OSError:
                continue
    return None


def remove_venv(uninstalled: list[Path], extra_plugin_dirs: list[Path] = ()) -> None:
    if not VENV_DIR.exists():
        info(f"       (not present at {VENV_DIR})")
        return
    still_used = _venv_still_referenced(uninstalled, extra_plugin_dirs)
    if still_used is not None:
        info(f"       (still referenced by {still_used} — leaving in place)")
        info(f"       Re-run with --claude-dir {still_used} to remove it too.")
        return
    try:
        shutil.rmtree(VENV_DIR)
    except OSError as e:
        info(f"       [warn] could not fully remove {VENV_DIR}: {e}")
    # Report what is true on disk: on Windows a running MCP server or a brain.exe
    # another session launched keeps files locked, and rmtree stops part-way.
    if VENV_DIR.exists():
        info(f"       [warn] {VENV_DIR} is still present — close anything using it and remove it by hand.")
        return
    info(f"       ✓ removed {VENV_DIR}")


def remove_antigravity_plugin(plugin_dir: Path) -> bool:
    """Remove the ai-brain plugin files setup wrote. True when nothing of ours is left."""
    report = brain_settings_merge.remove_antigravity_plugin(plugin_dir)
    status = report["status"]
    if status == "absent":
        info("       (not present)")
        return True
    if status == "unmarked":
        info(f"       [warn] {plugin_dir} has no {brain_settings_merge.ANTIGRAVITY_SIDECAR} — "
             f"not a plugin brain-setup.py wrote; leaving it in place.")
        return False
    if status == "removed":
        info(f"       ✓ removed {plugin_dir}")
    else:
        info(f"       ✓ removed {len(report['removed'])} file(s); left {plugin_dir} in place, "
             f"it holds files that are not ours: {', '.join(report['left'])}")
    return True


def prune_antigravity_settings(cli_dir: Path) -> None:
    """Remove exactly the allow rules setup adds; an unparseable file is left as found."""
    settings_path = cli_dir / "settings.json"
    if not settings_path.exists():
        info("       (no settings.json — nothing to prune)")
        return
    try:
        report = brain_settings_merge.prune_antigravity_settings(settings_path)
    except (brain_settings_merge.SettingsError, OSError) as exc:
        info(f"       (leaving settings.json alone: {exc})")
        return
    word = "rule" if report["removed"] == 1 else "rules"
    info(f"       ✓ removed {report['removed']} Brain allow {word}")
    if report["backup"]:
        info(f"       backup of previous settings.json: {report['backup']}")


def uninstall_antigravity(config_dir: Path, cli_dir: Path) -> Path:
    """Reverse `brain-setup.py --with-antigravity`. Returns the plugin dir it handled."""
    plugin_dir = brain_settings_merge.antigravity_plugin_dir(config_dir)
    info("")
    info(f"━━━ uninstalling the Antigravity plugin from {plugin_dir} ━━━")
    step(1, 2, f"removing {plugin_dir}")
    if remove_antigravity_plugin(plugin_dir):
        brain_settings_merge.forget_installs(REPO_DIR, [plugin_dir], key="antigravity_plugins")
    step(2, 2, f"pruning Brain allow rules from {cli_dir / 'settings.json'}")
    prune_antigravity_settings(cli_dir)
    return plugin_dir


# ---------- orchestration ----------

def uninstall_one(claude_dir: Path) -> None:
    info("")
    info(f"━━━ uninstalling from {claude_dir} ━━━")
    total = 5
    step(1, total, "unregistering brain MCP server (user scope)")
    unregister_mcp(claude_dir)

    step(2, total, f"pruning Brain hooks from {claude_dir}/settings.json")
    prune_settings_hooks(claude_dir)

    step(3, total, f"checking {claude_dir}/CLAUDE.md")
    remove_managed_claude_md(claude_dir)

    step(4, total, f"removing {claude_dir}/skills/brain")
    remove_brain_skill(claude_dir)

    step(5, total, f"removing generated launchers from {claude_dir}")
    remove_generated_launchers(claude_dir)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Remove the Ai-Brain wiring from one or more Claude Code config dirs.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  python brain-uninstall.py\n"
            "  python brain-uninstall.py --claude-dir ~/.claude-personal\n"
            "  python brain-uninstall.py --non-interactive --claude-dir ~/.claude-personal --claude-dir ~/.claude-work\n"
        ),
    )
    parser.add_argument("--claude-dir", action="append", default=[],
                        help="Claude config dir to uninstall from. May be repeated.")
    parser.add_argument("--non-interactive", action="store_true",
                        help="fail rather than prompt for missing values; for scripted use.")
    parser.add_argument("--with-antigravity", action="store_true",
                        help="also remove the ai-brain Antigravity plugin and its allow rules. "
                             "With --non-interactive, --claude-dir becomes optional.")
    parser.add_argument("--antigravity-config-dir",
                        help="Antigravity customization root (default ~/.gemini/config).")
    parser.add_argument("--antigravity-cli-dir",
                        help="Antigravity CLI dir holding settings.json (default ~/.gemini/antigravity-cli).")
    args = parser.parse_args()
    if (args.antigravity_config_dir or args.antigravity_cli_dir) and not args.with_antigravity:
        die("--antigravity-config-dir and --antigravity-cli-dir need --with-antigravity")
    agy_config_dir = (Path(clean_path(args.antigravity_config_dir)).expanduser().resolve()
                      if args.antigravity_config_dir else default_antigravity_config_dir())
    agy_cli_dir = (Path(clean_path(args.antigravity_cli_dir)).expanduser().resolve()
                   if args.antigravity_cli_dir else default_antigravity_cli_dir())

    info("Brain uninstall")
    info(f"  repo: {REPO_DIR}")

    if args.claude_dir:
        claude_dirs = []
        for d in args.claude_dir:
            p = Path(clean_path(d)).expanduser().resolve()
            if not p.exists():
                warn(f"{p} does not exist — skipping")
                continue
            claude_dirs.append(p)
    elif args.non_interactive and args.with_antigravity:
        claude_dirs = []  # an Antigravity-only uninstall
    elif args.non_interactive:
        die("--claude-dir is required in non-interactive mode")
    else:
        claude_dirs = prompt_claude_dirs(discover_claude_dirs())

    if not claude_dirs and not args.with_antigravity:
        info("")
        info("Nothing to do for any config dir. Removing shared venv only.")
    elif claude_dirs:
        info("  targets: " + ", ".join(str(c) for c in claude_dirs))

    for cd in claude_dirs:
        uninstall_one(cd)
    brain_settings_merge.forget_installs(REPO_DIR, claude_dirs)
    if args.with_antigravity:
        uninstall_antigravity(agy_config_dir, agy_cli_dir)

    # Final shared step — venv lives in the repo, not per-config-dir, so it's
    # removed once after all config dirs are processed.
    info("")
    info("━━━ shared cleanup ━━━")
    total = 1
    step(1, total, "removing mcp-server/.venv")
    # The plugin dir this run was pointed at is probed too (an override location is
    # not otherwise a candidate); if its removal was refused it still runs the venv.
    remove_venv(claude_dirs, extra_plugin_dirs=[brain_settings_merge.antigravity_plugin_dir(agy_config_dir)])

    info("")
    info("✓ Brain uninstalled.")
    info("")
    info("Not touched (by design):")
    info("  - your vault (Brain/user, feedback, projects, sessions, activity.md, index)")
    info("  - the fastembed ONNX model cache (shared, harmless)")
    info("  - this repo")
    info("")
    info("To reinstall later: python brain-setup.py")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\naborted")
        sys.exit(130)
