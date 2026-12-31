"""Offline regressions for network FFmpeg inputs and uninstall preflight."""

from __future__ import annotations

import importlib.util
import json
import os
import stat
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest

from agy_bili import mcp_server
from agy_bili.auth import LoginState
from agy_bili.client import BiliClient
from agy_bili.errors import classify_error

VIDEO = "https://cdn.bilivideo.com/video.m4s?opaque=private-url"
AUDIO = "https://cdn.bilivideo.com/audio.m4s?opaque=private-url"
DETAIL = "private diagnostic text"


@pytest.fixture
def media(tmp_path, monkeypatch):
    client = BiliClient(data_dir=tmp_path)
    bundle = {"bvid": "BV1AudioFst1", "cid": 42, "part": 1}
    state = LoginState(cookies={"SESSDATA": "private-cookie", "bili_jct": "csrf"})
    monkeypatch.setattr(client, "fetch_video_bundle", AsyncMock(return_value=bundle))
    monkeypatch.setattr(client.auth, "ensure_fresh_session", AsyncMock(return_value=(state, {})))
    monkeypatch.setattr(client.auth, "build_client", MagicMock())
    monkeypatch.setattr(client, "_get_play_streams", AsyncMock(return_value=(VIDEO, AUDIO)))
    monkeypatch.setattr(client, "_fetch_danmaku_entries", AsyncMock(return_value=[]))
    monkeypatch.setattr("agy_bili.client._find_ffmpeg", lambda: "ffmpeg")
    monkeypatch.setattr(mcp_server, "_get_client", lambda: client)
    return client


@pytest.mark.parametrize("mode", ["frames", "clip", "audio", "podcast", "storyboard", "slides", "peaks"])
async def test_network_inputs(media, monkeypatch, mode):
    from PIL import Image

    def run(cmd, **kwargs):
        if "copy" in cmd:  # Preserve the stream-copy to AAC fallback.
            return subprocess.CompletedProcess(cmd, 1, stderr=DETAIL)
        if cmd[-1].endswith(".jpg"):
            Image.new("RGB", (32, 32)).save(cmd[-1])
        else:
            Path(cmd[-1]).write_bytes(b"media")
        return subprocess.CompletedProcess(cmd, 0)

    runner = Mock(side_effect=run)
    monkeypatch.setattr(subprocess, "run", runner)
    await media.extract_media("BV1AudioFst1", mode=mode, count=2)
    assert runner.called
    if mode == "audio":
        assert runner.call_count == 2
        assert "copy" in runner.call_args_list[0].args[0]
        assert "aac" in runner.call_args_list[1].args[0]
    for call in runner.call_args_list:
        cmd = call.args[0]
        assert "Cookie:" not in str(cmd) and "private-cookie" not in str(cmd)
        assert cmd.count("-protocol_whitelist") == cmd.count("-i") == (2 if mode == "clip" else 1)
        start = 0
        for i, arg in enumerate(cmd):
            if arg == "-i":
                options = cmd[start:i]
                assert options[options.index("-protocol_whitelist") + 1] == "https,http,tcp,tls"
                start = i + 2


@pytest.mark.parametrize("failure", ["timeout", "exit", "called", "os"])
async def test_safe_ffmpeg_failure(media, monkeypatch, failure):
    def run(cmd, **kwargs):
        if failure == "timeout":
            raise subprocess.TimeoutExpired(cmd, kwargs["timeout"], stderr=DETAIL)
        if failure == "called":
            raise subprocess.CalledProcessError(17, cmd, stderr=DETAIL)
        if failure == "os":
            raise OSError(f"{DETAIL} {cmd}")
        return subprocess.CompletedProcess(cmd, 17, stderr=DETAIL)

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(RuntimeError) as caught:
        await media.extract_media("BV1AudioFst1", mode="clip")
    exc = caught.value
    assert exc.__context__ is None and exc.__cause__ is None
    wire = await mcp_server.bili_media("BV1AudioFst1", mode="clip")
    payload = json.loads(wire)
    assert payload["ok"] is False and payload["error"] == str(exc)
    assert "clip" in str(exc)
    if failure in ("exit", "called"):
        assert "17" in str(exc)
    if failure == "timeout":
        assert "180" in str(exc) and payload["error_code"] == "NETWORK_ERROR"
    for secret in ("private-url", DETAIL, "-headers", "bilivideo.com"):
        assert secret not in wire and secret not in str(exc)


