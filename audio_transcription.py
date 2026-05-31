r"""
audio_transcription.py -- Shared transcription helpers for Larry PKA.

Source-agnostic. No WhatsApp, Twilio, Drive, PKA.db, journal routing, or
drop-folder logic. Accepts a local audio file path, returns a transcript string.

Public API
----------
transcribe_cloud(audio_path, api_key)                          -> str | None
transcribe_local(audio_path, model_dir, model_size, device)    -> str | None
get_local_model(model_dir, model_size, device)                 -> WhisperModel
LocalModelNotFoundError                                        (exception)

Design notes
------------
- transcribe_cloud: never raises; returns None on any failure.
- transcribe_local: raises LocalModelNotFoundError if the model is absent or
  faster-whisper is not installed; returns None on transcription error.
- get_local_model: loads and caches the faster-whisper model keyed by
  (model_dir, model_size, device). Safe to call repeatedly in one process.
- No transcript contents are written to logs.
- Diarization support is intentionally absent in Phase 1. The diarize=False
  parameter is reserved here as a no-op placeholder so call sites can be
  wired without a second refactor when Phase 2 ships.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    pass   # WhisperModel type hint only; not imported at module level

log = logging.getLogger("audio_transcription")

# ---------------------------------------------------------------------------
# Exception
# ---------------------------------------------------------------------------

class LocalModelNotFoundError(RuntimeError):
    """Raised when the local faster-whisper model is missing or unusable."""


# ---------------------------------------------------------------------------
# Local model cache — keyed by (model_dir, model_size, device)
# ---------------------------------------------------------------------------

_model_cache: dict = {}


def get_local_model(model_dir: Path, model_size: str, device: str):
    """
    Load and cache the local faster-whisper model. No network calls.
    Raises LocalModelNotFoundError if faster-whisper is not installed or the
    model is not present in model_dir.
    """
    cache_key = (str(model_dir), model_size, device)
    if cache_key in _model_cache:
        return _model_cache[cache_key]

    try:
        from faster_whisper import WhisperModel
    except ImportError:
        raise LocalModelNotFoundError(
            "faster-whisper is not installed.\n"
            "  Run: pip install faster-whisper\n"
            "  Then: python audio_import.py --download-local-model"
        )

    try:
        model = WhisperModel(
            model_size,
            device=device,
            compute_type="int8",
            download_root=str(model_dir),
            local_files_only=True,   # NEVER auto-download during processing
        )
        log.info("local_model_loaded size=%r device=%r", model_size, device)
        _model_cache[cache_key] = model
        return model
    except Exception as exc:
        raise LocalModelNotFoundError(
            f"Local model '{model_size}' not found in {model_dir}.\n"
            f"  Run: python audio_import.py --download-local-model\n"
            f"  Then set HAVE_LOCAL_ENGINE = True in audio_import.py.\n"
            f"  (Underlying error: {exc})"
        ) from exc


# ---------------------------------------------------------------------------
# Cloud transcription — OpenAI Whisper API
# ---------------------------------------------------------------------------

def transcribe_cloud(
    audio_path: Path,
    api_key: str,
    *,
    diarize: bool = False,   # reserved; Phase 1 no-op
) -> str | None:
    """
    Transcribe a local audio file via OpenAI Whisper API.

    Returns the transcript string, or None on any failure. Never raises.
    audio_path must already exist on disk as a local file.
    diarize is reserved for Phase 2 and has no effect in Phase 1.
    """
    if diarize:
        log.warning("transcribe_cloud: diarize=True requested but Phase 1 has no diarization — ignored")

    try:
        from openai import OpenAI
        client = OpenAI(api_key=api_key)
        with open(audio_path, "rb") as fh:
            response = client.audio.transcriptions.create(
                model="whisper-1",
                file=fh,
                response_format="text",
            )
        transcript = (response or "").strip()
        log.info("transcribe_cloud_ok filename=%r chars=%d", audio_path.name, len(transcript))
        return transcript
    except Exception as exc:
        log.error("transcribe_cloud_error filename=%r exc=%r", audio_path.name, exc)
        return None


# ---------------------------------------------------------------------------
# Local transcription — faster-whisper (no network calls)
# ---------------------------------------------------------------------------

def transcribe_local(
    audio_path: Path,
    model_dir: Path,
    model_size: str,
    device: str,
    *,
    diarize: bool = False,   # reserved; Phase 1 no-op
) -> str | None:
    """
    Transcribe audio using faster-whisper fully offline. No network calls.

    Raises LocalModelNotFoundError if the model is missing or faster-whisper
    is not installed. Returns None if the transcript is empty (caller treats
    as failure). Never raises other exceptions — transcription errors return None.
    diarize is reserved for Phase 2 and has no effect in Phase 1.
    """
    if diarize:
        log.warning("transcribe_local: diarize=True requested but Phase 1 has no diarization — ignored")

    model = get_local_model(model_dir, model_size, device)
    try:
        segments, info = model.transcribe(str(audio_path), beam_size=5)
        transcript = " ".join(seg.text.strip() for seg in segments).strip()
        log.info(
            "transcribe_local_ok filename=%r chars=%d lang=%r",
            audio_path.name, len(transcript), info.language,
        )
        return transcript or None
    except Exception as exc:
        log.error("transcribe_local_error filename=%r exc=%r", audio_path.name, exc)
        return None
