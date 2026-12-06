"""End-to-end: real ASR/LLM/TTS models, real MySQL with demo data, real HTTP endpoints.

Answer accuracy is measured by execution: the generated SQL and a reference SQL are both
run, and the results compared. Extra columns (e.g. Arabic and English names) and column
order don't count against the model; wrong rows or values do.

Environment:
  E2E_MIN_ACCURACY   fail the accuracy test below this fraction (default 0 = report only)
  E2E_RESULTS_PATH   where to write per-question results as JSON (default e2e_results.json)
  GITHUB_STEP_SUMMARY  set by GitHub Actions; a score table is appended to the job summary
"""

import base64
import json
import os
import time
from collections import Counter
from datetime import date, datetime
from decimal import Decimal
from itertools import permutations
from pathlib import Path

import pytest

QUESTIONS = json.loads((Path(__file__).parent / "eval_questions.json").read_text(encoding="utf-8"))


def sse_events(response):
    return [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]


def ask(client, text):
    started = time.time()
    events = sse_events(client.post("/process_text", data={"text": text}))
    sql_event = next((e for e in events if e["type"] == "sql"), {})
    return {
        "sql": sql_event.get("sql"),
        "metadata": sql_event.get("metadata") or {},
        "answer": "".join(e["text"] for e in events if e["type"] == "chunk"),
        "error": next((e["error"] for e in events if e["type"] == "error"), None),
        "seconds": round(time.time() - started, 1),
    }


# ── result comparison ──


def _norm(value):
    if value is None:
        return None
    if isinstance(value, (Decimal, float, int)) and not isinstance(value, bool):
        return round(float(value), 2)
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    return str(value).strip()


def results_match(expected, generated, ordered=False):
    """True if every expected column appears in the generated result with the same rows."""
    if expected is None or generated is None or len(expected) != len(generated):
        return False
    if not expected:
        return True
    exp = [tuple(_norm(v) for v in row) for row in expected]
    gen = [tuple(_norm(v) for v in row) for row in generated]
    n_exp, n_gen = len(exp[0]), len(gen[0])
    if n_gen < n_exp:
        return False
    for cols in permutations(range(n_gen), n_exp):  # which generated column holds each expected one
        projected = [tuple(row[c] for c in cols) for row in gen]
        if (projected == exp) if ordered else (Counter(projected) == Counter(exp)):
            return True
    return False


def run_sql(sql):
    import database

    conn = database.connect_to_db()
    try:
        rows, _, meta = database.execute_query_with_metadata(conn, sql, max_rows=1000, enable_csv_export=False)
        return rows, meta.get("error")
    finally:
        conn.close()


# ── tests ──


def test_models_and_database_ready(client):
    status = client.get("/data_status").json()
    assert status["source"] == "demo" and not status["test_mode"]
    assert len(status["suggestions"]) == 3


def test_answer_accuracy(client):
    results = []
    for q in QUESTIONS:
        out = ask(client, q["question"])
        expected, _ = run_sql(q["expected_sql"])
        generated, gen_error = run_sql(out["sql"]) if out["sql"] else (None, out["error"])
        correct = results_match(expected, generated, ordered=q.get("ordered", False))
        results.append({**q, **out, "correct": correct, "sql_error": gen_error})
        print(f"[{'PASS' if correct else 'FAIL'}] {q['id']} ({out['seconds']}s): {' '.join((out['sql'] or '').split())}")

    correct = sum(r["correct"] for r in results)
    accuracy = correct / len(results)
    _write_report(results, accuracy)

    assert all(r["answer"] or r["error"] for r in results), "a question produced no answer at all"
    min_accuracy = float(os.getenv("E2E_MIN_ACCURACY", "0"))
    assert accuracy >= min_accuracy, f"accuracy {accuracy:.0%} below required {min_accuracy:.0%}"


def _write_report(results, accuracy):
    Path(os.getenv("E2E_RESULTS_PATH", "e2e_results.json")).write_text(
        json.dumps({"accuracy": accuracy, "model": os.getenv("LLAMA_MODEL_PATH"), "results": results},
                   ensure_ascii=False, indent=2, default=str),
        encoding="utf-8",
    )
    summary = os.getenv("GITHUB_STEP_SUMMARY")
    if not summary:
        return
    model = Path(os.getenv("LLAMA_MODEL_PATH", "?")).name
    lines = [
        f"## Text-to-SQL accuracy: {accuracy:.0%} ({sum(r['correct'] for r in results)}/{len(results)})",
        f"Model: `{model}`",
        "",
        "| | Question | Time | Generated SQL |",
        "|---|---|---|---|",
    ]
    for r in results:
        sql = " ".join((r["sql"] or r["error"] or "").split()).replace("|", "\\|")
        lines.append(f"| {'✅' if r['correct'] else '❌'} | {r['question']} | {r['seconds']}s | `{sql}` |")
    with open(summary, "a", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n\n")


def test_voice_round_trip(client):
    """Supertonic speaks a question, Whisper transcribes it, and the pipeline answers it."""
    question = "كم عدد الموظفين؟"
    tts = client.post("/text_to_speech", data={"text": question})
    assert tts.status_code == 200, tts.text
    wav_b64 = tts.json()["audio"]
    assert base64.b64decode(wav_b64)[:4] == b"RIFF"

    events = sse_events(client.post("/process_audio", data={"audio": wav_b64}))
    sql_event = next(e for e in events if e["type"] == "sql")
    assert "الموظفين" in sql_event["input"], f"transcript: {sql_event['input']!r}"
    assert "".join(e["text"] for e in events if e["type"] == "chunk")
    rows, _ = run_sql(sql_event["sql"])
    assert rows == [(27,)]


def test_silence_is_rejected_before_the_llm(client):
    import io
    import wave

    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(b"\x00\x00" * 8000)
    r = client.post("/process_audio", data={"audio": base64.b64encode(buf.getvalue()).decode()})
    assert r.status_code == 422


def test_large_result_and_csv_export(client):
    # Names the table explicitly: this tests truncation + export, not the model's join skills
    # (a vague "all order items" made small models invent joins).
    out = ask(client, "أظهر جميع الصفوف من جدول order_items")
    meta = out["metadata"]
    assert meta.get("overflow") and meta.get("export_token"), f"SQL: {out['sql']}"
    csv = client.post("/export_csv", data={"token": meta["export_token"]})
    assert csv.status_code == 200
    assert len(csv.text.strip().splitlines()) - 1 == 216  # all order items, not just the first 200
    assert client.post("/export_csv", data={"token": "forged"}).status_code == 404


def test_upload_query_and_reset(client):
    bad = client.post("/upload_data", files=[("files", ("x.txt", b"nope", "text/plain"))])
    assert bad.status_code == 400
    assert ask(client, "كم عدد الأقسام؟")["sql"], "app broken after a failed upload"

    csv = "المدينة,عدد_السكان,تاريخ_التحديث\nالرياض,7700000,01/03/2025\nجدة,4700000,15/03/2025\n"
    up = client.post("/upload_data", files=[("files", ("مدن.csv", csv.encode(), "text/csv"))])
    assert up.status_code == 200, up.text
    assert up.json()["tables"] == ["مدن"]
    status = client.get("/data_status").json()
    assert status["source"] == "uploaded" and status["suggestions"]

    out = ask(client, "ما هي المدينة الأكبر من حيث عدد السكان؟")
    assert "الرياض" in out["answer"], out

    reset = client.post("/reset_data").json()
    assert reset["source"] == "demo"
    rows, _ = run_sql("SELECT COUNT(*) FROM employees")
    assert rows == [(27,)]
