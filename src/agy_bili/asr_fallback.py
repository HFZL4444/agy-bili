"""Optional zero-cloud local offline ASR detector, hardware advisor & transcriber.

Opt-in with zero forced heavy dependencies in pyproject.toml. Probes local hardware
(NVIDIA CUDA / Apple Silicon / CPU) using stdlib only, detects `faster-whisper`,
`whisper-cli` (`whisper.cpp`), OpenAI `whisper` CLI, or `funasr`/`sherpa-onnx`, and
transcribes local audio offline into standard `[start, end, text]` cues.
"""

from __future__ import annotations

import importlib.util
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from agy_bili.auth import get_base_data_dir


def _detect_ram_gb() -> float:
    """Return total system RAM in GB using pure stdlib (0.0 if unknown)."""
    try:
        if sys.platform == "win32":
            import ctypes

            class _MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            st = _MEMORYSTATUSEX()
            st.dwLength = ctypes.sizeof(st)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st)):
                return round(st.ullTotalPhys / (1024**3), 1)
        elif sys.platform == "darwin":
            out = subprocess.run(
                ["sysctl", "-n", "hw.memsize"],
                capture_output=True,
                text=True,
                timeout=2,
            )
            if out.returncode == 0 and out.stdout.strip().isdigit():
                return round(int(out.stdout.strip()) / (1024**3), 1)
        else:
            meminfo = Path("/proc/meminfo")
            if meminfo.is_file():
                for line in meminfo.read_text(encoding="utf-8", errors="ignore").splitlines():
                    if line.startswith("MemTotal:"):
                        kb = int(line.split()[1])
                        return round(kb / (1024**2), 1)
    except Exception:
        return 0.0
    return 0.0


def detect_hardware(*, probe_gpu: bool = False) -> dict[str, Any]:
    """Detect local hardware profile without importing torch or heavy ML libraries."""
    arch = (platform.machine() or "").lower()
    cpu_count = int(os.cpu_count() or 1)
    ram_gb = _detect_ram_gb()
    accelerator = "cpu"
    gpu_name = ""
    vram_gb = 0.0

    if sys.platform == "darwin" and ("arm" in arch or "aarch64" in arch):
        accelerator = "apple_silicon"
        gpu_name = "Apple Silicon"
    elif shutil.which("nvidia-smi"):
        accelerator = "cuda"
        if probe_gpu:
            try:
                proc = subprocess.run(
                    [
                        "nvidia-smi",
                        "--query-gpu=name,memory.total",
                        "--format=csv,noheader,nounits",
                    ],
                    capture_output=True,
                    text=True,
                    timeout=3,
                )
                if proc.returncode == 0 and proc.stdout.strip():
                    parts = [p.strip() for p in proc.stdout.strip().splitlines()[0].split(",")]
                    if parts:
                        gpu_name = parts[0]
                    if len(parts) > 1 and parts[1].replace(".", "", 1).isdigit():
                        vram_gb = round(float(parts[1]) / 1024.0, 1)
            except Exception:
                pass

    return {
        "platform": sys.platform,
        "machine": arch or "unknown",
        "cpu_count": cpu_count,
        "ram_gb": ram_gb,
        "accelerator": accelerator,
        "gpu_name": gpu_name,
        "vram_gb": vram_gb,
    }