@pytest.mark.parametrize(
    "error",
    [
        subprocess.TimeoutExpired([VIDEO], 45, stderr=DETAIL),
        subprocess.CalledProcessError(17, [VIDEO], stderr=DETAIL),
    ],
)
def test_subprocess_envelope(error):
    payload = classify_error(error)
    assert "private-url" not in str(payload) and DETAIL not in str(payload)
    assert ("45" if isinstance(error, subprocess.TimeoutExpired) else "17") in payload["error"]


@pytest.fixture
def installer(tmp_path, monkeypatch):
    script = Path(__file__).resolve().parents[1] / "scripts" / "install.py"
    spec = importlib.util.spec_from_file_location("followup_install", script)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(mod.shutil, "rmtree", Mock())
    target = tmp_path / "parent" / "custom-plugin"
    target.mkdir(parents=True)
    (target / "plugin.json").write_text('{"name":"agy-bili"}', encoding="utf-8")
    return mod, target


@pytest.mark.parametrize("part", ["root", "ancestor", "target", "plugin.json", ".agy-bili-installed"])
@pytest.mark.parametrize("fault", ["link", "reparse", PermissionError, NotADirectoryError])
def test_uninstall_rejects_unsafe_paths(installer, monkeypatch, part, fault):
    mod, target = installer
    blocked = {"root": Path(target.anchor), "ancestor": target.parent, "target": target}.get(
        part, target / part
    )
    real_lstat = os.lstat

    def inspect(path, *args, **kwargs):
        if Path(path) == blocked:
            if fault == "link":
                return SimpleNamespace(st_mode=stat.S_IFLNK)
            if fault == "reparse":
                mode = stat.S_IFREG if blocked.parent == target else stat.S_IFDIR
                return SimpleNamespace(st_mode=mode, st_file_attributes=0x400)
            raise fault(path)
        return real_lstat(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "lstat", inspect)
        result = mod.uninstall(target)
    mod.shutil.rmtree.assert_not_called()
    assert result == 1


@pytest.mark.parametrize("entry", [".git", "tests", "install.sh"])
def test_uninstall_refuses_source_from_outside(installer, entry):
    mod, target = installer
    if entry == "tests":
        (target / entry).mkdir()
    else:
        (target / entry).touch()
    assert mod.uninstall(target) == 1
    mod.shutil.rmtree.assert_not_called()


def test_uninstall_missing_and_installed(installer):
    mod, target = installer
    assert mod.uninstall(target.parent / "absent") == 0
    mod.shutil.rmtree.assert_not_called()
    assert mod.uninstall(target) == 0
    mod.shutil.rmtree.assert_called_once_with(target.resolve())


def test_uninstall_distinguishes_source_from_installed_copy(installer, monkeypatch):
    mod, target = installer
    (target / "src" / "agy_bili").mkdir(parents=True)
    (target / "pyproject.toml").touch()
    assert mod.uninstall(target) == 1
    (target / "mcp_config.json").write_bytes((mod.REPO_ROOT / "mcp_config.json").read_bytes())
    assert mod.uninstall(target) == 1
    mod.shutil.rmtree.assert_not_called()

    # An installed copy can run its own installer from an external cwd.
    monkeypatch.setattr(mod, "REPO_ROOT", target.resolve())
    mod._write_mcp_config(target, target / "python")
    assert mod.uninstall(target) == 0
    mod.shutil.rmtree.assert_called_once_with(target.resolve())
