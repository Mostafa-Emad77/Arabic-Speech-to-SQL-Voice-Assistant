import logging
import os
import queue
import re
import threading
from pathlib import Path
from typing import Any, Iterator

from sqlglot import exp, parse_one

from database import validate_read_only_sql

logger = logging.getLogger(__name__)

system_message = (
    "You are an Arabic text-to-SQL assistant for MySQL. "
    "Convert the user's Arabic request into one valid read-only SQL query using the provided schema.\n"
    "Rules:\n"
    "- Use table and column names EXACTLY as they appear in the schema — character for character. "
    "Do NOT add, remove, or alter any characters, including Arabic definite articles (ال). "
    "For example, if the schema has a table named عملاء, never write العملاء.\n"
    "- Use only tables and columns that exist in the provided schema.\n"
    "- When name columns exist in Arabic and English, prefer Arabic name columns for matching and filtering.\n"
    "- Keep Arabic filter values exactly as provided by the user; do not translate literals.\n"
    "- Use the correct joins based on key relationships in the schema.\n"
    "- For aggregate ranking questions, obey MySQL ONLY_FULL_GROUP_BY: every non-aggregate expression in SELECT "
    "must appear exactly in GROUP BY. Do not group only by an ID while selecting a name unless the name is also "
    "included in GROUP BY.\n"
    "- Return SQL only, without explanations or markdown.\n"
)


# ────────────── llama.cpp (Metal / Apple Silicon) ──────────────

_TRUE = {"1", "true", "yes", "on"}

_llm: Any | None = None
# llama.cpp contexts are not thread-safe; FastAPI runs sync endpoints in a thread pool.
_llm_lock = threading.Lock()


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)).strip())
    except ValueError:
        return default


def get_llama_model_path() -> Path:
    raw = os.getenv("LLAMA_MODEL_PATH", "").strip()
    if not raw:
        raise RuntimeError("LLAMA_MODEL_PATH is not set. Point it at a local .gguf model file.")
    return Path(raw).expanduser()


def _generation_options() -> dict[str, Any]:
    return {
        "temperature": 0.1,
        "top_p": 0.8,
        "max_tokens": _env_int("LLAMA_MAX_TOKENS", 1024),
    }


def _enable_prompt_cache(llm: Any) -> None:
    """Keep processed prompt states in RAM so the schema isn't re-read for every question.

    Each question runs two prompts (SQL generation, then the spoken answer), so the
    schema prompt would otherwise be evicted between questions. With the cache, the
    longest matching prefix (system prompt + schema) is restored instead of recomputed:
    measured on an M4, ~1,850 schema tokens went from 10.3 s to 0.5 s.
    """
    cache_mb = _env_int("LLAMA_PROMPT_CACHE_MB", 2048)
    if cache_mb <= 0:
        logger.info("llama.cpp prompt cache disabled.")
        return
    try:
        from llama_cpp import LlamaRAMCache

        llm.set_cache(LlamaRAMCache(capacity_bytes=cache_mb * 1024 * 1024))
        logger.info("llama.cpp prompt cache enabled (%d MB).", cache_mb)
    except Exception as e:
        logger.warning("Could not enable llama.cpp prompt cache: %s", e)


def load_llm() -> Any | None:
    """Load the GGUF model once, offloading all layers to the Apple GPU via Metal."""
    global _llm
    if _llm is not None:
        return _llm

    try:
        from llama_cpp import Llama

        model_path = get_llama_model_path()
        if not model_path.is_file():
            raise FileNotFoundError(f"GGUF model not found: {model_path}")

        n_threads = _env_int("LLAMA_N_THREADS", 0) or None  # None → llama.cpp picks
        n_gpu_layers = _env_int("LLAMA_N_GPU_LAYERS", -1)
        logger.info(
            "Loading llama.cpp model from %s (%s)...",
            model_path,
            "CPU only" if n_gpu_layers == 0 else "GPU offload",
        )
        _llm = Llama(
            model_path=str(model_path),
            n_gpu_layers=n_gpu_layers,  # -1 = all layers on the GPU (Metal on Apple Silicon)
            n_ctx=_env_int("LLAMA_N_CTX", 8192),
            n_batch=_env_int("LLAMA_N_BATCH", 512),
            n_threads=n_threads,
            flash_attn=os.getenv("LLAMA_FLASH_ATTN", "true").strip().lower() in _TRUE,
            chat_format=os.getenv("LLAMA_CHAT_FORMAT", "").strip() or None,  # None → use GGUF template
            verbose=os.getenv("LLAMA_VERBOSE", "false").strip().lower() in _TRUE,
        )
        _enable_prompt_cache(_llm)
        logger.info("llama.cpp model loaded.")
        return _llm
    except Exception as e:
        logger.error("Error loading llama.cpp model: %s", e)
        _llm = None
        return None