def recommend_asr_setup(hw: dict[str, Any]) -> dict[str, Any]:
    """Recommend the fastest low-footprint local Chinese-friendly ASR setup for this machine."""
    accel = str(hw.get("accelerator") or "cpu")
    ram_gb = float(hw.get("ram_gb") or 0.0)
    vram_gb = float(hw.get("vram_gb") or 0.0)

    if accel == "cuda":
        model = "small" if (vram_gb == 0.0 or vram_gb >= 4.0) else "base"
        return {
            "backend": "faster-whisper",
            "model_size": model,
            "device": "cuda",
            "compute_type": "float16",
            "install_cmd": "pip install -U faster-whisper",
            "setup_cmd": "agy-bili setup-asr --install",
            "reason": "NVIDIA GPU detected; faster-whisper (float16) runs 5-15x real-time with minimal VRAM.",
        }
    if accel == "apple_silicon":
        model = "small" if (ram_gb == 0.0 or ram_gb >= 12.0) else "base"
        return {
            "backend": "faster-whisper",
            "model_size": model,
            "device": "cpu",
            "compute_type": "int8",
            "install_cmd": "pip install -U faster-whisper",
            "setup_cmd": "agy-bili setup-asr --install",
            "reason": "Apple Silicon detected; int8 faster-whisper (or brew install whisper-cpp) runs fast locally.",
        }
    if 0.0 < ram_gb < 8.0:
        return {
            "backend": "faster-whisper",
            "model_size": "tiny",
            "device": "cpu",
            "compute_type": "int8",
            "install_cmd": "pip install -U faster-whisper",
            "setup_cmd": "agy-bili setup-asr --install",
            "reason": "Low-RAM CPU environment; int8 tiny model keeps memory under ~400MB.",
        }
    model = "small" if ram_gb >= 16.0 else "base"
    return {
        "backend": "faster-whisper",
        "model_size": model,
        "device": "cpu",
        "compute_type": "int8",
        "install_cmd": "pip install -U faster-whisper",
        "setup_cmd": "agy-bili setup-asr --install",
        "reason": f"CPU-only host ({ram_gb or '?'}GB RAM); int8 faster-whisper ({model}) balances Chinese accuracy and low RAM.",
    }


def detect_local_asr(
    *,
    include_hardware: bool = False,
    probe_gpu: bool = False,
) -> dict[str, Any]:
    """Probe available local offline ASR backends without importing heavy models."""
    has_faster_whisper = importlib.util.find_spec("faster_whisper") is not None
    has_sherpa_onnx = importlib.util.find_spec("sherpa_onnx") is not None
    has_funasr = importlib.util.find_spec("funasr") is not None
    whisper_cpp = shutil.which("whisper-cli") or shutil.which("whisper-cpp")
    openai_whisper = shutil.which("whisper")
    whisper_cli = whisper_cpp or openai_whisper

    if has_faster_whisper:
        backend = "faster_whisper"
    elif whisper_cpp:
        backend = "whisper_cpp"
    elif openai_whisper:
        backend = "whisper_cli"
    else:
        backend = "none"

    info: dict[str, Any] = {
        "available": backend != "none",
        "backend": backend,
        "faster_whisper": has_faster_whisper,
        "whisper_cli": whisper_cli or "",
        "whisper_cpp": whisper_cpp or "",
        "optional_cn_engines": {
            "sherpa_onnx": has_sherpa_onnx,
            "funasr": has_funasr,
        },
        "install_hint": (
            ""
            if backend != "none"
            else "Optional offline ASR: run `agy-bili setup-asr` (or `pip install faster-whisper`)."
        ),
    }
    if include_hardware:
        hw = detect_hardware(probe_gpu=probe_gpu)
        info["hardware"] = hw
        info["recommended"] = recommend_asr_setup(hw)
    return info


def _find_whisper_cpp_model(model_size: str) -> Path | None:
    env_model = (os.environ.get("AGY_BILI_WHISPER_MODEL") or "").strip()
    if env_model:
        p = Path(env_model).expanduser()
        if p.is_file():
            return p
    models_dir = get_base_data_dir() / "models"
    if models_dir.is_dir():
        preferred = models_dir / f"ggml-{model_size}.bin"
        if preferred.is_file():
            return preferred
        for cand in sorted(models_dir.glob("ggml-*.bin")):
            if cand.is_file():
                return cand
    return None


def _parse_whisper_cpp_ts(ts_str: str) -> float:
    """Parse whisper.cpp timestamp like '00:01:23,450' or '00:01:23.450' into seconds."""
    cleaned = (ts_str or "").strip().replace(",", ".")
    parts = cleaned.split(":")
    try:
        if len(parts) == 3:
            return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
        if len(parts) == 2:
            return int(parts[0]) * 60 + float(parts[1])
        return float(cleaned)
    except ValueError:
        return 0.0


