"""Unit tests for v0.8.0: human subtitle priority, multi-profile isolation, permanent ASR cache, fast audio/podcast modes, Hear×See timeline alignment, and Doctor 2.0 diagnostics."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from typer.testing import CliRunner

from agy_bili.asr_fallback import (
    detect_hardware,
    detect_local_asr,
    recommend_asr_setup,
    run_asr_setup,
)
from agy_bili.auth import (
    detect_system_proxy_env,
    get_active_profile,
    get_data_dir,
    list_profiles,
    normalize_profile_name,
)
from agy_bili.cli import app as cli_app
from agy_bili.client import BiliClient, _select_best_subtitle
from agy_bili.errors import classify_error
from agy_bili.study_pack import align_slides_with_transcript, render_study_markdown_sections


def test_human_zh_subtitle_outranks_ai_zh() -> None:
    subs = [
        {"lan": "ai-zh", "lan_doc": "中文（自动生成）", "subtitle_url": "//example.com/ai.json"},
        {"lan": "zh", "lan_doc": "中文", "subtitle_url": "//example.com/human.json"},
        {"lan": "en", "lan_doc": "English", "subtitle_url": "//example.com/en.json"},
    ]
    assert _select_best_subtitle(subs)["lan"] == "zh"  # type: ignore[index]
    assert _select_best_subtitle(subs, preferred_lang="zh")["lan"] == "zh"  # type: ignore[index]
    assert _select_best_subtitle(subs, preferred_lang="en")["lan"] == "en"  # type: ignore[index]

    # When only ai-zh and en exist, ai-zh still wins default Chinese preference
    ai_only = [subs[2], subs[0]]
    assert _select_best_subtitle(ai_only)["lan"] == "ai-zh"  # type: ignore[index]


def test_multi_profile_isolation_and_validation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGY_BILI_HOME", str(tmp_path))
    monkeypatch.delenv("AGY_BILI_PROFILE", raising=False)

    # Default stays backward-compatible at root AGY_BILI_HOME
    assert get_active_profile() == ""
    assert get_data_dir() == tmp_path
    assert normalize_profile_name("default") == ""
    assert normalize_profile_name("  ") == ""

    # Named profile isolates into profiles/<name>
    study_dir = get_data_dir(profile="study")
    assert study_dir == tmp_path / "profiles" / "study"
    assert study_dir.is_dir()

    monkeypatch.setenv("AGY_BILI_PROFILE", "work_2")
    assert get_active_profile() == "work_2"
    work_dir = get_data_dir()
    assert work_dir == tmp_path / "profiles" / "work_2"

    profiles = list_profiles(tmp_path)
    assert profiles == ["default", "study", "work_2"]

    # Reject traversal / invalid characters
    for bad in ("../evil", "a/b", "a\\b", ".hidden", "has space", "x" * 40):
        with pytest.raises(ValueError):
            normalize_profile_name(bad)

    err = classify_error(ValueError("Invalid profile name: '../evil'"))
    assert err["error_code"] == "INVALID_PROFILE"
    assert err["retryable"] is False


def test_detect_system_proxy_env_redacts_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HTTPS_PROXY", "http://alice:secret123@127.0.0.1:7897")
    monkeypatch.delenv("HTTP_PROXY", raising=False)
    monkeypatch.delenv("ALL_PROXY", raising=False)
    found = detect_system_proxy_env()
    assert "HTTPS_PROXY" in found
    assert "secret123" not in found["HTTPS_PROXY"]
    assert "***@127.0.0.1:7897" in found["HTTPS_PROXY"]


def test_hardware_advisor_and_setup_asr_dry_run() -> None:
    hw = detect_hardware(probe_gpu=False)
    assert hw["cpu_count"] >= 1
    assert hw["accelerator"] in ("cpu", "cuda", "apple_silicon")

    rec_cuda = recommend_asr_setup({"accelerator": "cuda", "vram_gb": 8.0, "ram_gb": 32.0})
    assert rec_cuda["device"] == "cuda"
    assert rec_cuda["compute_type"] == "float16"
    assert rec_cuda["model_size"] == "small"

    rec_low = recommend_asr_setup({"accelerator": "cpu", "vram_gb": 0.0, "ram_gb": 4.0})
    assert rec_low["model_size"] == "tiny"
    assert rec_low["compute_type"] == "int8"

    det = detect_local_asr(include_hardware=True, probe_gpu=False)
    assert "hardware" in det and "recommended" in det

    setup = run_asr_setup(install=False, model_size="base")
    assert setup["ok"] is True
    assert setup["recommended"]["model_size"] == "base"
    assert setup["next_steps"]


@pytest.mark.asyncio
async def test_permanent_asr_cache_hydrates_extract_and_skips_ffmpeg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cli = BiliClient(data_dir=tmp_path)
    empty_bundle: dict[str, Any] = {
        "content_type": "video",
        "bvid": "BV1AsrTest01",
        "aid": 1001,
        "cid": 2002,
        "url": "https://www.bilibili.com/video/BV1AsrTest01/?p=1",
        "title": "无字幕硬核录屏演示",
        "uploader": "TeacherA",
        "uploader_mid": 1,
        "pubdate": "2026-12-29 10:00",
        "duration_sec": 120,
        "duration_text": "02:00",
        "part": 1,
        "total_parts": 1,
        "part_title": "P1",
        "pages": [],
        "ugc_season": None,
        "desc": "",
        "stats": {},
        "chapters": [],
        "ai_summary": None,
        "subtitle_source": "none",
        "subtitle_tracks": [],
        "subtitle_note": "No subtitles",
        "cues": [],
        "logged_in": True,
        "session_refresh": {"checked": True, "refreshed": False},
    }
    cli._write_cache("video_BV1AsrTest01_p1", empty_bundle)

    cues = [
        {"start": 1.0, "end": 5.0, "text": "第一段本地离线转写知识点"},
        {"start": 6.0, "end": 12.0, "text": "第二段行政复议核心流程"},
    ]
    cli._write_asr_cache(
        "BV1AsrTest01",
        1,
        backend="faster-whisper (base)",
        language="zh",
        cues=cues,
    )

    # Routine TTL cleanup must preserve permanent asr_cache
    cli.cleanup_storage(max_age_sec=0.0, force_all=False)
    assert cli._read_asr_cache("BV1AsrTest01", 1) is not None

    # Re-write empty warm bundle and verify fetch_video_bundle auto-hydrates from asr_cache
    cli._write_cache("video_BV1AsrTest01_p1", empty_bundle)
    hydrated = await cli.fetch_video_bundle("BV1AsrTest01")
    assert hydrated["subtitle_source"] == "local_asr:faster-whisper (base)"
    assert len(hydrated["cues"]) == 2

    # Repeated extract_media(mode='audio', transcribe='local') must return instantly without FFmpeg
    monkeypatch.setattr("agy_bili.client._find_ffmpeg", lambda: None)
    media_res = await cli.extract_media("BV1AsrTest01", mode="audio", transcribe="local")
    assert media_res["asr_cache_hit"] is True
    assert media_res["local_asr"]["cached"] is True
    assert "行政复议核心流程" in media_res["transcript"]["text"]


@pytest.mark.asyncio
async def test_fast_audio_stream_copy_and_podcast_mode(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cli = BiliClient(data_dir=tmp_path)
    bundle: dict[str, Any] = {
        "content_type": "video",
        "bvid": "BV1AudioFst1",
        "aid": 11,
        "cid": 22,
        "url": "https://www.bilibili.com/video/BV1AudioFst1/?p=1",
        "title": "播客长访谈",
        "uploader": "Podcaster",
        "uploader_mid": 9,
        "pubdate": "2026-12-29 10:00",
        "duration_sec": 3600,
        "duration_text": "1:00:00",
        "part": 1,
        "total_parts": 1,
        "part_title": "P1",
        "pages": [],
        "ugc_season": None,
        "desc": "",
        "stats": {},
        "chapters": [],
        "ai_summary": None,
        "subtitle_source": "none",
        "subtitle_tracks": [],
        "subtitle_note": "",
        "cues": [],
        "logged_in": True,
        "session_refresh": {"checked": True, "refreshed": False},
    }
    cli._write_cache("video_BV1AudioFst1_p1", bundle)

    async def fake_streams(_client: Any, _bvid: str, _cid: int) -> tuple[str, str]:
        return (
            "https://upos-sz-mirrorcos.bilivideo.com/v.m4s",
            "https://upos-sz-mirrorcos.bilivideo.com/a.m4s",
        )

    recorded_cmds: list[list[str]] = []

    def fake_run(cmd: list[str], **_kwargs: Any) -> SimpleNamespace:
        recorded_cmds.append(list(cmd))
        Path(cmd[-1]).write_bytes(b"fake-m4a-data")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("agy_bili.client._find_ffmpeg", lambda: "ffmpeg")
    monkeypatch.setattr(cli, "_get_play_streams", fake_streams)
    monkeypatch.setattr("agy_bili.client.subprocess.run", fake_run)

    # 1. mode='audio' uses zero-reencode stream copy first
    res_audio = await cli.extract_media("BV1AudioFst1", mode="audio")
    assert res_audio["audio_codec_mode"] == "stream_copy"
    assert "-c:a" in recorded_cmds[0] and "copy" in recorded_cmds[0]

    # 1b. Repeated mode='audio' reuses cached file without re-invoking FFmpeg
    res_audio_again = await cli.extract_media("BV1AudioFst1", mode="audio")
    assert res_audio_again["audio_codec_mode"] == "cached_file"
    assert len(recorded_cmds) == 1

    # 2. mode='podcast' uses 16kHz mono 32k AAC speech mode
    res_pod = await cli.extract_media("BV1AudioFst1", mode="podcast", start_time="05:00", duration_sec=900)
    assert res_pod["audio_codec_mode"] == "speech_32k_16khz"
    assert "-ac" in recorded_cmds[1] and "16000" in recorded_cmds[1] and "32k" in recorded_cmds[1]


def test_hear_see_timeline_alignment_and_markdown() -> None:
    cues = [
        {"start": 5.0, "end": 12.0, "text": "开场先讲第一页PPT的架构总览"},
        {"start": 18.0, "end": 28.0, "text": "这里强调只读边界与零写入安全"},
        {"start": 62.0, "end": 75.0, "text": "切到第二页看本地SQLite知识库检索速度"},
        {"start": 125.0, "end": 135.0, "text": "第三页演示Obsidian图文笔记与Anki闪卡导出"},
    ]
    aligned = align_slides_with_transcript(["00:05", "01:00", "02:00"], cues, max_excerpt_chars=80)
    assert len(aligned) == 3
    assert aligned[0]["slide"] == 1
    assert "架构总览" in aligned[0]["excerpt"]
    assert "SQLite" in aligned[1]["excerpt"]
    assert "Anki" in aligned[2]["excerpt"]

    bundle = {
        "bvid": "BV1Align00001",
        "url": "https://www.bilibili.com/video/BV1Align00001/?p=1",
        "cues": cues,
    }
    md = "\n".join(
        render_study_markdown_sections(
            bundle=bundle,
            slides_rel_path="assets/demo_slides.jpg",
            slides_meta={"timestamps": ["00:05", "01:00", "02:00"], "width": 1280, "height": 736},
        )
    )
    assert "听觉×视觉时间轴对照" in md
    assert "[Slide #1 · `00:05`](https://www.bilibili.com/video/BV1Align00001/?p=1&t=5)" in md
    assert "SQLite" in md


def test_cli_profile_and_setup_asr(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGY_BILI_HOME", str(tmp_path))
    monkeypatch.delenv("AGY_BILI_PROFILE", raising=False)
    runner = CliRunner()

    res = runner.invoke(cli_app, ["--profile", "study", "setup-asr", "--json"])
    assert res.exit_code == 0
    payload = json.loads(res.stdout)
    assert payload["ok"] is True
    assert "hardware" in payload and "recommended" in payload

    bad = runner.invoke(cli_app, ["--profile", "../oops", "setup-asr"])
    assert bad.exit_code != 0


@pytest.mark.asyncio
async def test_doctor_v2_tun_and_overseas_diagnosis(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGY_BILI_HOME", str(tmp_path))
    monkeypatch.setenv("AGY_BILI_PROXY", "direct")
    cli = BiliClient(data_dir=tmp_path, profile="study")

    async def fake_status(*, verify_remote: bool = True) -> dict[str, Any]:
        return {"logged_in": False, "has_refresh_token": False}

    class _FakeResp:
        status_code = 412

        def raise_for_status(self) -> None:
            raise RuntimeError("HTTP 412")

        def json(self) -> dict[str, Any]:
            return {}

    class _FakeHttpClient:
        async def __aenter__(self) -> _FakeHttpClient:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def get(self, url: str, **_kwargs: Any) -> _FakeResp:
            return _FakeResp()

    async def fake_wbi_keys(_client: Any, force_refresh: bool = False) -> tuple[str, str]:
        raise RuntimeError("HTTP 412 Precondition Failed")

    monkeypatch.setattr(cli.auth, "get_status", fake_status)
    monkeypatch.setattr(cli.auth, "build_client", lambda *_a, **_kw: _FakeHttpClient())
    monkeypatch.setattr(cli.wbi, "get_keys", fake_wbi_keys)

    doc = await cli.doctor()
    assert doc["profile"] == "study"
    assert doc["wbi_keys_ok"] is False
    assert doc["passport_ok"] is False
    assert doc["network_diagnosis"] == "overseas_or_tun_blocked"
    assert any("bilibili.com" in h and "DIRECT" in h for h in doc["repair_hints"])


def test_straddling_cue_captured_in_timeline_alignment() -> None:
    cues = [
        {"start": 0.4, "end": 6.3, "text": "开场问候已经讲完"},
        {"start": 6.4, "end": 10.7, "text": "这是一个开源、100%只读的B站视频知识插件。"},
        {"start": 10.8, "end": 16.7, "text": "原生适配Google Antigravity。"},
    ]
    aligned = align_slides_with_transcript(["00:08"], cues, max_excerpt_chars=80)
    assert len(aligned) == 1
    assert "100%只读" in aligned[0]["excerpt"]
    assert "开场问候" not in aligned[0]["excerpt"]


def test_mcp_doctor_wire_payload_is_slim() -> None:
    from agy_bili.mcp_server import _slim_doctor_for_mcp, _to_json

    raw_doc = {
        "profile": "default",
        "available_profiles": ["default"],
        "data_dir": "/tmp/agy",
        "proxy_mode": "direct",
        "network_diagnosis": "ok",
        "auth": {
            "logged_in": True,
            "uname": "tester",
            "mid": 123,
            "has_refresh_token": True,
            "saved_at": 1700000000,
            "last_refreshed_at": 1700000000,
            "state_path": "/tmp/agy/login-state.json",
            "remote_valid": True,
        },
        "wbi_keys_ok": True,
        "wbi_ms": 120.0,
        "passport_ok": True,
        "passport_ms": 80.0,
        "ffmpeg_ok": True,
        "local_asr": {
            "available": False,
            "backend": "none",
            "optional_cn_engines": {"sherpa_onnx": False, "funasr": False},
            "hardware": {"cpu_count": 16, "ram_gb": 32.0, "accelerator": "cpu", "vram_gb": 0.0},
            "recommended": {
                "backend": "faster-whisper",
                "model_size": "small",
                "device": "cpu",
                "compute_type": "int8",
                "setup_cmd": "agy-bili setup-asr --install",
                "reason": "long prose",
            },
        },
        "repair_hints": [],
    }
    raw_bytes = len(_to_json(raw_doc).encode("utf-8"))
    slim_bytes = len(_to_json(_slim_doctor_for_mcp(raw_doc)).encode("utf-8"))
    assert slim_bytes < raw_bytes * 0.75


def test_whisper_cpp_auto_converts_m4a_to_wav(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from agy_bili.asr_fallback import transcribe_audio_local

    m4a = tmp_path / "sample.m4a"
    m4a.write_bytes(b"fake-m4a")
    model = tmp_path / "ggml-base.bin"
    model.write_bytes(b"fake-model")
    monkeypatch.setenv("AGY_BILI_WHISPER_MODEL", str(model))
    monkeypatch.setattr(
        "agy_bili.asr_fallback.detect_local_asr",
        lambda **_kw: {
            "available": True,
            "backend": "whisper_cpp",
            "whisper_cpp": "whisper-cli",
            "recommended": {"model_size": "base"},
        },
    )
    monkeypatch.setattr("agy_bili.asr_fallback.shutil.which", lambda name: "ffmpeg" if name == "ffmpeg" else None)

    seen_cmds: list[list[str]] = []

    def fake_run(cmd: list[str], **_kw: Any) -> SimpleNamespace:
        seen_cmds.append(list(cmd))
        if cmd[0] == "ffmpeg":
            Path(cmd[-1]).write_bytes(b"RIFF-fake-wav")
        else:
            out_idx = cmd.index("-of") + 1
            Path(f"{cmd[out_idx]}.json").write_text(
                json.dumps(
                    {
                        "result": {"language": "zh"},
                        "transcription": [
                            {"timestamps": {"from": "00:00:01,000", "to": "00:00:04,500"}, "text": "本地WAV转写成功"}
                        ],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("agy_bili.asr_fallback.subprocess.run", fake_run)
    res = transcribe_audio_local(m4a, offset_sec=10.0)
    assert res["ok"] is True
    assert len(seen_cmds) == 2
    assert seen_cmds[0][0] == "ffmpeg" and "pcm_s16le" in seen_cmds[0]
    assert seen_cmds[1][0] == "whisper-cli" and seen_cmds[1][seen_cmds[1].index("-f") + 1].endswith(".wav")
    assert res["cues"][0]["start"] == 11.0
    assert res["cues"][0]["text"] == "本地WAV转写成功"

