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
        def __init__(self, text, no_speech_prob=0.01, avg_logprob=-0.2):
            self.text = text
            self.no_speech_prob = no_speech_prob
            self.avg_logprob = avg_logprob

    class FakeWhisper:
        def transcribe(self, audio, language, beam_size, vad_filter):
            assert language == "ar" and audio.dtype == np.float32 and vad_filter is True
            return [
                Segment(" كم عدد "),
                Segment("ترجمة نانسي قنقر", no_speech_prob=0.95),  # typical Whisper silence hallucination
                Segment("الموظفين؟ "),
            ], None

    text = speech.transcribe_audio(speech.Transcriber(backend="faster-whisper", model=FakeWhisper()), str(path))
    assert text == "كم عدد الموظفين؟"


def test_silent_audio_never_reaches_the_model(tmp_path):
    import wave

    path = tmp_path / "silence.wav"
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(b"\x00\x00" * 16000)

    class MustNotRun:
        def transcribe(self, *args, **kwargs):
            raise AssertionError("model called on silence")

    assert speech.transcribe_audio(speech.Transcriber(backend="faster-whisper", model=MustNotRun()), str(path)) == ""


@pytest.mark.parametrize(
    "no_speech_prob, avg_logprob, dropped",
    [(0.1, -0.3, False), (0.7, -0.5, False), (0.7, -1.5, True), (0.95, -0.2, True), (None, None, False)],
)
def test_no_speech_rule(no_speech_prob, avg_logprob, dropped):
    assert speech._is_no_speech(no_speech_prob, avg_logprob) is dropped


def test_mlx_backend_drops_no_speech_segments(tmp_path, monkeypatch):
    import sys
    import types

    path = tmp_path / "rec.webm"
    _write_webm_opus(path)
    fake = types.SimpleNamespace(
        transcribe=lambda audio, path_or_hf_repo, language: {
            "segments": [
                {"text": " كم عدد الطلبات؟", "no_speech_prob": 0.02, "avg_logprob": -0.3},
                {"text": " اشتركوا في القناة", "no_speech_prob": 0.97, "avg_logprob": -0.4},
            ]
        }
    )
    monkeypatch.setitem(sys.modules, "mlx_whisper", fake)
    assert speech.transcribe_audio(speech.Transcriber(backend="mlx", model="repo"), str(path)) == "كم عدد الطلبات؟"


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