def _require_llm() -> Any:
    llm = load_llm()
    if llm is None:
        raise RuntimeError("llama.cpp model is not loaded (check LLAMA_MODEL_PATH and logs).")
    return llm


_THINK_BLOCK = re.compile(r"<think>.*?</think>\s*", re.DOTALL | re.IGNORECASE)


def _strip_think(text: str) -> str:
    """Remove reasoning blocks emitted by thinking models (e.g. Qwen3)."""
    text = _THINK_BLOCK.sub("", text)
    # Unterminated block (hit max_tokens mid-thought) → drop the rest
    idx = text.lower().find("<think>")
    return text[:idx] if idx >= 0 else text


def generate_resp(messages: list[dict[str, str]]) -> str:
    llm = _require_llm()
    try:
        with _llm_lock:
            response = llm.create_chat_completion(messages=messages, stream=False, **_generation_options())
    except Exception as exc:
        raise RuntimeError(f"llama.cpp completion failed: {exc}") from exc

    content = response.get("choices", [{}])[0].get("message", {}).get("content") or ""
    content = _strip_think(content).strip()
    if not content:
        raise RuntimeError("llama.cpp response did not include message content")
    return content


_STREAM_END = object()


def _raw_stream(messages: list[dict[str, str]]) -> Iterator[str]:
    """Yield completion deltas produced by a worker thread that owns the model lock.

    The lock is held only while tokens are being generated, never while waiting for the
    HTTP client to read them, so a slow client can't block other users. If the consumer
    goes away (client disconnect), generation is cancelled at the next token.
    """
    llm = _require_llm()
    out: queue.Queue = queue.Queue()
    cancel = threading.Event()

    def worker() -> None:
        try:
            with _llm_lock:
                for part in llm.create_chat_completion(messages=messages, stream=True, **_generation_options()):
                    if cancel.is_set():
                        break
                    delta = part.get("choices", [{}])[0].get("delta", {}).get("content")
                    if delta:
                        out.put(delta)
        except Exception as exc:  # forwarded to the consumer
            out.put(exc)
        finally:
            out.put(_STREAM_END)

    threading.Thread(target=worker, name="llm-stream", daemon=True).start()
    try:
        while True:
            item = out.get()
            if item is _STREAM_END:
                return
            if isinstance(item, Exception):
                raise RuntimeError(f"llama.cpp streaming completion failed: {item}") from item
            yield item
    finally:
        cancel.set()


def generate_resp_stream(messages: list[dict[str, str]]) -> Iterator[str]:
    in_think = False
    pending = ""
    for delta in _raw_stream(messages):
        pending += delta
        # Filter <think>…</think> spans that may be split across tokens
        while pending:
            if in_think:
                end = pending.lower().find("</think>")
                if end < 0:
                    pending = pending[-8:]  # keep a tail in case the tag is split
                    break
                pending = pending[end + len("</think>"):].lstrip()
                in_think = False
            else:
                start = pending.lower().find("<think>")
                if start >= 0:
                    if start:
                        yield pending[:start]
                    pending = pending[start + len("<think>"):]
                    in_think = True
                    continue
                # Hold back a possible partial "<think" at the end
                lt = pending.rfind("<")
                if lt >= 0 and "<think>".startswith(pending[lt:].lower()):
                    if lt:
                        yield pending[:lt]
                    pending = pending[lt:]
                else:
                    yield pending
                    pending = ""
                break
    if pending and not in_think:
        yield pending


def _schema_table_names(db_schema: str) -> set[str]:
    return set(re.findall(r"CREATE\s+TABLE\s+`?([^`\s(]+)`?\s*\(", db_schema, re.IGNORECASE))


def _repair_schema_identifier_variants(sql_query: str, db_schema: str) -> str:
    table_names = _schema_table_names(db_schema)
    repaired = sql_query

    for table_name in sorted(table_names, key=len, reverse=True):
        if table_name.startswith("ال"):
            continue

        article_variant = f"ال{table_name}"
        repaired = re.sub(
            rf"`{re.escape(article_variant)}`",
            f"`{table_name}`",
            repaired,
        )
        repaired = re.sub(
            rf"(?<![\w\u0600-\u06FF`]){re.escape(article_variant)}(?![\w\u0600-\u06FF`])",
            table_name,
            repaired,
        )

    return repaired