def transcribe_audio_local(
    audio_path: Path,
    *,
    language: str | None = None,
    model_size: str | None = None,
    offset_sec: float = 0.0,
) -> dict[str, Any]:
    """Transcribe a local audio file offline into standard `[start, end, text]` cues."""
    info = detect_local_asr(include_hardware=True)
    if not info["available"]:
        return {
            "ok": False,
            "backend": "none",
            "cues": [],
            "message": info["install_hint"],
            "recommended": info.get("recommended"),
        }

    rec = info.get("recommended") or {}
    chosen_model = (
        (model_size or "").strip()
        or (os.environ.get("AGY_BILI_ASR_MODEL") or "").strip()
        or str(rec.get("model_size") or "base")
    )
    off = max(0.0, float(offset_sec or 0.0))

    if info["backend"] == "faster_whisper":
        from faster_whisper import WhisperModel  # type: ignore[import-not-found]

        device = str(rec.get("device") or "auto")
        compute_type = str(rec.get("compute_type") or "int8")
        try:
            model = WhisperModel(chosen_model, device=device, compute_type=compute_type)
        except Exception:
            # Safe fallback to CPU int8 when CUDA toolkit/cuDNN is absent on a GPU box
            model = WhisperModel(chosen_model, device="cpu", compute_type="int8")

        segments, seg_info = model.transcribe(
            str(audio_path),
            language=language or None,
            vad_filter=True,
            condition_on_previous_text=False,
        )
        cues = [
            {
                "start": round(float(seg.start) + off, 2),
                "end": round(float(seg.end) + off, 2),
                "text": str(seg.text or "").strip(),
            }
            for seg in segments
            if str(seg.text or "").strip()
        ]
        return {
            "ok": True,
            "backend": f"faster-whisper ({chosen_model})",
            "language": getattr(seg_info, "language", language or "auto"),
            "cues": cues,
        }

    if info["backend"] == "whisper_cpp":
        cpp_bin = str(info["whisper_cpp"])
        model_file = _find_whisper_cpp_model(chosen_model)
        if model_file is None:
            return {
                "ok": False,
                "backend": "whisper_cpp",
                "cues": [],
                "message": (
                    "whisper-cli detected, but no ggml model found. Set AGY_BILI_WHISPER_MODEL "
                    "or place `ggml-base.bin` in `~/.agy-bili/models/`."
                ),
            }
        with tempfile.TemporaryDirectory() as td:
            input_audio = audio_path
            if audio_path.suffix.lower() != ".wav":
                ff_bin = shutil.which("ffmpeg")
                if not ff_bin:
                    return {
                        "ok": False,
                        "backend": "whisper_cpp",
                        "cues": [],
                        "message": "whisper-cli requires 16kHz WAV input and FFmpeg was not found to convert .m4a.",
                    }
                wav_path = Path(td) / "input_16k.wav"
                conv = subprocess.run(
                    [
                        ff_bin,
                        "-y",
                        "-loglevel",
                        "error",
                        "-i",
                        str(audio_path),
                        "-ar",
                        "16000",
                        "-ac",
                        "1",
                        "-c:a",
                        "pcm_s16le",
                        str(wav_path),
                    ],
                    capture_output=True,
                    text=True,
                    timeout=180,
                )
                if conv.returncode != 0 or not wav_path.is_file():
                    return {
                        "ok": False,
                        "backend": "whisper_cpp",
                        "cues": [],
                        "message": f"FFmpeg WAV conversion for whisper-cli failed: {conv.stderr.strip()[:200]}",
                    }
                input_audio = wav_path

            out_prefix = Path(td) / "out"
            cmd = [
                cpp_bin,
                "-m",
                str(model_file),
                "-f",
                str(input_audio),
                "-oj",
                "-of",
                str(out_prefix),
            ]
            if language:
                cmd += ["-l", language]
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
            json_path = Path(f"{out_prefix}.json")
            if proc.returncode != 0 or not json_path.is_file():
                return {
                    "ok": False,
                    "backend": "whisper_cpp",
                    "cues": [],
                    "message": f"whisper-cli failed: {proc.stderr.strip()[:240]}",
                }
            data = json.loads(json_path.read_text(encoding="utf-8"))
            cues = []
            for seg in data.get("transcription") or []:
                text = str(seg.get("text") or "").strip()
                if not text:
                    continue
                ts = seg.get("timestamps") or {}
                s_val = _parse_whisper_cpp_ts(str(ts.get("from") or "0"))
                e_val = _parse_whisper_cpp_ts(str(ts.get("to") or "0"))
                cues.append(
                    {
                        "start": round(s_val + off, 2),
                        "end": round(max(e_val, s_val) + off, 2),
                        "text": text,
                    }
                )
            return {
                "ok": True,
                "backend": f"whisper.cpp ({model_file.stem})",
                "language": str((data.get("result") or {}).get("language") or language or "auto"),
                "cues": cues,
            }

    # Fallback: OpenAI whisper CLI outputting JSON into a temp directory
    cli_bin = str(info["whisper_cli"])
    with tempfile.TemporaryDirectory() as td:
        cmd = [
            cli_bin,
            str(audio_path),
            "--model",
            chosen_model,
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
                "start": round(float(seg.get("start") or 0.0) + off, 2),
                "end": round(float(seg.get("end") or 0.0) + off, 2),
                "text": str(seg.get("text") or "").strip(),
            }
            for seg in (data.get("segments") or [])
            if str(seg.get("text") or "").strip()
        ]
        return {
            "ok": True,
            "backend": f"whisper_cli ({chosen_model})",
            "language": str(data.get("language") or language or "auto"),
            "cues": cues,
        }


