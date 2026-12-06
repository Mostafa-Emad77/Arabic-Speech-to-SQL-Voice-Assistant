"""Unit tests for sql_engine: SQL extraction/repair, streaming, and NL answers (no real model)."""

import threading
import time

import pytest

import sql_engine as se

SCHEMA = """\
CREATE TABLE `عملاء` (
    `رقم` int NOT NULL PRIMARY KEY,
    `الاسم` varchar(100) NOT NULL
);

CREATE TABLE `employees` (
    `employee_id` int NOT NULL PRIMARY KEY,
    `department_id` int NOT NULL REFERENCES `departments`(`department_id`)
);"""


class FakeLLM:
    """Stands in for llama_cpp.Llama: returns canned text, streamed token by token."""

    def __init__(self, tokens, fail_after=None):
        self.tokens = tokens
        self.fail_after = fail_after
        self.calls = []

    def create_chat_completion(self, messages, stream=False, **kwargs):
        self.calls.append(messages)
        if not stream:
            return {"choices": [{"message": {"content": "".join(self.tokens)}}]}
        return self._stream()

    def _stream(self):
        for i, tok in enumerate(self.tokens):
            if self.fail_after is not None and i >= self.fail_after:
                raise RuntimeError("model crashed")
            yield {"choices": [{"delta": {"content": tok}}]}


@pytest.fixture
def fake_llm(monkeypatch):
    def install(tokens, fail_after=None):
        llm = FakeLLM(tokens, fail_after)
        monkeypatch.setattr(se, "_require_llm", lambda: llm)
        return llm

    return install


# ── SQL extraction ──


@pytest.mark.parametrize(
    "response, expected",
    [
        ("```sql\nSELECT 1\n```", "SELECT 1"),
        ("Here you go:\n```SQL\nSELECT * FROM t\n```\nDone.", "SELECT * FROM t"),
        ("SELECT a FROM t;\nExplanation...", "SELECT a FROM t;"),
        # Prompt ends with an opening fence, so the model may emit only the closing one
        ("SELECT a FROM t\n```", "SELECT a FROM t"),
    ],
)
def test_extract_sql(response, expected):
    assert se._extract_sql(response) == expected


# ── SQL repair ──


def test_repair_removes_added_arabic_article():
    assert se._repair_schema_identifier_variants("SELECT * FROM العملاء", SCHEMA) == "SELECT * FROM عملاء"
    assert se._repair_schema_identifier_variants("SELECT * FROM `العملاء`", SCHEMA) == "SELECT * FROM `عملاء`"


def test_repair_keeps_correct_names():
    sql = "SELECT * FROM عملاء"
    assert se._repair_schema_identifier_variants(sql, SCHEMA) == sql


def test_repair_only_full_group_by_adds_missing_column():
    sql = "SELECT d.name, COUNT(*) FROM e JOIN d ON e.dept_id = d.id GROUP BY e.dept_id"
    repaired = se._repair_only_full_group_by(sql)
    group_by = repaired.upper().split("GROUP BY")[1]
    assert "D.NAME" in group_by and "E.DEPT_ID" in group_by


def test_repair_aggregate_order_by_adds_group_by():
    repaired = se._repair_aggregate_order_by("SELECT name FROM t ORDER BY COUNT(*) DESC")
    assert "GROUP BY name" in repaired


def test_repair_leaves_valid_sql_alone():
    sql = "SELECT name, COUNT(*) FROM t GROUP BY name"
    assert se._post_process_sql(sql, SCHEMA) == sql


# ── SQL generation ──


def test_text_to_sql_rejects_unsafe_sql(fake_llm):
    fake_llm(["```sql\nDELETE FROM employees\n```"])
    with pytest.raises(RuntimeError, match="safety validation"):
        se.text_to_sql("احذف الموظفين", SCHEMA)