def _repair_only_full_group_by(sql_query: str) -> str:
    try:
        stmt = parse_one(sql_query, read="mysql")
    except Exception:
        return sql_query

    if not isinstance(stmt, exp.Select):
        return sql_query

    group = stmt.args.get("group")
    if not group:
        return sql_query

    group_sqls = {e.sql(dialect="mysql").lower() for e in group.expressions}
    missing = []

    for item in stmt.expressions:
        inner = item.this if isinstance(item, exp.Alias) else item
        if isinstance(inner, (exp.Star, exp.Literal, exp.Boolean, exp.Null)):
            continue
        if inner.find(exp.AggFunc):
            continue
        key = inner.sql(dialect="mysql").lower()
        if key and key not in group_sqls:
            missing.append(inner.copy())
            group_sqls.add(key)

    if not missing:
        return sql_query

    for expr in missing:
        group.append("expressions", expr)

    try:
        return stmt.sql(dialect="mysql")
    except Exception:
        return sql_query


def _repair_aggregate_order_by(sql_query: str) -> str:
    try:
        stmt = parse_one(sql_query, read="mysql")
    except Exception:
        return sql_query

    if not isinstance(stmt, exp.Select):
        return sql_query
    if stmt.args.get("group"):
        return sql_query

    order = stmt.args.get("order")
    if not order or not order.find(exp.AggFunc):
        return sql_query

    group_cols = []
    for item in stmt.expressions:
        inner = item.this if isinstance(item, exp.Alias) else item
        if isinstance(inner, (exp.Star, exp.Literal, exp.Boolean, exp.Null)):
            continue
        if inner.find(exp.AggFunc):
            continue
        group_cols.append(inner.copy())

    if not group_cols:
        return sql_query

    stmt.set("group", exp.Group(expressions=group_cols))
    try:
        return stmt.sql(dialect="mysql")
    except Exception:
        return sql_query


def _post_process_sql(sql_query: str, db_schema: str) -> str:
    repaired = _repair_schema_identifier_variants(sql_query, db_schema)
    repaired = _repair_aggregate_order_by(repaired)
    return _repair_only_full_group_by(repaired)


_SQL_STYLE_RULES = (
    "\n"
    "Additional SQL style constraints:\n"
    "- Generate exactly one SELECT statement.\n"
    "- Prefer explicit JOIN conditions when multiple tables are used; follow the REFERENCES clauses in the schema.\n"
    "- Use the sample rows in the schema to see what each column actually contains (names vs IDs, value formats).\n"
    "- Use LIMIT only when the user asks for top/first/few records or when ordering by rank.\n"
    "- Never use aggregate functions (COUNT, SUM, AVG, MIN, MAX) in ORDER BY without a GROUP BY clause.\n"
    "- Always include GROUP BY when mixing aggregate and non-aggregate columns in SELECT.\n"
    "- For 'lowest/highest/top/bottom N' queries, use ORDER BY column ASC/DESC LIMIT N. "
    "Never use nested subqueries like WHERE x < (SELECT MIN(x) ...).\n"
    "- Keep queries simple and flat. Avoid deeply nested subqueries when ORDER BY + LIMIT achieves the same result."
)


def _extract_sql(response: str) -> str:
    match = re.search(r"```(?:sql)?\s*(.*?)\s*```", response, re.DOTALL | re.IGNORECASE)
    if match:
        return match.group(1).strip()
    sql_match = re.search(r"\b(SELECT|WITH)\b.*?;", response, re.DOTALL | re.IGNORECASE)
    if sql_match:
        return sql_match.group(0).strip()
    # The prompt ends with an opening ```SQL fence, so the model may only emit the closing one
    return re.sub(r"^```(?:sql)?|```$", "", response.strip(), flags=re.IGNORECASE).strip()