def run_asr_setup(
    *,
    install: bool = False,
    model_size: str | None = None,
) -> dict[str, Any]:
    """Inspect hardware/ASR readiness and optionally install `faster-whisper` into current env."""
    before = detect_local_asr(include_hardware=True, probe_gpu=True)
    rec = dict(before.get("recommended") or {})
    if model_size and model_size.strip():
        rec["model_size"] = model_size.strip()

    result: dict[str, Any] = {
        "installed_now": False,
        "ready": bool(before.get("available")),
        "backend": before.get("backend", "none"),
        "hardware": before.get("hardware", {}),
        "recommended": rec,
        "next_steps": [],
    }

    if install and not before.get("faster_whisper"):
        cmd = [sys.executable, "-m", "pip", "install", "-U", "faster-whisper"]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        if proc.returncode != 0:
            result["ok"] = False
            result["error"] = f"pip install faster-whisper failed: {(proc.stderr or proc.stdout).strip()[-320:]}"
            result["next_steps"] = [
                f"Try installing manually: `{rec.get('install_cmd', 'pip install -U faster-whisper')}`"
            ]
            return result
        after = detect_local_asr(include_hardware=True, probe_gpu=False)
        result["installed_now"] = bool(after.get("faster_whisper"))
        result["ready"] = bool(after.get("available"))
        result["backend"] = after.get("backend", "none")

    result["ok"] = True
    if result["ready"]:
        result["next_steps"] = [
            "Transcribe any subtitle-less Bilibili video once (auto-cached in ~/.agy-bili/asr_cache/):",
            "agy-bili media <BVID> --mode audio --transcribe local",
            f"Optional model override: set AGY_BILI_ASR_MODEL={rec.get('model_size', 'small')}",
        ]
    else:
        result["next_steps"] = [
            "Run `agy-bili setup-asr --install` to install optional offline `faster-whisper`.",
            "Or keep zero extra packages and let Antigravity listen natively via `bili_media(mode='audio')`.",
        ]
    return result
