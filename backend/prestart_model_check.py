import argparse
import os
import sys
from pathlib import Path

from dotenv import load_dotenv

sys.path.insert(0, str(Path(__file__).resolve().parent))


def _load_env() -> None:
    project_root = Path(__file__).resolve().parent.parent
    load_dotenv(project_root / ".env")


def check_whisper_model(allow_download: bool) -> tuple[bool, str]:
    from speech import faster_whisper_settings, resolve_asr_backend, resolve_mlx_model_repo

    backend = resolve_asr_backend()

    if backend == "mlx":
        repo = resolve_mlx_model_repo()
        try:
            if not Path(repo).is_dir():
                from huggingface_hub import snapshot_download

                snapshot_download(repo_id=repo, local_files_only=not allow_download)
            import mlx.core as mx

            device = mx.default_device()
            return True, f"mlx-whisper model ready: {repo} (device={device})"
        except Exception as exc:
            hint = "" if allow_download else " (rerun with --allow-download on first setup)"
            return False, f"mlx-whisper model check failed: {exc}{hint}"

    model_name, device, compute_type = faster_whisper_settings()
    try:
        from faster_whisper import WhisperModel

        try:
            WhisperModel(
                model_name,
                device=device,
                compute_type=compute_type,
                local_files_only=not allow_download,
            )
        except TypeError:
            # Older faster-whisper releases may not support local_files_only.
            if not allow_download:
                return (
                    False,
                    "Installed faster-whisper does not support local_files_only; rerun with --allow-download.",
                )
            WhisperModel(model_name, device=device, compute_type=compute_type)

        return True, f"faster-whisper model ready: {model_name} ({device}, {compute_type})"
    except Exception as exc:
        return False, f"faster-whisper model check failed: {exc}"


def check_tts_model(allow_download: bool) -> tuple[bool, str]:
    lang = os.getenv("TTS_LANG", "ar")
    voice = os.getenv("TTS_VOICE", "M1")

    try:
        from supertonic import TTS

        tts = TTS(auto_download=allow_download)
        _ = tts.get_voice_style(voice_name=voice)
        return True, f"Supertonic TTS ready: voice={voice}, lang={lang}"
    except Exception as exc:
        return False, f"Supertonic TTS check failed: {exc}"


def check_llm_model() -> tuple[bool, str]:
    raw_path = os.getenv("LLAMA_MODEL_PATH", "").strip()
    if not raw_path:
        return False, "LLAMA_MODEL_PATH is not set (path to a local .gguf file)."

    model_path = Path(raw_path).expanduser()
    if not model_path.is_file():
        return False, f"GGUF model not found: {model_path}"

    try:
        import llama_cpp

        gpu_offload = getattr(llama_cpp, "llama_supports_gpu_offload", lambda: False)()
    except Exception as exc:
        return False, f"llama-cpp-python import failed: {exc}"

    # Actually open the model: llama.cpp rejects truncated/corrupt GGUF files
    # (e.g. an interrupted download) that a plain existence check would accept.
    try:
        llm = llama_cpp.Llama(model_path=str(model_path), n_ctx=256, n_gpu_layers=0, verbose=False)
        del llm
    except Exception as exc:
        return False, f"GGUF model failed to load (incomplete or corrupt download?): {model_path.name}: {exc}"

    if not gpu_offload:
        return True, f"llama.cpp model found: {model_path.name} (WARNING: no Metal GPU offload, will run on CPU)"
    return True, f"llama.cpp model ready: {model_path.name} (Metal GPU offload available)"


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Check ASR/TTS/LLM model availability before starting the backend."
    )
    parser.add_argument(
        "--allow-download",
        action="store_true",
        help="Allow model download during checks (useful on first setup).",
    )
    args = parser.parse_args()

    _load_env()

    print("Running model prestart checks...")
    whisper_ok, whisper_msg = check_whisper_model(allow_download=args.allow_download)
    print(("[OK] " if whisper_ok else "[FAIL] ") + whisper_msg)

    tts_ok, tts_msg = check_tts_model(allow_download=args.allow_download)
    print(("[OK] " if tts_ok else "[FAIL] ") + tts_msg)

    llm_ok, llm_msg = check_llm_model()
    print(("[OK] " if llm_ok else "[FAIL] ") + llm_msg)

    if whisper_ok and tts_ok and llm_ok:
        print("All model checks passed.")
        return 0

    print("Model checks failed. Fix issues above before starting backend.")
    return 1


if __name__ == "__main__":
    sys.exit(main())
