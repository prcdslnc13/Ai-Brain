"""Installer hardening: backup file modes (S3) and shell-unsafe install paths (S5).

S3: `settings.json` can hold API keys, and its `.brain-backup-*` copies were written
with the umask default (0o644). Every backup now goes through one writer.
S5: install paths are substituted into double-quoted shell command strings. A path
with `$`, a backtick or `"` (and `\\` on POSIX) is rejected up front rather than
escaped, because the command token must stay two plain quoted paths.
"""

from __future__ import annotations

import ast
import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from conftest import load_repo_script

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ["brain_settings_merge.py", "brain-setup.py", "brain-uninstall.py"]
TEMPLATES = [REPO_ROOT / "templates" / "settings.hooks.json",
             REPO_ROOT / "templates" / "settings.hooks.win.json"]
# Every JSON template an installer substitutes paths into, including the Antigravity
# plugin's: they share `render_json_template`, and so this invariant.
TEMPLATES += sorted((REPO_ROOT / "templates" / "antigravity").glob("*.json"))

posix_only = pytest.mark.skipif(os.name == "nt", reason="POSIX file modes and sh")


def _merge():
    spec = importlib.util.spec_from_file_location(
        "brain_settings_merge_sec", REPO_ROOT / "brain_settings_merge.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


sm = _merge()


def _mode(p: Path) -> int:
    return p.stat().st_mode & 0o777


@pytest.fixture
def umask022():
    old = os.umask(0o022)
    yield
    os.umask(old)


# ------------------------------------------------------------------ S3 --

@posix_only
def test_settings_backup_is_owner_only(tmp_path, umask022):
    path = tmp_path / "settings.json"
    path.write_text('{"env": {"KEY": "secret"}}\n', encoding="utf-8")
    os.chmod(path, 0o600)
    wrote, backup = sm.save_settings(path, {"env": {"KEY": "secret"}, "x": 1})
    assert wrote and backup is not None
    assert _mode(backup) == 0o600
    assert _mode(path) == 0o600


@posix_only
def test_managed_text_backup_is_owner_only(tmp_path, umask022):
    path = tmp_path / "CLAUDE.md"
    path.write_text("hand written\n", encoding="utf-8")  # 0o644 under umask 022
    assert _mode(path) == 0o644
    backup = sm.write_managed_text(path, f"# {sm.MANAGED_MARKER}\nnew\n")
    assert backup is not None and backup.read_text(encoding="utf-8") == "hand written\n"
    assert _mode(backup) == 0o600


@posix_only
def test_install_tightens_existing_backups(tmp_path, umask022):
    names = ["settings.json.brain-backup-20260101-101010",
             "CLAUDE.md.brain-backup-20260101-101010-2"]
    for n in names:
        (tmp_path / n).write_text("x", encoding="utf-8")
    other = tmp_path / "notes.brain-backup-latest"      # not our naming
    other.write_text("x", encoding="utf-8")
    real = tmp_path / "real"
    real.write_text("x", encoding="utf-8")
    (tmp_path / "a.brain-backup-20260101-101010").symlink_to(real)
    sub = tmp_path / "sub"
    sub.mkdir()
    (sub / "deep.brain-backup-20260101-101010").write_text("x", encoding="utf-8")

    changed = sm.tighten_backups(tmp_path, tmp_path / "missing")
    assert sorted(p.name for p in changed) == sorted(names)
    assert all(_mode(tmp_path / n) == 0o600 for n in names)
    assert _mode(other) == 0o644
    assert _mode(real) == 0o644                          # symlink target untouched
    assert _mode(sub / "deep.brain-backup-20260101-101010") == 0o644
    assert sm.tighten_backups(tmp_path) == []            # idempotent


def _tree(path: Path) -> ast.AST:
    return ast.parse(path.read_text(encoding="utf-8"))


def _enclosing_functions(tree: ast.AST):
    """Yield (function name or None, node) for every node."""
    def visit(node, fn):
        yield fn, node
        for child in ast.iter_child_nodes(node):
            nfn = child.name if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) else fn
            yield from visit(child, nfn)
    yield from visit(tree, None)


