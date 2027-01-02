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


def _pip_env(base_env: dict[str, str] | None = None) -> dict[str, str]:
    """Strip SOCKS proxy env vars so pip inside a fresh venv (without PySocks) won't fail."""
    env = dict(os.environ if base_env is None else base_env)
    for key in list(env.keys()):
        if key.lower() in {"http_proxy", "https_proxy", "all_proxy"}:
            if env[key].strip().lower().startswith("socks"):
                env.pop(key, None)
    return env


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
            env=_pip_env(),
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
        subprocess.run(
            [str(chosen_py), "-m", "pip", "install", "--prefer-binary", "--disable-pip-version-check", "-q", str(target_dir)],
            env=_pip_env(),
            check=True,
        )
        try:
            pver = json.loads((target_dir / "plugin.json").read_text(encoding="utf-8")).get("version", "unknown")
            (venv_dir / ".agy_bili_ready").write_text(f"{pver}\n", encoding="utf-8")
        except Exception:
            pass

    _write_mcp_config(target_dir, chosen_py)
    _patch_sidecar_config(target_dir, chosen_py)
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


def _checked_lstat(path: Path) -> os.stat_result | None:
    """Only a missing path is benign. Check junctions even on Python 3.10/3.11."""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return None
    attrs = getattr(info, "st_file_attributes", 0)
    if stat.S_ISLNK(info.st_mode) or attrs & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError(f"symlink or reparse point: {path}")
    return info


def uninstall(target_dir: Path) -> int:
    try:
        # Walk the original components, including the anchor, before following any links.
        target = target_dir.absolute()
        for part in (*reversed(target.parents), target):
            info = _checked_lstat(part)
            if info is None:
                print(f"Nothing to remove at {target_dir}")
                return 0
            if not stat.S_ISDIR(info.st_mode):
                raise NotADirectoryError(str(part))

        resolved = target.resolve(strict=True)
        if (
            resolved == resolved.parent
            or Path.home().resolve().is_relative_to(resolved)
            or Path.cwd().resolve().is_relative_to(resolved)
            or resolved in REPO_ROOT.parents
        ):
            raise ValueError("protected directory")

        # The installer copies src and pyproject.toml, but not these checkout-only entries.
        for name in (".git", ".github", "tests", "install.ps1", "install.sh"):
            if _checked_lstat(resolved / name) is not None:
                raise ValueError("source worktree")

        marker = _checked_lstat(resolved / ".agy-bili-installed")
        if marker is not None and not stat.S_ISREG(marker.st_mode):
            raise ValueError("invalid install marker")
        # Minimal snapshots also ship mcp_config.json, but install() rewrites its args.
        if marker is None and (
            resolved == REPO_ROOT
            or (_checked_lstat(resolved / "pyproject.toml") and _checked_lstat(resolved / "src"))
        ):
            config = resolved / "mcp_config.json"
            info = _checked_lstat(config)
            if info is None or not stat.S_ISREG(info.st_mode):
                raise ValueError("unmarked source tree")
            data = json.loads(config.read_text(encoding="utf-8"))
            try:
                args = data["mcpServers"]["agy-bili"]["args"]
            except (KeyError, TypeError):
                args = None
            if args != ["-m", "agy_bili.mcp_server"]:
                raise ValueError("unmarked source tree")

        manifest = resolved / "plugin.json"
        info = _checked_lstat(manifest)
        if info is None or not stat.S_ISREG(info.st_mode):
            raise ValueError("missing regular plugin.json")
        meta = json.loads(manifest.read_text(encoding="utf-8"))
        if not isinstance(meta, dict) or meta.get("name") != "agy-bili":
            raise ValueError("invalid agy-bili plugin.json manifest")
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"Refusing to delete {target_dir}: {exc}", file=sys.stderr)
        return 1
    shutil.rmtree(resolved)
    print(f"Removed {resolved}")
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
