"""End-to-end tests: real models, real MySQL (demo data loaded), the real FastAPI app.

Skipped unless E2E=1. They read the same settings as the app (.env / environment):
LLAMA_MODEL_PATH, ASR_*, DB_*, so they run on an Apple Silicon Mac (Metal/MLX) and on
a Linux CI runner (CPU) without code changes.

    E2E=1 python -m pytest backend/tests/e2e -v
"""

import os

import pytest

if os.getenv("E2E") != "1":
    collect_ignore_glob = ["test_*.py"]


@pytest.fixture(scope="session")
def client():
    from fastapi.testclient import TestClient

    import main

    with TestClient(main.app) as c:  # runs the lifespan: loads ASR, LLM, TTS, connects MySQL
        status = c.get("/data_status").json()
        assert not status["test_mode"], "MySQL not reachable: the app fell back to TEST MODE"
        yield c