def test_only_one_function_writes_backups():
    """No third backup site: the name constructor is used by `write_backup` alone,
    and nothing that mentions a backup writes a file anywhere else."""
    offenders = []
    for script in SCRIPTS:
        src = (REPO_ROOT / script).read_text(encoding="utf-8")
        for fn, node in _enclosing_functions(ast.parse(src)):
            if isinstance(node, (ast.Name, ast.Attribute)):
                ident = node.id if isinstance(node, ast.Name) else node.attr
                if ident == "backup_path_for" and fn not in ("write_backup", "backup_path_for"):
                    offenders.append(f"{script}:{node.lineno} references backup_path_for in {fn}")
            if isinstance(node, ast.Call) and isinstance(node.func, (ast.Attribute, ast.Name)):
                name = node.func.attr if isinstance(node.func, ast.Attribute) else node.func.id
                is_open_w = (name == "open" and any(
                    isinstance(a, ast.Constant) and isinstance(a.value, str) and re.search(r"[wax]", a.value)
                    for a in list(node.args[1:2]) + [k.value for k in node.keywords if k.arg == "mode"]))
                if name in ("write_bytes", "write_text", "copy", "copy2", "copyfile") or is_open_w:
                    text = ast.unparse(node)
                    if "backup" in text.lower() and fn != "write_backup":
                        offenders.append(f"{script}:{node.lineno} writes a backup in {fn}: {text}")
    assert not offenders, "backups must go through brain_settings_merge.write_backup:\n" + "\n".join(offenders)


# ------------------------------------------------------------------ S5 --

BAD_NAMES = ["a$VAR", "a$(touch x)", "a`touch x`", 'a"b', "a\nb"]
BAD_POSIX_ONLY = ["a\\b"]


def _bad(tmp_path, name):
    return tmp_path / name


@pytest.mark.parametrize("name", BAD_NAMES + (BAD_POSIX_ONLY if os.name != "nt" else []))
def test_validator_rejects_unsafe_posix_paths(name):
    with pytest.raises(sm.UnsafePathError) as ei:
        sm.validate_command_path("/home/u/" + name, "vault path", windows=False)
    assert "vault path" in str(ei.value) and "/home/u/" in str(ei.value)


def test_validator_windows_rules():
    sm.validate_command_path("C:\\Users\\x y\\v", windows=True)       # backslash fine
    for bad in ("C:\\a!b", "C:\\a$b", "C:\\a`b", 'C:\\a"b', "C:\\a\tb"):
        with pytest.raises(sm.UnsafePathError):
            sm.validate_command_path(bad, windows=True)
    sm.validate_command_path("/a!b", windows=False)                    # `!` only matters on Windows


@pytest.mark.parametrize("path", ["/Users/jo é/My Vault (x)", "/v/a&b", "/v/it's", "/v/日本語"])
def test_validator_accepts_ordinary_paths(path):
    sm.validate_command_path(path, windows=False)


HOOK_KWARG = {"__BRAIN_PYTHON__": "brain_python", "__BRAIN_HOOKS__": "brain_hooks",
              "__BRAIN_VAULT__": "brain_vault", "__BRAIN_LAUNCH__": "brain_launch"}


def _placeholders():
    found = set()
    for t in TEMPLATES:
        found |= set(re.findall(r"__BRAIN_[A-Z_]+__", t.read_text(encoding="utf-8")))
    return found


def test_every_hook_template_placeholder_is_validated_before_substitution():
    """Adding a placeholder to a hook template without validating it fails here."""
    placeholders = _placeholders()
    unknown = placeholders - set(HOOK_KWARG)
    assert not unknown, (f"new placeholder(s) {sorted(unknown)} in the hook templates: give "
                         f"render_hooks_template a validated parameter and list it in HOOK_KWARG")
    safe = {kw: "/ok/path" for kw in HOOK_KWARG.values()}
    for ph in sorted(placeholders):
        for template in (t for t in TEMPLATES if ph in t.read_text(encoding="utf-8")):
            text = template.read_text(encoding="utf-8")
            for evil in ("/x/$(touch y)", "/x/`id`", '/x/a"b'):
                with pytest.raises(sm.UnsafePathError):
                    sm.render_json_template(text, **{**safe, HOOK_KWARG[ph]: evil})


