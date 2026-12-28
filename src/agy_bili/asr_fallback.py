"""Optional zero-cloud local offline ASR detector & transcriber (Opt-in, zero forced deps).

Probes whether the user already has `faster-whisper` (Python package) or `whisper-cli` /
`whisper.cpp` on PATH. Never adds heavy dependencies to pyproject.toml and never calls paid APIs.
"""

from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any


def detect_local_asr() -> dict[str, Any]:
    """Probe available local offline ASR backends without importing heavy models."""
    has_faster_whisper = importlib.util.find_spec("faster_whisper") is not None
    whisper_cli = (
        shutil.which("whisper-cli")
        or shutil.which("whisper-cpp")
        or shutil.which("whisper")
    )
    backend = "faster_whisper" if has_faster_whisper else ("whisper_cli" if whisper_cli else "none")
    return {
        "available": backend != "none",
        "backend": backend,
        "faster_whisper": has_faster_whisper,
        "whisper_cli": whisper_cli or "",
        "install_hint": (
            ""
            if backend != "none"
            else "Optional offline ASR: `pip install faster-whisper` (or inspect audio natively via read_file)."
        ),
    }


def transcribe_audio_local(
    audio_path: Path,
    *,
    language: str | None = None,
    model_size: str = "base",
) -> dict[str, Any]:
    """Transcribe a local audio file offline into standard `[start, end, text]` cues."""
    info = detect_local_asr()
    if not info["available"]:
        return {
            "ok": False,
            "backend": "none",
            "cues": [],
            "message": info["install_hint"],
        }

    if info["backend"] == "faster_whisper":
        from faster_whisper import WhisperModel  # type: ignore[import-not-found]

        model = WhisperModel(model_size, device="auto", compute_type="int8")
        segments, seg_info = model.transcribe(
            str(audio_path),
            language=language or None,
            vad_filter=True,
        )
        cues = [
            {
                "start": round(float(seg.start), 2),
                "end": round(float(seg.end), 2),
                "text": str(seg.text or "").strip(),
            }
            for seg in segments
            if str(seg.text or "").strip()
        ]
        return {
            "ok": True,
            "backend": f"faster-whisper ({model_size})",
            "language": getattr(seg_info, "language", language or "auto"),
            "cues": cues,
        }

    # Fallback: OpenAI whisper CLI outputting JSON into a temp directory
    cli_bin = str(info["whisper_cli"])
    with tempfile.TemporaryDirectory() as td:
        cmd = [
            cli_bin,
            str(audio_path),
            "--model",
            model_size,
            "--output_format",
            "json",
            "--output_dir",
            td,
        ]
        if language:
            cmd += ["--language", language]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
        if proc.returncode != 0:
            return {
                "ok": False,
                "backend": "whisper_cli",
                "cues": [],
                "message": f"Local whisper CLI failed: {proc.stderr.strip()[:240]}",
            }
        json_files = list(Path(td).glob("*.json"))
        if not json_files:
            return {
                "ok": False,
                "backend": "whisper_cli",
                "cues": [],
                "message": "Local whisper CLI finished but produced no JSON transcript.",
            }
        data = json.loads(json_files[0].read_text(encoding="utf-8"))
        cues = [
            {
                "start": round(float(seg.get("start") or 0.0), 2),
                "end": round(float(seg.get("end") or 0.0), 2),
                "text": str(seg.get("text") or "").strip(),
            }
            for seg in (data.get("segments") or [])
            if str(seg.get("text") or "").strip()
        ]
        return {
            "ok": True,
            "backend": f"whisper_cli ({model_size})",
            "language": str(data.get("language") or language or "auto"),
            "cues": cues,
        }
