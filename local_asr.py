"""Local MLX Whisper adapter. Requires mlx-whisper and ffmpeg at runtime."""

import gc
import importlib
import json
import math
import os
from pathlib import Path
import re
import sys
import threading

DEFAULT_MODEL = "mlx-community/whisper-small-mlx"
MAX_AUDIO_BYTES = 25 * 1024 * 1024
_LOCK = threading.RLock()


def _complete_snapshot(path: Path) -> bool:
    try:
        config = json.loads((path / "config.json").read_text())
        return isinstance(config, dict) and bool(config) and any(
            (path / name).is_file() and (path / name).stat().st_size > 0
            for name in ("weights.safetensors", "weights.npz")
        )
    except (OSError, ValueError):
        return False


def _model_source(model_id: str) -> str:
    """Prefer complete local Hub snapshots, without contacting Hugging Face."""
    hf_home = Path(os.environ.get(
        "HF_HOME", str(Path(os.environ.get("XDG_CACHE_HOME", "~/.cache")).expanduser() / "huggingface")
    )).expanduser()
    cache = Path(os.environ.get("HF_HUB_CACHE", str(hf_home / "hub"))).expanduser()
    repo = cache / ("models--" + model_id.replace("/", "--"))
    snapshots = repo / "snapshots"
    try:
        revision = (repo / "refs" / "main").read_text().strip()
        preferred = snapshots / revision
        if revision and preferred.parent == snapshots and _complete_snapshot(preferred):
            return str(preferred.resolve())
    except OSError:
        pass
    if snapshots.is_dir():
        for candidate in sorted(snapshots.iterdir(), reverse=True):
            if candidate.is_dir() and _complete_snapshot(candidate):
                return str(candidate.resolve())
    return model_id


def timed_segments(rows):
    segments = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict) or not isinstance(row.get('text'), str) or not row['text'].strip():
            continue
        try:
            if isinstance(row['start'], bool) or isinstance(row['end'], bool):
                continue
            start, end = float(row['start']), float(row['end'])
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
        if 0 <= start < end and math.isfinite(end):
            segments.append({'start': start, 'end': end, 'text': row['text']})
    return segments


def transcribe(path: str, model_id: str = DEFAULT_MODEL) -> dict:
    """Transcribe a local file of at most 25 MiB, detecting its language.

    Symlinks are resolved before validation. Decode/model errors propagate;
    this adapter never substitutes text when inference fails. A complete Hub
    cache is used offline; otherwise mlx-whisper resolves the requested repo.
    """
    raw_path = os.fspath(path)
    if re.match(r"^[A-Za-z][A-Za-z0-9+.-]*://", raw_path) and not os.path.splitdrive(raw_path)[0]:
        raise ValueError("Audio path must be a local regular file")
    audio = Path(raw_path).expanduser().resolve(strict=True)
    if not audio.is_file():
        raise ValueError("Audio path must be a local regular file")
    size = audio.stat().st_size
    if not size:
        raise ValueError("Audio file is empty")
    if size > MAX_AUDIO_BYTES:
        raise ValueError("Audio file exceeds the 25 MiB limit")
    with _LOCK:
        try:
            whisper = importlib.import_module("mlx_whisper")
        except ModuleNotFoundError as exc:
            raise RuntimeError("Local transcription requires mlx-whisper in the active Python environment") from exc
        result = whisper.transcribe(
            str(audio), path_or_hf_repo=_model_source(model_id),
            language=None, task="transcribe", verbose=None,
        )
        return {
            "text": result["text"],
            "segments": timed_segments(result.get('segments')),
            "language": result["language"],
        }


def unload() -> None:
    """Release Whisper's cached model and MLX allocator cache.

    Safe before first use and on repeated calls. The service must serialize
    ASR/VLM switches; this lock only coordinates this adapter's own calls.
    """
    with _LOCK:
        module = sys.modules.get("mlx_whisper.transcribe")
        holder = getattr(module, "ModelHolder", None)
        mx = sys.modules.get("mlx.core")
        if mx is not None:
            synchronize = getattr(mx, "synchronize", None)
            if callable(synchronize):
                synchronize()
        if holder is not None:
            holder.model = None
            holder.model_path = None
        gc.collect()
        if mx is not None:
            clear_cache = getattr(mx, "clear_cache", None)
            if not callable(clear_cache):
                clear_cache = getattr(getattr(mx, "metal", None), "clear_cache", None)
            if callable(clear_cache):
                clear_cache()
