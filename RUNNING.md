# Running the Project

## macOS (Apple Silicon M1–M4)

On Apple Silicon the whole pipeline runs locally:

| Stage | Engine | Hardware |
|---|---|---|
| Speech → text | `mlx-whisper` | Apple GPU (MLX) |
| Text → SQL / answer | `llama-cpp-python` | Apple GPU (Metal) |
| Text → speech | Supertonic (ONNX Runtime) | CPU |

### 1) Start MySQL

```bash
brew services start mysql
```

### 2) Set up Python environment

Xcode Command Line Tools (`xcode-select --install`) and `cmake` are needed if `llama-cpp-python` builds from source; Metal is enabled by default on macOS.

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r backend/requirements.txt
```

If the prestart check reports that llama.cpp has no Metal offload, rebuild it:

```bash
CMAKE_ARGS="-DGGML_METAL=on" pip install --force-reinstall --no-cache-dir llama-cpp-python
```

### 3) Configure `.env`

```env
LLAMA_MODEL_PATH=~/models/your-instruct-model-q4_k_m.gguf
LLAMA_N_GPU_LAYERS=-1
ASR_BACKEND=auto
ASR_MODEL=large-v3-turbo
```

### 4) Start the backend

```bash
python backend/prestart_model_check.py --allow-download
python backend/main.py
```

### 5) Open the app
- http://127.0.0.1:5000 (allow microphone access in the browser)

---

## Windows / Linux (NVIDIA or CPU)

### 1) Start MySQL

```pwsh
Get-Service *mysql*
Start-Service MySQL97
```

### 2) Set up Python environment

```pwsh
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r backend/requirements.txt
```

ASR uses `faster-whisper` (`ASR_DEVICE=auto` picks CUDA when available). Set `LLAMA_MODEL_PATH` in `.env`; for an NVIDIA build of llama.cpp use `CMAKE_ARGS="-DGGML_CUDA=on"` when installing `llama-cpp-python`.

### 3) Start the backend

```pwsh
python backend/prestart_model_check.py --allow-download
python backend/main.py
```

Alternative: `uvicorn main:app --app-dir backend --host 127.0.0.1 --port 5000`

---

## Notes
- Configure values in `.env` before first run (`DB_*`, `LLAMA_*`, `ASR_*`, and limits).
- Re-run `pip install -r backend/requirements.txt` whenever dependencies change.
- Use `python backend/prestart_model_check.py` (without `--allow-download`) for strict local-cache validation only.