def test_get_sql_query_includes_error_feedback(fake_llm):
    llm = fake_llm(["```sql\nSELECT 1\n```"])
    se.get_sql_query(SCHEMA, "سؤال", previous_sql="SELECT bad", previous_error="Unknown column 'bad'")
    messages = llm.calls[0]
    assert messages[2] == {"role": "assistant", "content": "```sql\nSELECT bad\n```"}
    assert "Unknown column 'bad'" in messages[3]["content"]


def test_get_sql_query_without_feedback_has_two_messages(fake_llm):
    llm = fake_llm(["```sql\nSELECT 1\n```"])
    se.get_sql_query(SCHEMA, "سؤال")
    assert len(llm.calls[0]) == 2


def test_generate_resp_strips_think_block(fake_llm):
    fake_llm(["<think>reasoning</think>\n", "الجواب"])
    assert se.generate_resp([]) == "الجواب"


# ── Streaming ──


@pytest.mark.parametrize(
    "tokens, expected",
    [
        (["<th", "ink>hidden", "</thi", "nk>\n\nمرحبا ", "5000"], "مرحبا 5000"),
        (["no think ", "a < b ", "end"], "no think a < b end"),
        (["مرحبا", "<think>x</think>", "عالم"], "مرحباعالم"),
    ],
)
def test_stream_filters_think_tags_split_across_tokens(fake_llm, tokens, expected):
    fake_llm(tokens)
    assert "".join(se.generate_resp_stream([])) == expected


def test_stream_releases_lock_when_client_disconnects(fake_llm):
    fake_llm(["a "] * 1000)
    stream = se.generate_resp_stream([])
    next(stream)
    stream.close()  # client went away after the first token
    acquired = se._llm_lock.acquire(timeout=5)
    assert acquired, "model lock still held after the consumer stopped"
    se._llm_lock.release()


def test_slow_consumer_does_not_block_other_requests(fake_llm):
    fake_llm(["x "] * 50)
    stream = se.generate_resp_stream([])
    next(stream)  # consumer reads one token, then stalls
    deadline = time.time() + 5
    while time.time() < deadline:  # generation finishes in the worker thread anyway
        if se._llm_lock.acquire(blocking=False):
            se._llm_lock.release()
            break
        time.sleep(0.01)
    else:
        pytest.fail("lock held while the consumer was stalled")
    stream.close()


# ── Natural-language answer ──


def test_nl_answer_converts_numbers(fake_llm):
    fake_llm(["عدد الموظفين ", "هو ", "27"])
    answer = "".join(se.generate_natural_response_stream("كم؟", [(27,)], ["count"]))
    assert answer == "عدد الموظفين هو سبعة و عشرون"


def test_nl_answer_no_duplicate_on_mid_stream_failure(fake_llm):
    fake_llm(["جزء ", "من ", "الإجابة ", "ثم"], fail_after=2)
    answer = "".join(se.generate_natural_response_stream("سؤال", [("x",)], ["col"]))
    assert answer == "جزء من "
    assert "وجدت النتائج" not in answer  # structured fallback not appended


def test_nl_answer_falls_back_when_model_fails_immediately(fake_llm):
    fake_llm(["never"], fail_after=0)
    answer = "".join(se.generate_natural_response_stream("سؤال", [("قيمة",)], ["col"]))
    assert answer.startswith("وجدت النتائج التالية")


def test_nl_answer_for_error_and_empty_results():
    assert "".join(se.generate_natural_response_stream("س", None, None)) == "حدث خطأ أثناء تنفيذ الاستعلام."
    assert "".join(se.generate_natural_response_stream("س", [], ["c"])) == "لم أجد أي نتائج لهذا الاستعلام."


def test_nl_prompt_truncates_rows():
    rows = [(i,) for i in range(100)]
    messages = se._build_nl_messages("س", rows, ["n"], {"overflow": True, "returned_rows": 100})
    content = messages[1]["content"]
    assert "(يُعرض 30 من أصل 100+ صف)" in content
    assert "\n99" not in content
