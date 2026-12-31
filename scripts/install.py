#!/usr/bin/env python3
"""Cross-platform installer for the agy-bili Antigravity plugin."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(errors="replace")
        sys.stderr.reconfigure(errors="replace")
    except Exception:
        pass

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_PLUGIN_DIR = Path.home() / ".gemini" / "config" / "plugins" / "agy-bili"
COPY_ITEMS = [
    "plugin.json",
    "README.md",
    "LICENSE",
    "pyproject.toml",
    "assets",
    "skills",
    "rules",
    "sidecars",
    "scripts",
    "src",
]


def _venv_python(venv_dir: Path) -> Path:
    if os.name == "nt":
        return venv_dir / "Scripts" / "python.exe"
    return venv_dir / "bin" / "python"


def _write_mcp_config(plugin_dir: Path, python_exe: Path) -> None:
    config = {
        "mcpServers": {
            "agy-bili": {
                "command": str(python_exe),
                "args": ["-m", "agy_bili.mcp_server"],
            }
        }
    }
    (plugin_dir / "mcp_config.json").write_text(
        json.dumps(config, indent=2) + "\n", encoding="utf-8"
    )


def _patch_sidecar_config(plugin_dir: Path, python_exe: Path) -> None:
    sc_path = plugin_dir / "sidecars" / "bili_pane" / "sidecar.json"
    if not sc_path.is_file():
        return
    cfg = json.loads(sc_path.read_text(encoding="utf-8"))
    cfg["command"] = str(python_exe)
    sc_path.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def install(
    target_dir: Path,
    *,
    python_exe: Path | None = None,
    reuse_repo_venv: bool = False,
) -> int:
    if sys.version_info < (3, 10):  # noqa: UP036
        print("Error: agy-bili requires Python 3.10+.", file=sys.stderr)
        return 1
    target_dir.parent.mkdir(parents=True, exist_ok=True)
    target_dir.mkdir(parents=True, exist_ok=True)

    # Copy in-place with dirs_exist_ok=True so running Windows Sidecar processes holding
    # a directory handle on sidecars/bili_pane do not trigger WinError 32 and leave a partial install.
    for item in COPY_ITEMS:
        src = REPO_ROOT / item
        dst = target_dir / item
        if src.is_dir():
            shutil.copytree(
                src,
                dst,
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
                dirs_exist_ok=True,
            )
        elif src.is_file():
            shutil.copy2(src, dst)

    if reuse_repo_venv and _venv_python(REPO_ROOT / ".venv").is_file():
        chosen_py = _venv_python(REPO_ROOT / ".venv")
        subprocess.run(
            [str(chosen_py), "-m", "pip", "install", "-e", str(REPO_ROOT), "--no-deps", "-q"],
            check=True,
        )
    else:
        venv_dir = target_dir / ".venv"
        base_py = str(python_exe) if python_exe else sys.executable
        if not _venv_python(venv_dir).is_file():
            print(f"Creating isolated venv in {venv_dir} ...")
            subprocess.run([base_py, "-m", "venv", str(venv_dir)], check=True)
        chosen_py = _venv_python(venv_dir)
        print("Installing agy-bili dependencies into plugin venv ...")
        subprocess.run([str(chosen_py), "-m", "pip", "install", "-q", str(target_dir)], check=True)

    _write_mcp_config(target_dir, chosen_py)
    _patch_sidecar_config(target_dir, chosen_py)
    (target_dir / ".agy-bili-installed").write_text("agy-bili\n", encoding="utf-8")
    print(f"Installed agy-bili plugin to {target_dir}")
    print(f"MCP Python command: {chosen_py}")

    agy_bin = shutil.which("agy")
    if agy_bin:
        val = subprocess.run(
            [agy_bin, "plugin", "validate", str(target_dir)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if val.stdout:
            print(val.stdout.strip())
        if val.returncode != 0:
            if val.stderr:
                print(val.stderr.strip(), file=sys.stderr)
            return val.returncode
        en = subprocess.run(
            [agy_bin, "plugin", "enable", "agy-bili"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if en.returncode == 0:
            print("Enabled plugin 'agy-bili' via agy CLI.")
    return 0


def doctor(target_dir: Path) -> int:
    mcp_cfg_path = target_dir / "mcp_config.json"
    if not mcp_cfg_path.is_file():
        print(f"agy-bili is not installed at {target_dir}", file=sys.stderr)
        return 1
    cfg = json.loads(mcp_cfg_path.read_text(encoding="utf-8"))
    py_cmd = cfg["mcpServers"]["agy-bili"]["command"]
    proc = subprocess.run([py_cmd, "-m", "agy_bili.cli", "doctor"], text=True)
    return proc.returncode


def _is_reparse_link(path: Path) -> bool:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False
    if stat.S_ISLNK(getattr(st, "st_mode", 0)):
        return True
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    file_attrs = getattr(st, "st_file_attributes", 0)
    if reparse_flag and (file_attrs & reparse_flag):
        return True
    if path.is_symlink():
        return True
    is_junction = getattr(path, "is_junction", None)
    return bool(callable(is_junction) and is_junction())


def _check_path_components_no_links(target_dir: Path) -> str | None:
    abs_target = target_dir if target_dir.is_absolute() else (Path.cwd() / target_dir)
    parts = abs_target.parts
    if not parts:
        return None
    cur = Path(parts[0])
    if _is_reparse_link(cur):
        return f"path component is a symlink or reparse point: {cur}"
    for idx, part in enumerate(parts[1:], start=1):
        cur = cur / part
        if _is_reparse_link(cur):
            return f"path component is a symlink or reparse point: {cur}"
        if idx < len(parts) - 1:
            try:
                st = os.lstat(cur)
            except FileNotFoundError:
                continue
            if not stat.S_ISDIR(getattr(st, "st_mode", stat.S_IFDIR)):
                return f"path component is not a directory: {cur}"
    return None


def _has_install_marker(target_dir: Path) -> bool:
    marker = target_dir / ".agy-bili-installed"
    if _is_reparse_link(marker) or not marker.is_file():
        return False
    try:
        return marker.read_text(encoding="utf-8").strip() == "agy-bili"
    except ValueError:
        return False


def _has_installed_mcp_config(target_dir: Path) -> bool:
    mcp_cfg = target_dir / "mcp_config.json"
    if _is_reparse_link(mcp_cfg) or not mcp_cfg.is_file():
        return False
    try:
        cfg = json.loads(mcp_cfg.read_text(encoding="utf-8"))
    except ValueError:
        return False
    if not isinstance(cfg, dict):
        return False
    servers = cfg.get("mcpServers")
    if not isinstance(servers, dict):
        return False
    entry = servers.get("agy-bili")
    if not isinstance(entry, dict):
        return False
    return entry.get("args") == ["-m", "agy_bili.mcp_server"]


def _is_source_worktree(target_dir: Path) -> bool:
    git_entry = target_dir / ".git"
    if _is_reparse_link(git_entry) or git_entry.exists():
        return True
    if (
        (target_dir / "tests").is_dir()
        or (target_dir / ".github").is_dir()
        or (target_dir / "install.ps1").is_file()
        or (target_dir / "install.sh").is_file()
    ):
        return True
    has_source_layout = (
        (target_dir / "pyproject.toml").is_file() and (target_dir / "src" / "agy_bili").is_dir()
    )
    if has_source_layout and not (
        _has_install_marker(target_dir) or _has_installed_mcp_config(target_dir)
    ):
        return True
    return False


def _validate_uninstall_target(target_dir: Path) -> str | None:
    comp_err = _check_path_components_no_links(target_dir)
    if comp_err is not None:
        return comp_err
    if not target_dir.is_dir():
        return "target is not a directory"

    marker = target_dir / ".agy-bili-installed"
    if _is_reparse_link(marker):
        return "install marker (.agy-bili-installed) is a symlink or reparse point"

    resolved = target_dir.resolve()
    if resolved == resolved.parent:
        return "refusing to remove filesystem root"

    home_resolved = Path.home().resolve()
    if resolved == home_resolved or resolved in home_resolved.parents:
        return "refusing to remove user home directory or its ancestor"

    cwd_resolved = Path.cwd().resolve()
    if resolved == cwd_resolved or resolved in cwd_resolved.parents:
        return "refusing to remove current working directory or its ancestor"

    repo_resolved = REPO_ROOT.resolve()
    if _is_source_worktree(repo_resolved) and (
        resolved == repo_resolved or resolved in repo_resolved.parents
    ):
        return "refusing to remove agy-bili source repository"

    if _is_source_worktree(resolved):
        return "target appears to be a source worktree rather than an installed plugin"

    manifest = target_dir / "plugin.json"
    if _is_reparse_link(manifest) or not manifest.is_file():
        return "missing valid agy-bili plugin.json (name == 'agy-bili')"
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
    except ValueError:
        return "unreadable or invalid plugin.json"
    if not isinstance(data, dict) or data.get("name") != "agy-bili":
        return "plugin.json does not declare name == 'agy-bili'"
    return None


def _is_agy_bili_plugin_dir(target_dir: Path) -> bool:
    try:
        return _validate_uninstall_target(target_dir) is None
    except OSError:
        return False


def uninstall(target_dir: Path) -> int:
    try:
        comp_err = _check_path_components_no_links(target_dir)
        if comp_err is not None:
            print(f"Refusing to remove {target_dir}: {comp_err}.", file=sys.stderr)
            return 1
        exists = target_dir.exists()
    except OSError as exc:
        print(f"Cannot inspect {target_dir}: {exc}", file=sys.stderr)
        return 1
    if not exists:
        print(f"Nothing to remove at {target_dir}")
        return 0
    try:
        reason = _validate_uninstall_target(target_dir)
    except OSError as exc:
        print(f"Cannot validate {target_dir}: {exc}", file=sys.stderr)
        return 1
    if reason is not None:
        print(f"Refusing to remove {target_dir}: {reason}.", file=sys.stderr)
        return 1
    try:
        shutil.rmtree(target_dir)
    except OSError as exc:
        print(f"Failed to remove {target_dir}: {exc}", file=sys.stderr)
        return 1
    print(f"Removed {target_dir}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Install or manage the agy-bili Antigravity plugin.")
    parser.add_argument("action", choices=["install", "doctor", "uninstall"], default="install", nargs="?")
    parser.add_argument("--target", type=Path, default=DEFAULT_PLUGIN_DIR)
    parser.add_argument("--python", type=Path, default=None)
    parser.add_argument("--reuse-repo-venv", action="store_true")
    args = parser.parse_args()

    if args.action == "install":
        return install(args.target, python_exe=args.python, reuse_repo_venv=args.reuse_repo_venv)
    if args.action == "doctor":
        return doctor(args.target)
    return uninstall(args.target)


if __name__ == "__main__":
    raise SystemExit(main())