def get_sql_query(
    db_schema: str,
    arabic_query: str,
    previous_sql: str | None = None,
    previous_error: str | None = None,
) -> str:
    instruction_message = "\n".join(
        [
            "## DB-Schema:",
            db_schema,
            "",
            "## User-Prompt:",
            arabic_query,
            "# Output SQL:",
            "```SQL",
        ]
    )

    messages = [
        {"role": "system", "content": system_message + _SQL_STYLE_RULES},
        {"role": "user", "content": instruction_message},
    ]
    if previous_sql and previous_error:
        # Self-correction: show the model its failed query and the database error
        messages += [
            {"role": "assistant", "content": f"```sql\n{previous_sql}\n```"},
            {
                "role": "user",
                "content": (
                    f"That query failed with this error:\n{previous_error}\n\n"
                    "Fix the query using only tables and columns from the schema. Return only the corrected SQL."
                ),
            },
        ]

    response = generate_resp(messages)
    return _post_process_sql(_extract_sql(response), db_schema)


def text_to_sql(
    text: str,
    db_schema: str,
    previous_sql: str | None = None,
    previous_error: str | None = None,
) -> str:
    logger.info("Generating SQL query%s...", " (with error feedback)" if previous_error else "")
    query = get_sql_query(db_schema, text, previous_sql, previous_error)
    is_safe, error = validate_read_only_sql(query)
    if not is_safe:
        raise RuntimeError(f"Generated SQL did not pass safety validation: {error}")
    return query


_NL_SYSTEM = (
    "أنت مساعد عربي. المستخدم طرح سؤالاً على قاعدة بيانات وفيما يلي النتائج. "
    "أجب بجمل طبيعية بالعربية تُلخّص النتيجة مباشرةً، كأنك تُجيب شفهياً. "
    "لا تذكر SQL أو الجداول أو الأعمدة بالاسم. "
    "استخدم الأسماء والقيم كما وردت في النتائج حرفياً دون ترجمتها أو إعادة صياغتها. "
    "لا تُضِف وحدات أو عملات أو معلومات غير موجودة في النتائج. "
    "إذا كانت النتائج كثيرة اذكر العدد والقيم البارزة فقط. "
    "أجب بالعربية حصراً."
)

_LLM_ROW_LIMIT = 30


def _build_nl_messages(
    arabic_question: str,
    results: list[tuple[Any, ...]],
    column_names: list[str] | None,
    metadata: dict[str, Any] | None,
) -> list[dict[str, str]]:
    rows = results[:_LLM_ROW_LIMIT]
    header = " | ".join(column_names) if column_names else ""
    body = "\n".join(" | ".join("—" if v is None else str(v) for v in row) for row in rows)
    data_block = f"{header}\n{body}" if header else body

    meta = metadata or {}
    if meta.get("overflow") or len(results) > _LLM_ROW_LIMIT:
        total = meta.get("returned_rows", len(results))
        suffix = "+" if meta.get("overflow") else ""
        data_block += f"\n(يُعرض {len(rows)} من أصل {total}{suffix} صف)"

    return [
        {"role": "system", "content": _NL_SYSTEM},
        {"role": "user", "content": f"السؤال: {arabic_question}\n\nالنتائج:\n{data_block}"},
    ]


def generate_natural_response_stream(
    arabic_question: str,
    results: list[tuple[Any, ...]] | None,
    column_names: list[str] | None,
    metadata: dict[str, Any] | None = None,
) -> Iterator[str]:
    from response_formatter import format_response, numerals_to_arabic_words

    if results is None:
        yield "حدث خطأ أثناء تنفيذ الاستعلام."
        return
    if not results:
        yield "لم أجد أي نتائج لهذا الاستعلام."
        return

    messages = _build_nl_messages(arabic_question, results, column_names, metadata)
    emitted = False
    try:
        logger.info("Generating natural language response (streaming)...")
        # Buffer by word boundaries so a number split across chunks is assembled
        # before conversion (e.g. "5" + "000" → "5000" → "خمسة آلاف")
        buf = ""
        for chunk in generate_resp_stream(messages):
            buf += chunk
            last_space = buf.rfind(" ")
            if last_space > 0:
                safe, buf = buf[: last_space + 1], buf[last_space + 1 :]
                emitted = True
                yield numerals_to_arabic_words(safe)
        if buf:
            emitted = True
            yield numerals_to_arabic_words(buf)
    except Exception:
        if emitted:
            # Part of the answer is already on screen; appending the full structured
            # answer would duplicate it, so stop here.
            logger.warning("Streaming NL response failed mid-stream; answer is truncated.")
            return
        logger.warning("Streaming NL response failed, falling back to structured formatter.")
        yield format_response(results, column_names, metadata)
