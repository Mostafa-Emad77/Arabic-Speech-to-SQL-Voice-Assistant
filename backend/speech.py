"""Arabic speech recognition.

Backends:
- ``mlx``: mlx-whisper on Apple Silicon (runs on the M-series GPU via MLX/Metal).
- ``faster-whisper``: CTranslate2 (CUDA on NVIDIA, CPU elsewhere).

``ASR_BACKEND=auto`` (default) picks ``mlx`` on Apple Silicon when available,
otherwise ``faster-whisper``.
"""

import logging
import os
import platform
import sys
import threading
from dataclasses import dataclass
from typing import Any

import numpy as np

logger = logging.getLogger(__name__)

SAMPLE_RATE = 16000

# Hugging Face repos for MLX-converted Whisper weights
_MLX_MODEL_REPOS = {
    "large-v3-turbo": "mlx-community/whisper-large-v3-turbo",
    "large-v3": "mlx-community/whisper-large-v3-mlx",
    "medium": "mlx-community/whisper-medium-mlx",
    "small": "mlx-community/whisper-small-mlx",
    "base": "mlx-community/whisper-base-mlx",
    "tiny": "mlx-community/whisper-tiny-mlx",
}

# MLX and CTranslate2 models are not safe to drive from several threads at once.
_asr_lock = threading.Lock()


@dataclass
class Transcriber:
    backend: str
    model: Any  # WhisperModel for faster-whisper, HF repo / local path for mlx


def is_apple_silicon() -> bool:
    return sys.platform == "darwin" and platform.machine() == "arm64"


def resolve_asr_backend() -> str:
    requested = os.getenv("ASR_BACKEND", "auto").strip().lower()
    if requested in {"mlx", "faster-whisper"}:
        return requested
    if is_apple_silicon():
        try:
            import mlx_whisper  # noqa: F401

            return "mlx"
        except ImportError:
            logger.warning("Apple Silicon detected but mlx-whisper is not installed; using faster-whisper on CPU.")
    return "faster-whisper"


def resolve_mlx_model_repo() -> str:
    explicit = os.getenv("ASR_MLX_MODEL", "").strip()
    if explicit:
        return os.path.expanduser(explicit)
    model_name = os.getenv("ASR_MODEL", "large-v3-turbo").strip()
    return _MLX_MODEL_REPOS.get(model_name, model_name)


def faster_whisper_settings() -> tuple[str, str, str]:
    model_name = os.getenv("ASR_MODEL", "large-v3-turbo")
    # "auto" → CUDA when present, else CPU (CTranslate2 has no Metal backend)
    device = os.getenv("ASR_DEVICE", "auto")
    compute_type = os.getenv("ASR_COMPUTE_TYPE", "default")
    return model_name, device, compute_type


def decode_audio(path: str) -> np.ndarray:
    """Decode any container/codec (webm/opus, wav, mp3...) to 16 kHz mono float32 via PyAV (no ffmpeg CLI)."""
    import av

    chunks: list[np.ndarray] = []
    resampler = av.AudioResampler(format="s16", layout="mono", rate=SAMPLE_RATE)
    with av.open(path) as container:
        stream = next((s for s in container.streams if s.type == "audio"), None)
        if stream is None:
            raise ValueError("No audio stream found")
        for frame in container.decode(stream):
            for out in resampler.resample(frame):
                chunks.append(out.to_ndarray().reshape(-1))
        for out in resampler.resample(None):  # flush
            chunks.append(out.to_ndarray().reshape(-1))

    if not chunks:
        return np.zeros(0, dtype=np.float32)
    return np.concatenate(chunks).astype(np.float32) / 32768.0


def initialize_asr_model() -> Transcriber | None:
    backend = resolve_asr_backend()

    if backend == "mlx":
        repo = resolve_mlx_model_repo()
        logger.info("Loading mlx-whisper ASR model %s (Apple GPU)...", repo)
        try:
            import mlx_whisper

            # Warm up: loads weights into MLX now instead of on the first request.
            mlx_whisper.transcribe(np.zeros(SAMPLE_RATE, dtype=np.float32), path_or_hf_repo=repo, language="ar")
            return Transcriber(backend="mlx", model=repo)
        except Exception as e:
            logger.error("Error loading mlx-whisper model: %s", e)
            return None

    model_name, device, compute_type = faster_whisper_settings()
    logger.info("Loading faster-whisper ASR model %s (%s, %s)...", model_name, device, compute_type)
    try:
        from faster_whisper import WhisperModel

        return Transcriber(
            backend="faster-whisper",
            model=WhisperModel(model_name, device=device, compute_type=compute_type),
        )
    except Exception as e:
        logger.error("Error loading faster-whisper model: %s", e)
        return None


def _min_rms() -> float:
    try:
        return float(os.getenv("ASR_MIN_RMS", "0.002"))  # ≈ -54 dBFS; real speech is far louder
    except ValueError:
        return 0.002


def is_silent(audio: np.ndarray) -> bool:
    """True for audio too quiet to contain speech (Whisper invents text for silence)."""
    return audio.size == 0 or float(np.sqrt(np.mean(np.square(audio)))) < _min_rms()


def _is_no_speech(no_speech_prob: float | None, avg_logprob: float | None) -> bool:
    """Whisper's own silence rule (no_speech_prob > 0.6 and low confidence), plus a near-certain cutoff."""
    nsp = no_speech_prob or 0.0
    logprob = avg_logprob if avg_logprob is not None else 0.0
    return (nsp > 0.6 and logprob < -1.0) or nsp > 0.9


def transcribe_audio(transcriber: Transcriber | None, audio_file: str) -> str:
    """Return the transcript, or "" when nothing could be recognized (caller reports the error)."""
    try:
        if transcriber is None:
            return ""

        audio = decode_audio(audio_file)
        if is_silent(audio):
            logger.info("Audio is silent; skipping transcription.")
            return ""

        with _asr_lock:
            if transcriber.backend == "mlx":
                import mlx_whisper

                # mlx-whisper decodes greedily (no beam search support)
                result = mlx_whisper.transcribe(audio, path_or_hf_repo=transcriber.model, language="ar")
                parts = [
                    (seg.get("text") or "").strip()
                    for seg in result.get("segments", [])
                    if not _is_no_speech(seg.get("no_speech_prob"), seg.get("avg_logprob"))
                ]
            else:
                beam_size = int(os.getenv("ASR_BEAM_SIZE", "5"))
                segments, _ = transcriber.model.transcribe(
                    audio,
                    language="ar",
                    beam_size=beam_size,
                    vad_filter=os.getenv("ASR_VAD", "true").strip().lower() in {"1", "true", "yes", "on"},
                )
                parts = [
                    (segment.text or "").strip()
                    for segment in segments
                    if not _is_no_speech(getattr(segment, "no_speech_prob", None), getattr(segment, "avg_logprob", None))
                ]

        return " ".join(p for p in parts if p).strip()
    except Exception as e:
        logger.error("Error in transcription: %s", e)
        return ""