def test_the_security_invariant_covers_the_antigravity_templates():
    names = {t.name for t in TEMPLATES}
    assert {"hooks.json", "hooks.win.json", "mcp_config.json"} <= names


def test_render_substitutes_only_through_validated_values():
    src = (REPO_ROOT / "brain_settings_merge.py").read_text(encoding="utf-8")
    fns = {n.name: n for n in ast.walk(ast.parse(src)) if isinstance(n, ast.FunctionDef)}
    assert "validate_command_path" in ast.unparse(fns["render_json_template"])
    # every renderer substitutes through it, never on its own
    for name in ("render_hooks_template", "render_antigravity_plugin"):
        body = ast.unparse(fns[name])
        assert "render_json_template" in body and ".replace(" not in body, name


@pytest.fixture
def setup_mod(tmp_path):
    m = load_repo_script("brain-setup.py")
    m.VENV_PY = tmp_path / "venv" / "bin" / "python"
    m.HOOKS_DIR = tmp_path / "hooks"
    return m


@pytest.mark.skipif(os.name == "nt", reason="POSIX names")
@pytest.mark.parametrize("name", ["a$VAR", "a$(touch x)", "a`touch x`", 'a"b', "a\\b"])
def test_every_entry_point_rejects_bad_paths(setup_mod, tmp_path, name):
    m = setup_mod
    Unsafe = m.brain_settings_merge.UnsafePathError
    good_cfg, good_vault = tmp_path / "cfg", tmp_path / "vault"
    bad = tmp_path / name
    for cfg, vault in ((bad, good_vault), (good_cfg, bad)):
        with pytest.raises(Unsafe):
            m.check_install_paths(cfg, vault)
        with pytest.raises(Unsafe):
            m.brain_cmd_token(cfg, vault)
        with pytest.raises(Unsafe):
            m.write_windows_launch_cmd(cfg, vault, encoding="utf-8")
        ok, reason = m.merge_settings_json(cfg, vault, '"p" "l"')
        assert not ok and "unsafe" in reason
    for evil in (m.VENV_PY.with_name(name), ):
        m.VENV_PY = evil
        with pytest.raises(Unsafe):
            m.brain_cmd_token(good_cfg, good_vault)
    # nothing was written for the rejected installs
    assert not (bad / "brain-agent.py").exists()
    assert not (good_cfg / "brain-agent.py").exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX names")
def test_noninteractive_setup_fails_cleanly_before_writing(tmp_path):
    vault = tmp_path / "v$(touch pwned)"
    vault.mkdir()
    cfg = tmp_path / "cfg"
    proc = subprocess.run(
        [sys.executable, str(REPO_ROOT / "brain-setup.py"), "--non-interactive",
         "--vault", str(vault), "--claude-dir", str(cfg)],
        capture_output=True, text=True, timeout=60)
    assert proc.returncode != 0
    assert "Traceback" not in proc.stderr
    assert "unsafe" in proc.stderr and "$(touch pwned)" in proc.stderr
    assert not (cfg / "CLAUDE.md").exists() and not (cfg / "settings.json").exists()
    assert not (tmp_path / "pwned").exists()


@pytest.mark.skipif(os.name == "nt", reason="sh")
def test_rendered_hook_command_delivers_the_path_intact(tmp_path):
    vault = tmp_path / "My Vault é (x) & it's"
    vault.mkdir()
    py = "/bin/echo"                    # harmless payload stands in for the interpreter
    text = (REPO_ROOT / "templates" / "settings.hooks.json").read_text(encoding="utf-8")
    block = sm.render_hooks_template(text, brain_python=py, brain_hooks="/h", brain_vault=str(vault))
    cmd = block["SessionStart"][0]["hooks"][0]["command"]
    assert cmd.startswith(f'BRAIN_VAULT="{vault}" ')
    probe = cmd.split(' "/bin/echo"')[0] + ' sh -c \'printf %s "$BRAIN_VAULT"\''
    out = subprocess.run(["sh", "-c", probe], capture_output=True, text=True, check=True).stdout
    assert out == str(vault)


def test_uninstall_never_calls_the_validator():
    src = (REPO_ROOT / "brain-uninstall.py").read_text(encoding="utf-8")
    for name in ("validate_command_path", "check_install_paths", "render_hooks_template", "brain_cmd_token"):
        assert name not in src
