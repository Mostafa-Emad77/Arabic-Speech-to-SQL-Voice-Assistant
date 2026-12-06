"""Unit tests for audio decoding and ASR backend selection (no models)."""

import numpy as np
import pytest

import speech

av = pytest.importorskip("av")


def _write_webm_opus(path, seconds=1.0, rate=48000):
    """Encode a sine tone the way a browser MediaRecorder would (WebM/Opus)."""
    with av.open(str(path), "w", format="webm") as container:
        stream = container.add_stream("libopus", rate=rate)
        stream.layout = "mono"
        t = np.arange(int(rate * seconds)) / rate
        pcm = (np.sin(2 * np.pi * 440 * t) * 12000).astype(np.int16)
        for i in range(0, len(pcm), 960):
            frame = av.AudioFrame.from_ndarray(pcm[i:i + 960].reshape(1, -1), format="s16", layout="mono")
            frame.rate = rate
            for packet in stream.encode(frame):
                container.mux(packet)
        for packet in stream.encode(None):
            container.mux(packet)


def test_decode_webm_opus_to_16k_mono(tmp_path):
    path = tmp_path / "rec.webm"
    _write_webm_opus(path, seconds=2.0)
    audio = speech.decode_audio(str(path))
    assert audio.dtype == np.float32
    assert abs(len(audio) / speech.SAMPLE_RATE - 2.0) < 0.1
    assert 0.1 < np.abs(audio).max() <= 1.0


def test_decode_ignores_file_extension(tmp_path):
    path = tmp_path / "rec.wav"  # WebM content behind a .wav name, as browsers sometimes send
    _write_webm_opus(path)
    assert speech.decode_audio(str(path)).size > 0


def test_transcribe_returns_empty_for_garbage(tmp_path):
    path = tmp_path / "bad.webm"
    path.write_bytes(b"not audio")
    assert speech.transcribe_audio(speech.Transcriber(backend="mlx", model="x"), str(path)) == ""


def test_transcribe_returns_empty_without_model(tmp_path):
    assert speech.transcribe_audio(None, str(tmp_path / "missing.webm")) == ""


def test_transcribe_uses_faster_whisper_backend(tmp_path):
    path = tmp_path / "rec.webm"
    _write_webm_opus(path)

    class Segment:
        def __init__(self, text):
            self.text = text

    class FakeWhisper:
        def transcribe(self, audio, language, beam_size):
            assert language == "ar" and audio.dtype == np.float32
            return [Segment(" كم عدد "), Segment("الموظفين؟ ")], None

    text = speech.transcribe_audio(speech.Transcriber(backend="faster-whisper", model=FakeWhisper()), str(path))
    assert text == "كم عدد الموظفين؟"


@pytest.mark.parametrize("value", ["mlx", "faster-whisper"])
def test_explicit_backend_is_respected(monkeypatch, value):
    monkeypatch.setenv("ASR_BACKEND", value)
    assert speech.resolve_asr_backend() == value


def test_auto_backend_off_apple_silicon(monkeypatch):
    monkeypatch.setenv("ASR_BACKEND", "auto")
    monkeypatch.setattr(speech, "is_apple_silicon", lambda: False)
    assert speech.resolve_asr_backend() == "faster-whisper"


def test_mlx_repo_mapping(monkeypatch):
    monkeypatch.delenv("ASR_MLX_MODEL", raising=False)
    monkeypatch.setenv("ASR_MODEL", "large-v3-turbo")
    assert speech.resolve_mlx_model_repo() == "mlx-community/whisper-large-v3-turbo"
