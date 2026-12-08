"""OpenAI-compatible chat completions route. Uses upstream API exclusively.

Tool-calling architecture:
- During tool resolution: non-streaming API calls to resolve wiki tools.
  This is the "thinking" phase where the model decides which pages to read.
- After resolution: the final assistant message is popped and the API is called
  again with streaming for proper token-by-token output + CoT/reasoning visibility.
- A future revision will stream tool_call/tool_start/tool_end events during
  resolution for full visibility (following the original Zopedia pattern).
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import re
import time
from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, HTTPException, Request, status
from fastapi.responses import StreamingResponse

from core.llm import (
    _base_url,
    _headers,
    ALPACA_TOOLS,
    ALPACA_TRADING_TOOLS,
    ASK_USER_QUESTION_TOOL,
    DB_TOOLS,
    WIKI_TOOLS,
    chat_completions_non_streaming,
    chat_completions_stream,
    execute_alpaca_market_data,
    execute_alpaca_news,
    execute_web_search,
    execute_wiki_read,
    execute_wiki_search,
    llm_available,
)
from core.alpaca_trading import (
    chat_approval_timeout_seconds,
    execute_alpaca_account,
    execute_alpaca_cancel,
    place_order,
    preflight,
    validate_order_request,
)

import core.database as db
from chat_generation import register, unregister
from prompts import (
    CHAT_RAG_SYSTEM_PROMPT,
    CHAT_WIKI_USAGE_PROMPT,
    CHAT_WEB_SEARCH_GUIDELINE,
    CHAT_DATABASE_USAGE_PROMPT,
    CHAT_SYNTHESIS_PROMPT,
    CHAT_TITLE_GENERATION_PROMPT,
    CHAT_COMPACT_PROMPT,
    chat_date_injection,
    chat_intro_prompt,
    chat_budget_prompt,
    chat_wiki_index_prompt,
)
from routes.wiki import (
    _get_route_rag_context,
    _ingest_pending_raw_files,
    _LAST_RAG_DEBUG,
    _live_route_rag_limits,
    _loggable_rag_context,
    _WIKI_LOG_INJECTED_CONTEXT,
    _WIKI_PENDING_INGEST_MAX_FILES_PER_CHAT,
    get_wiki_components,
    _WIKI_VAULT,
)

logger = logging.getLogger(__name__)

router = APIRouter()

# Background tasks spawned during a streaming request that must outlive the
# request (e.g. continuing a disconnected generation and persisting it).  A
# bare asyncio.create_task() can be garbage-collected once the handler returns,
# cancelling the task; keeping a strong reference here prevents that.
_background_tasks: set[asyncio.Task] = set()

# Cap on CONCURRENT disconnected generations.  Each one keeps generating on the
# container (CPU + upstream tokens) for the full duration even though the client
# is gone.  A high ceiling keeps every disconnected generation completing; the
# value is set high enough that it effectively never throttles normal usage.
_active_bg_generations = 0
_MAX_BG_GENERATIONS = 50

# How long to wait, after a generation finishes with the client apparently still
# connected, before deciding the client never received the answer and persisting
# it server-side.  Has to comfortably exceed the client's 800ms sync debounce
# plus its append round-trip.
_PERSIST_GRACE_SECONDS = 10.0

# In-flight interactive pauses, keyed by "session_id:tool_call_id".  A tool
# branch blocks on the asyncio.Event; the matching endpoint stores the payload
# and sets the event to resume the same stream.
#   ask_user_question -> _chat_ask_answers (free text)
#   alpaca_trade      -> _chat_approval_decisions (approve / reject)
_chat_ask_events: dict[str, asyncio.Event] = {}
_chat_ask_answers: dict[str, str] = {}
_chat_approval_decisions: dict[str, dict] = {}
_ASK_USER_TIMEOUT_SECONDS = 600

# How often to emit a keepalive while blocked on a human.
_PAUSE_HEARTBEAT_SECONDS = 20.0


async def _await_user_input(
    key: str,
    deadline: float,
    client_gone: dict | None,
    waiting_text: str,
):
    """Block until the user responds, the deadline passes, or the client leaves.

    Yields `tool_status` keepalives every _PAUSE_HEARTBEAT_SECONDS.  That is not
    cosmetic: a pause can idle for minutes, and a streaming connection with no
    bytes on it for that long gets dropped by the edge proxy — the user then
    sees a broken stream instead of "waiting for your approval".

    Yields nothing on success, so callers can't tell the two outcomes from here —
    and they don't need to: the responding endpoint writes its payload *before*
    setting the event, so `pop(key, None)` returning None is exactly "nobody
    answered". That keeps this helper shared between payload shapes.
    """
    event = asyncio.Event()
    _chat_ask_events[key] = event
    last_beat = time.monotonic()
    try:
        while not event.is_set() and not (client_gone or {}).get("gone"):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                await asyncio.wait_for(event.wait(), timeout=min(remaining, 1.0))
            except asyncio.TimeoutError:
                pass
            # `event.wait()` returns immediately once set, so only beat while
            # still waiting — otherwise we emit a keepalive for a finished pause.
            if event.is_set():
                break
            now = time.monotonic()
            if now - last_beat >= _PAUSE_HEARTBEAT_SECONDS:
                last_beat = now
                elapsed = int(_ASK_USER_TIMEOUT_SECONDS - max(remaining, 0))
                yield {"type": "tool_status", "text": f"{waiting_text} ({elapsed}s)"}
    finally:
        _chat_ask_events.pop(key, None)


async def _run_alpaca_trade(
    args: dict,
    action: str,
    tc_id: str,
    session_id: str | None,
    client_gone: dict | None,
):
    """Handle the alpaca_trade tool, yielding SSE events.

    An async generator rather than a coroutine because it emits tool_status
    keepalives while it waits for the user, which a plain return value can't do.

    Cancelling is executed immediately — it only reduces exposure, and making a
    user approve getting *out* of a position is the wrong default. Placing always
    requires an explicit approval.
    """
    if action == "cancel_order":
        order_id = str(args.get("order_id", "") or "").strip()
        yield {
            "type": "tool_start",
            "tool_name": "alpaca_trade",
            "tool_call_id": tc_id,
            "arguments": {"action": "cancel_order", "order_id": order_id},
        }
        yield {"type": "tool_status", "text": f"Cancelling order {order_id}..."}
        tool_result = await execute_alpaca_cancel(order_id)
        try:
            parsed = json.loads(tool_result)
            if "error" in parsed:
                yield {"type": "tool_status", "text": parsed["error"]}
            else:
                yield {"type": "tool_status", "text": "Order cancelled"}
        except Exception:
            pass
        yield {
            "type": "tool_end",
            "tool_name": "alpaca_trade",
            "tool_call_id": tc_id,
            "result": tool_result,
        }
        return

    if action != "place_order":
        yield {
            "type": "tool_end",
            "tool_name": "alpaca_trade",
            "tool_call_id": tc_id,
            "result": json.dumps(
                {"error": "action must be 'place_order' or 'cancel_order'."}
            ),
        }
        return

    # 1. Validate. Every problem at once, so the model can fix them in one turn.
    req, problems = validate_order_request(args)
    if problems or req is None:
        yield {
            "type": "tool_start",
            "tool_name": "alpaca_trade",
            "tool_call_id": tc_id,
            "arguments": {"action": "place_order", "invalid": problems},
        }
        yield {"type": "tool_status", "text": "Order rejected — see the errors"}
        yield {
            "type": "tool_end",
            "tool_name": "alpaca_trade",
            "tool_call_id": tc_id,
            "result": json.dumps(
                {
                    "error": "Order was not submitted — it failed validation.",
                    "problems": problems,
                }
            ),
        }
        return

    # 2. Pre-flight. Anything that would make the order un-placeable fails here,
    #    before the user is asked to approve something that cannot go through.
    context, preflight_problems = await preflight(req)
    if preflight_problems:
        yield {
            "type": "tool_start",
            "tool_name": "alpaca_trade",
            "tool_call_id": tc_id,
            "arguments": {"action": "place_order", "order": req.to_dict()},
        }
        yield {"type": "tool_status", "text": "Order rejected by pre-flight checks"}
        yield {
            "type": "tool_end",
            "tool_name": "alpaca_trade",
            "tool_call_id": tc_id,
            "result": json.dumps(
                {
                    "error": "Order was not submitted — it failed pre-flight checks.",
                    "problems": preflight_problems,
                    "context": context,
                }
            ),
        }
        return

    # 3. The approval card renders entirely from these arguments. session_id is
    #    included so the card echoes back the exact key the pause is waiting on
    #    rather than deriving it from its own (possibly different) thread id.
    yield {
        "type": "tool_start",
        "tool_name": "alpaca_trade",
        "tool_call_id": tc_id,
        "arguments": {
            "action": "place_order",
            "session_id": session_id or "",
            "order": req.to_dict(),
            **context,
        },
    }

    # 4. Without an attached client nobody can approve — never place in that case.
    #    client_gone is a dict only on the interactive streaming path.
    if client_gone is None:
        yield {
            "type": "tool_end",
            "tool_name": "alpaca_trade",
            "tool_call_id": tc_id,
            "result": json.dumps(
                {
                    "status": "not_placed",
                    "error": (
                        "Order approval needs an interactive chat session, and this "
                        "request has none. No order was placed."
                    ),
                }
            ),
        }
        return

    yield {"type": "tool_status", "text": "Waiting for your approval..."}
    key = f"{session_id or ''}:{tc_id}"
    deadline = time.monotonic() + chat_approval_timeout_seconds()
    async for beat in _await_user_input(
        key, deadline, client_gone, "Still waiting for your approval..."
    ):
        yield beat
    decision = _chat_approval_decisions.pop(key, None) or {}

    # 5. Exactly one path places an order: an explicit approval.
    if decision.get("decision") == "approve":
        yield {"type": "tool_status", "text": f"Submitting: {req.summary()}"}
        result = await place_order(req)
        if result.ok:
            order = result.data or {}
            yield {
                "type": "tool_status",
                "text": (
                    f"Order {order.get('status', 'submitted')} "
                    f"({order.get('id', '')})"
                ),
            }
            tool_result = json.dumps({"status": "placed", "order": order}, default=str)
        else:
            # Alpaca's own wording, verbatim.
            tool_result = json.dumps(result.as_error_dict("Alpaca rejected the order"))
    elif decision.get("decision") == "reject":
        tool_result = json.dumps(
            {"status": "rejected", "note": "You declined this order. Nothing was placed."}
        )
    else:
        tool_result = json.dumps(
            {
                "status": "expired",
                "note": (
                    "No approval was received before the deadline (or the client "
                    "disconnected). Nothing was placed."
                ),
            }
        )

    yield {
        "type": "tool_end",
        "tool_name": "alpaca_trade",
        "tool_call_id": tc_id,
        "result": tool_result,
    }

_LLM_TIMEOUT_SECONDS = int(os.getenv("ZOPEDIA_LLM_TIMEOUT_SECONDS", "300"))
_LLM_MODEL = os.getenv("ZOPEDIA_LLM_MODEL", "").strip()
_WIKI_TOOL_RETRIEVAL = os.getenv("ZOPEDIA_WIKI_TOOL_RETRIEVAL", "true").strip().lower() in {"1", "true", "yes", "on"}


def _wiki_max_tool_turns() -> int:
    return int(os.getenv("ZOPEDIA_WIKI_MAX_TOOL_TURNS", "8"))


def _wiki_max_reads_per_turn() -> int:
    return int(os.getenv("ZOPEDIA_WIKI_MAX_READS_PER_TURN", "20"))


def _wiki_max_chars_per_read() -> int:
    return int(os.getenv("ZOPEDIA_WIKI_MAX_CHARS_PER_READ", "12000"))


def _wiki_max_cumulative_read_chars() -> int:
    return int(os.getenv("ZOPEDIA_WIKI_MAX_CUMULATIVE_READ_CHARS", "500000"))


def _resolve_model(requested: Optional[str]) -> str:
    r = (requested or "").strip()
    if r and r not in {"default", "current"}:
        return r
    return _LLM_MODEL or r or "default"


def _strip_replayed_reasoning(messages: list[dict]) -> list[dict]:
    """Drop assistant reasoning traces from the incoming conversation history.

    `reasoning_content` is per-turn output, not conversation context. The client
    replays it (chat-adapter.ts: "DeepSeek-style upstream APIs can consume
    assistant reasoning traces"), and a model's reasoning for a turn routinely
    quotes the instructions it was given that turn.

    That is how the final-answer instruction leaks. CHAT_SYNTHESIS_PROMPT ("DO
    NOT use any more tools") is injected as a *user* message for the answer phase
    only, so the model's reasoning for that turn says things like "the user's
    last message: ... DO NOT use any more tools". Replayed as history on the next
    turn, the model reads its own past reasoning as an instruction from the user
    and stops calling tools — which is exactly the reported symptom after five or
    six exchanges.

    Verified against the stored history (80 threads, 904 messages): every stale
    copy of that instruction lived in a `reasoning` part and none in message
    text, so dropping the field removes the leak completely.

    Only inbound history is stripped. The tool-calling loop deliberately adds
    reasoning_content to messages it builds within a single request, and that is
    legitimate.
    """
    for message in messages:
        if message.get("role") == "assistant":
            message.pop("reasoning_content", None)
    return messages


def _extract_last_user_query(messages: list[dict]) -> str:
    for msg in reversed(messages):
        if msg.get("role") == "user":
            content = msg.get("content", "")
            if isinstance(content, str):
                return content
            if isinstance(content, list):
                parts = []
                for part in content:
                    if isinstance(part, dict) and part.get("type") == "text":
                        parts.append(part.get("text", ""))
                return " ".join(parts)
    return ""


def _image_mime_from_base64(data: str) -> str:
    """Best-effort MIME for raw base64 (clients strip the data-URL prefix)."""
    try:
        head = base64.b64decode(data[:24], validate=False)
    except Exception:
        return "image/jpeg"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head.startswith(b"GIF87a") or head.startswith(b"GIF89a"):
        return "image/gif"
    if head.startswith(b"RIFF") and head[8:12] == b"WEBP":
        return "image/webp"
    return "image/jpeg"


def _attach_image_to_last_user_message(messages: list[dict], image_base64: Optional[str]) -> None:
    """Attach the current turn's image as an OpenAI-compatible multimodal part.

    Clients send `image_base64` beside `messages`, whose content is text-only.
    Without this conversion the field was parsed by nobody and every image
    attachment was silently dropped (web client included).
    """
    if not image_base64:
        return
    raw = image_base64.strip()
    if not raw:
        return

    if raw.startswith("data:"):
        header, _, raw = raw.partition(",")
        if not raw:
            return
        mime = header[5:].split(";", 1)[0] or "image/jpeg"
    else:
        mime = _image_mime_from_base64(raw)

    for message in reversed(messages):
        if message.get("role") != "user":
            continue
        content = message.get("content")
        if isinstance(content, str):
            text = content
        elif isinstance(content, list):
            if any(isinstance(p, dict) and p.get("type") == "image_url" for p in content):
                return
            text = " ".join(
                p.get("text", "") for p in content
                if isinstance(p, dict) and p.get("type") == "text"
            )
        else:
            return
        message["content"] = [
            {"type": "text", "text": text},
            {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{raw}"}},
        ]
        return


def _inject_rag_context(messages: list[dict], query: str) -> tuple[list[dict], Optional[str]]:
    """Inject wiki RAG context as a system message (legacy path).

    Controlled by ZOPEDIA_RAG_PREFETCH_ENABLED env var. Defaults to disabled.
    When disabled, the LLM relies entirely on tool calling (read_wiki_page)."""
    if not os.getenv("ZOPEDIA_RAG_PREFETCH_ENABLED", "").strip().lower() in ("1", "true", "yes", "on"):
        return messages, None

    try:
        context = _get_route_rag_context(query)
    except Exception:
        return messages, None

    if not context or not context.strip():
        return messages, None

    global _LAST_RAG_DEBUG
    try:
        _, debug = _get_route_rag_context(query, return_debug=True)
        _LAST_RAG_DEBUG = debug
    except Exception:
        pass

    if _WIKI_LOG_INJECTED_CONTEXT:
        logger.info("Injected RAG context (%d chars):\n%s", len(context), _loggable_rag_context(context))

    system_block = CHAT_RAG_SYSTEM_PROMPT.format(context=context)
    new_messages = [{"role": "system", "content": system_block}] + list(messages)
    return new_messages, context


async def _resolve_tool_calls(messages: list[dict], tools: list[dict], resolved_model: str, max_turns: int | None = None, thinking: dict | None = None) -> list[dict]:
    """Execute tool-calling loop. Returns messages array (non-streaming path)."""
    if max_turns is None:
        max_turns = _wiki_max_tool_turns()
    result = None
    async for _ in _resolve_tool_calls_stream(messages, tools, resolved_model, max_turns, thinking=thinking):
        pass
    # The generator mutates messages in place; return it
    return messages


async def _resolve_tool_calls_stream(
    messages: list[dict],
    tools: list[dict],
    resolved_model: str,
    max_turns: int | None = None,
    thinking: dict | None = None,
    session_id: str | None = None,
    client_gone: dict | None = None,
):
    if max_turns is None:
        max_turns = _wiki_max_tool_turns()
    """Async generator that yields tool-calling progress events.

    Yields events following the original Zopedia protocol:
      {"type": "tool_status", "text": "..."}
      {"type": "tool_start", "tool_name": "...", "tool_call_id": "...", "arguments": {...}}
      {"type": "tool_end", "tool_name": "...", "tool_call_id": "...", "result": "..."}

    Does NOT yield content events — the final answer is streamed separately.
    Mutates messages in place with tool calls and results.
    """
    wiki_dir = str(_WIKI_VAULT / "wiki")
    turn = 0
    cumulative_read_chars = 0
    max_chars_per_read = _wiki_max_chars_per_read()
    max_cumulative = _wiki_max_cumulative_read_chars()

    while turn < max_turns:
        turn += 1
        yield {"type": "tool_status", "text": f"Thinking... (turn {turn})"}

        result = await chat_completions_non_streaming(
            messages,
            model=resolved_model,
            temperature=0.7,
            max_tokens=4096,
            tools=tools,
            thinking=thinking,
        )

        if "error" in result:
            logger.warning("Tool-calling turn %d failed: %s", turn, result.get("error"))
            yield {"type": "tool_status", "text": f"Error: {result.get('error', 'unknown')}"}
            break

        choice = (result.get("choices") or [{}])[0]
        msg = choice.get("message") or {}

        # Forward reasoning_content from this turn
        reasoning = msg.get("reasoning_content", "")
        if reasoning:
            yield {"type": "tool_status", "text": reasoning}

        tool_calls = msg.get("tool_calls") or []
        if not tool_calls:
            final_msg = {"role": "assistant", "content": msg.get("content", "")}
            if reasoning:
                final_msg["reasoning_content"] = reasoning
            messages.append(final_msg)
            yield {"type": "tool_status", "text": "Synthesizing answer..."}
            break

        logger.info("Tool-calling turn %d: %d tool calls", turn, len(tool_calls))

        assistant_msg: dict = {"role": "assistant", "content": msg.get("content") or None, "tool_calls": tool_calls}
        if reasoning:
            assistant_msg["reasoning_content"] = reasoning
        messages.append(assistant_msg)

        # Cap reads per turn; track cumulative budget with a flag so we
        # can skip remaining tool calls without orphaning tool_call_ids.
        read_count = 0
        budget_exceeded = False
        for tc in tool_calls:
            func = tc.get("function") or {}
            name = func.get("name", "")
            args_str = func.get("arguments", "{}")
            tc_id = tc.get("id", f"call_{turn}")

            if budget_exceeded:
                # Cumulative read budget already exceeded — skip execution
                # but must still append a tool result for every tool_call_id.
                messages.append({
                    "role": "tool",
                    "tool_call_id": tc_id,
                    "content": json.dumps({"error": "Read budget exceeded"}),
                })
                continue

            if name == "read_wiki_page":
                read_count += 1
                if read_count > _wiki_max_reads_per_turn():
                    messages.append({
                        "role": "tool",
                        "tool_call_id": tc_id,
                        "content": json.dumps({"error": "Read limit per turn reached"}),
                    })
                    continue

            try:
                args = json.loads(args_str) if isinstance(args_str, str) else args_str
            except json.JSONDecodeError:
                args = {}

            if name == "read_wiki_page":
                page_path = str(args.get("path", ""))
                yield {
                    "type": "tool_start",
                    "tool_name": "read_wiki_page",
                    "tool_call_id": tc_id,
                    "arguments": {"path": page_path},
                }
                yield {"type": "tool_status", "text": f"Reading {page_path}..."}
                tool_result = execute_wiki_read(wiki_dir, page_path, max_chars=max_chars_per_read)
                try:
                    result_data = json.loads(tool_result)
                    size = result_data.get("size_chars", 0)
                    preview = result_data.get("content", "")[:200]
                    yield {"type": "tool_status", "text": f"Read {page_path} ({size:,} chars)"}
                except Exception:
                    size = 0
                    preview = ""
                cumulative_read_chars += size
                yield {
                    "type": "tool_end",
                    "tool_name": "read_wiki_page",
                    "tool_call_id": tc_id,
                    "result": json.dumps({"path": page_path, "size_chars": size, "preview": preview}),
                }
                if cumulative_read_chars >= max_cumulative:
                    yield {"type": "tool_status", "text": f"Read budget reached ({cumulative_read_chars:,} chars). Synthesizing answer..."}
                    budget_exceeded = True
            elif name == "web_search":
                query_str = str(args.get("query", ""))
                yield {
                    "type": "tool_start",
                    "tool_name": "web_search",
                    "tool_call_id": tc_id,
                    "arguments": {"query": query_str},
                }
                yield {"type": "tool_status", "text": f"Searching web: {query_str}"}
                tool_result = await execute_web_search(query_str)
                try:
                    result_data = json.loads(tool_result)
                    count = len(result_data.get("results", []))
                    yield {"type": "tool_status", "text": f"Web search: {count} results"}
                except Exception:
                    pass
                yield {
                    "type": "tool_end",
                    "tool_name": "web_search",
                    "tool_call_id": tc_id,
                    "result": tool_result,
                }
                # Small delay between successive web_search calls to avoid
                # hammering upstream search engines when the LLM issues
                # multiple searches in a single tool-calling turn.
                await asyncio.sleep(0.15)
            elif name == "search_wiki":
                query_str = str(args.get("query", ""))
                yield {
                    "type": "tool_start",
                    "tool_name": "search_wiki",
                    "tool_call_id": tc_id,
                    "arguments": {"query": query_str},
                }
                yield {"type": "tool_status", "text": f"Searching wiki: {query_str}"}
                tool_result = await asyncio.to_thread(execute_wiki_search, wiki_dir, query_str)
                try:
                    result_data = json.loads(tool_result)
                    count = result_data.get("total", 0)
                    yield {"type": "tool_status", "text": f"Wiki search: {count} results"}
                except Exception:
                    pass
                yield {
                    "type": "tool_end",
                    "tool_name": "search_wiki",
                    "tool_call_id": tc_id,
                    "result": tool_result,
                }
            elif name == "describe_database_schema":
                table = str(args.get("table_name", "")).strip()
                yield {
                    "type": "tool_start",
                    "tool_name": "describe_database_schema",
                    "tool_call_id": tc_id,
                    "arguments": {"table_name": table} if table else {},
                }
                if table:
                    yield {"type": "tool_status", "text": f"Describing {table}..."}
                    tool_result = await db.describe_table(table)
                else:
                    yield {"type": "tool_status", "text": "Listing database tables..."}
                    tool_result = await db.list_tables()
                try:
                    result_data = json.loads(tool_result)
                    if "columns" in result_data:
                        yield {"type": "tool_status", "text": f"Described {table}: {result_data.get('column_count', 0)} columns"}
                    elif "tables" in result_data:
                        yield {"type": "tool_status", "text": f"Database has {result_data.get('count', 0)} tables"}
                    elif "error" in result_data:
                        yield {"type": "tool_status", "text": result_data["error"]}
                except Exception:
                    pass
                yield {
                    "type": "tool_end",
                    "tool_name": "describe_database_schema",
                    "tool_call_id": tc_id,
                    "result": tool_result,
                }

            elif name == "execute_sql_query":
                query_str = str(args.get("query", ""))
                yield {
                    "type": "tool_start",
                    "tool_name": "execute_sql_query",
                    "tool_call_id": tc_id,
                    "arguments": {"query": query_str},
                }
                yield {"type": "tool_status", "text": "Running SQL query..."}
                tool_result = await db.execute_query(
                    query_str,
                    max_rows=int(os.getenv("ZOPEDIA_DB_MAX_ROWS", "100")),
                    timeout_seconds=int(os.getenv("ZOPEDIA_DB_TIMEOUT_SECONDS", "10")),
                )
                try:
                    result_data = json.loads(tool_result)
                    if "error" in result_data:
                        yield {"type": "tool_status", "text": result_data["error"]}
                    else:
                        row_count = result_data.get("row_count", 0)
                        truncated = result_data.get("truncated", False)
                        msg = f"Query returned {row_count} rows"
                        if truncated:
                            msg += " (truncated)"
                        yield {"type": "tool_status", "text": msg}
                except Exception:
                    pass
                yield {
                    "type": "tool_end",
                    "tool_name": "execute_sql_query",
                    "tool_call_id": tc_id,
                    "result": tool_result,
                }

            elif name == "alpaca_market_data":
                symbol = str(args.get("symbol", ""))
                data_type = str(args.get("type", ""))
                yield {
                    "type": "tool_start",
                    "tool_name": "alpaca_market_data",
                    "tool_call_id": tc_id,
                    "arguments": {"symbol": symbol, "type": data_type},
                }
                yield {"type": "tool_status", "text": f"Fetching {data_type} data for {symbol}..."}
                tool_result = await execute_alpaca_market_data(
                    symbol,
                    data_type,
                    timeframe=str(args.get("timeframe") or "1Day"),
                    # None means "use the endpoint's maximum" — not an invented 10.
                    limit=(int(args["limit"]) if args.get("limit") is not None else None),
                    expiration_date=(args.get("expiration_date") or None),
                    strike_gte=(float(args["strike_gte"]) if args.get("strike_gte") is not None else None),
                    strike_lte=(float(args["strike_lte"]) if args.get("strike_lte") is not None else None),
                    # These four are declared in the tool schema but were never
                    # forwarded here. The function accepts and uses all of them,
                    # so the capability existed and was unreachable: asking for
                    # puts, or for a date range of bars, silently returned an
                    # unfiltered result instead.
                    option_type=(args.get("option_type") or None),
                    page_token=(args.get("page_token") or None),
                    start=(args.get("start") or None),
                    end=(args.get("end") or None),
                    expiration_date_gte=(args.get("expiration_date_gte") or None),
                    expiration_date_lte=(args.get("expiration_date_lte") or None),
                )
                try:
                    result_data = json.loads(tool_result)
                    if "error" in result_data:
                        yield {"type": "tool_status", "text": result_data["error"]}
                    else:
                        count = result_data.get("count")
                        nxt = result_data.get("next_page_token")
                        status = f"Got {data_type} data for {symbol}"
                        if count is not None:
                            status += f" ({count} items)"
                        if nxt:
                            status += " — more available, use filters or ask to continue"
                        yield {"type": "tool_status", "text": status}
                except Exception:
                    pass
                yield {
                    "type": "tool_end",
                    "tool_name": "alpaca_market_data",
                    "tool_call_id": tc_id,
                    "result": tool_result,
                }
                await asyncio.sleep(0.15)  # rate-limit back-to-back calls

            elif name == "alpaca_news":
                yield {
                    "type": "tool_start",
                    "tool_name": "alpaca_news",
                    "tool_call_id": tc_id,
                    "arguments": {"symbols": args.get("symbols")},
                }
                yield {"type": "tool_status", "text": "Fetching Alpaca news..."}
                tool_result = await execute_alpaca_news(
                    symbols=(args.get("symbols") or None),
                    start=(args.get("start") or None),
                    end=(args.get("end") or None),
                    limit=int(args.get("limit") or 10),
                    include_content=bool(args.get("include_content", False)),
                    page_token=(args.get("page_token") or None),
                )
                try:
                    result_data = json.loads(tool_result)
                    if "error" in result_data:
                        yield {"type": "tool_status", "text": result_data["error"]}
                    else:
                        count = result_data.get("count", 0)
                        nxt = result_data.get("next_page_token")
                        status = f"Got {count} news articles"
                        if nxt:
                            status += " — more available, ask to continue"
                        yield {"type": "tool_status", "text": status}
                except Exception:
                    pass
                yield {
                    "type": "tool_end",
                    "tool_name": "alpaca_news",
                    "tool_call_id": tc_id,
                    "result": tool_result,
                }
                await asyncio.sleep(0.15)  # rate-limit back-to-back calls

            elif name == "ask_user_question":
                question = str(args.get("question", ""))
                options = args.get("options") or []
                yield {
                    "type": "tool_start",
                    "tool_name": "ask_user_question",
                    "tool_call_id": tc_id,
                    # session_id is echoed back so the client does not have to
                    # reconstruct it. The pause is keyed on the id this request
                    # carried (captured at run start and deliberately sticky),
                    # while the client can only see its CURRENT thread id — if
                    # those diverge the answer lands on a key nobody is waiting
                    # on, and the tool silently returns "no response".
                    "arguments": {
                        "question": question,
                        "options": options,
                        "session_id": session_id or "",
                    },
                }
                yield {"type": "tool_status", "text": "Waiting for your answer..."}

                # Block until the user answers via /api/chat/tool-answer, or the
                # wait times out, or the client disconnects (so a background
                # generation can't hang waiting for input nobody can give).
                answer = None
                # Gate on client_gone, NOT session_id. client_gone is a dict on
                # the interactive streaming path and None on the non-streaming
                # one, which is exactly "is a human attached". session_id is
                # absent for a brand-new chat (its thread id is assigned lazily),
                # so gating on it silently skipped the pause and answered the
                # model with "no response" the moment it asked.
                if client_gone is not None:
                    key = f"{session_id or ''}:{tc_id}"
                    deadline = time.monotonic() + _ASK_USER_TIMEOUT_SECONDS
                    async for beat in _await_user_input(
                        key, deadline, client_gone, "Still waiting for your answer..."
                    ):
                        yield beat
                    answer = _chat_ask_answers.pop(key, None)
                else:
                    # No human attached — this is the non-streaming call path, so
                    # pausing is impossible. The card was already emitted above,
                    # so log it: silently handing the model "no response" is what
                    # made this look like a UI bug for so long.
                    logger.warning(
                        "chat: ask_user_question has no interactive client "
                        "(session=%r tool_call=%r) — cannot pause, answering null",
                        session_id, tc_id,
                    )

                if answer is not None:
                    tool_result = json.dumps({"answer": answer})
                else:
                    # Say which of the three ways we gave up. From the outside
                    # these are indistinguishable — the model just gets "no
                    # response" — but they have very different causes: a real
                    # 600s timeout, a client that was already marked gone before
                    # the pause began, or (logged above) no client at all.
                    elapsed = int(_ASK_USER_TIMEOUT_SECONDS - max(deadline - time.monotonic(), 0))
                    logger.warning(
                        "chat: ask_user_question got no answer (session=%r tool_call=%r, "
                        "waited=%ss, client_gone=%r) — the model will be told there was no response",
                        session_id, tc_id, elapsed, client_gone,
                    )
                    tool_result = json.dumps({"answer": None, "note": "no response"})
                yield {
                    "type": "tool_end",
                    "tool_name": "ask_user_question",
                    "tool_call_id": tc_id,
                    "result": tool_result,
                }
                await asyncio.sleep(0.15)

            elif name == "alpaca_account":
                section = str(args.get("section", "") or "").strip().lower()
                yield {
                    "type": "tool_start",
                    "tool_name": "alpaca_account",
                    "tool_call_id": tc_id,
                    "arguments": {"section": section},
                }
                yield {"type": "tool_status", "text": f"Reading Alpaca account ({section})..."}
                tool_result = await execute_alpaca_account(
                    section,
                    order_status=str(args.get("order_status") or "open"),
                    symbol=(args.get("symbol") or None),
                    limit=int(args.get("limit") or 100),
                )
                try:
                    parsed = json.loads(tool_result)
                    if "error" in parsed:
                        yield {"type": "tool_status", "text": parsed["error"]}
                    elif section == "positions":
                        yield {
                            "type": "tool_status",
                            "text": f"Got {parsed.get('count', 0)} position(s)",
                        }
                    elif section == "orders":
                        yield {
                            "type": "tool_status",
                            "text": f"Got {parsed.get('count', 0)} order(s)",
                        }
                    elif section == "clock":
                        clock = parsed.get("clock") or {}
                        state = "open" if clock.get("is_open") else "closed"
                        yield {"type": "tool_status", "text": f"Market is {state}"}
                    else:
                        yield {"type": "tool_status", "text": "Got account summary"}
                except Exception:
                    pass
                yield {
                    "type": "tool_end",
                    "tool_name": "alpaca_account",
                    "tool_call_id": tc_id,
                    "result": tool_result,
                }
                await asyncio.sleep(0.15)

            elif name == "alpaca_trade":
                action = str(args.get("action", "") or "").strip().lower()
                # The helper yields its own tool_start/status/end events.
                async for evt in _run_alpaca_trade(
                    args, action, tc_id, session_id, client_gone
                ):
                    yield evt
                await asyncio.sleep(0.15)

            else:
                tool_result = json.dumps({"error": f"Unknown tool: {name}"})
                yield {
                    "type": "tool_end",
                    "tool_name": name,
                    "tool_call_id": tc_id,
                    "result": tool_result,
                }

            messages.append({
                "role": "tool",
                "tool_call_id": tc_id,
                "content": tool_result,
            })

        # Stop further tool turns if cumulative read budget is exhausted
        if cumulative_read_chars >= max_cumulative:
            yield {"type": "tool_status", "text": "Synthesizing answer..."}
            break


# ── Standard chat/completions ──────────────────────────────────────


async def _legacy_stream(
    messages: list[dict],
    model: str,
    temperature: float,
    max_tokens: int,
    thinking: dict | None,
):
    """SSE stream for the no-tool-retrieval path.

    This branch previously returned None for `stream: true`, so FastAPI replied
    with a literal `null` body and the client saw an empty stream. It mirrors
    the final-answer phase of the tool path: reasoning/content chunks, usage,
    an error frame, and the [DONE] terminator. Tool retrieval is off, so there
    is no tool phase; history persistence is left to the client.
    """
    chunk_id = f"chatcmpl-{int(time.time())}"
    created = int(time.time())

    async for event in chat_completions_stream(
        messages,
        model=model,
        temperature=temperature,
        max_tokens=max_tokens,
        tools=None,
        tool_choice=None,
        thinking=thinking,
    ):
        etype = event.get("type")
        if etype == "reasoning":
            payload = {
                "id": chunk_id,
                "object": "chat.completion.chunk",
                "created": created,
                "model": model,
                "choices": [{
                    "index": 0,
                    "delta": {"reasoning_content": event["content"]},
                    "finish_reason": None,
                }],
            }
            yield f"data: {json.dumps(payload)}\n\n"
        elif etype == "text":
            payload = {
                "id": chunk_id,
                "object": "chat.completion.chunk",
                "created": created,
                "model": model,
                "choices": [{
                    "index": 0,
                    "delta": {"content": event["content"]},
                    "finish_reason": None,
                }],
            }
            yield f"data: {json.dumps(payload)}\n\n"
        elif etype == "usage":
            payload = {
                "id": chunk_id,
                "object": "chat.completion.chunk",
                "created": created,
                "model": model,
                "choices": [],
                "usage": event["usage"],
            }
            yield f"data: {json.dumps(payload)}\n\n"
        elif etype == "error":
            message = event.get("message") or event.get("content") or "stream error"
            yield f"data: {json.dumps({'error': message})}\n\n"

    yield "data: [DONE]\n\n"


@router.post("/chat/completions")
async def openai_chat_completions(request: Request):
    """OpenAI-compatible chat completions via upstream API, with wiki RAG injection or tool retrieval."""
    if not llm_available():
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="No upstream LLM configured. Set ZOPEDIA_LLM_BASE_URL and ZOPEDIA_LLM_API_KEY.")

    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid JSON body.")

    # Strip before anything else touches them: reasoning_content from a previous
    # turn can carry that turn's "stop using tools" instruction back to the model.
    messages: list[dict] = _strip_replayed_reasoning(body.get("messages", []))
    model = body.get("model")
    temperature = float(body.get("temperature", 0.7))
    max_tokens = int(body.get("max_tokens", 100000))
    stream = bool(body.get("stream", False))
    tools: list[dict] = body.get("tools") or []
    tool_choice = body.get("tool_choice")
    response_format = body.get("response_format")
    enable_tools = bool(body.get("enable_tools", False))
    enabled_tools: list[str] = body.get("enabled_tools") or []
    reasoning_effort = body.get("reasoning_effort")  # "low" | "medium" | "high" | "max"
    enable_thinking = body.get("enable_thinking")     # bool | None
    # Thread id + expected assistant message id, used to persist a completed
    # generation server-side when the client disconnects mid-stream.
    session_id = body.get("session_id") or None
    assistant_message_id = body.get("assistant_message_id") or None
    parent_id = body.get("parent_id") or None
    image_base64 = body.get("image_base64") or ""
    _attach_image_to_last_user_message(messages, image_base64)

    # Build thinking param for upstream API.  When reasoning_effort is
    # set the frontend wants effort-based reasoning; otherwise a simple
    # enable/disable toggle (or omit the field entirely for upstream default).
    thinking: dict | None = None
    if isinstance(reasoning_effort, str) and reasoning_effort:
        thinking = {"type": "enabled", "reasoning_effort": reasoning_effort}
    elif isinstance(enable_thinking, bool):
        thinking = {"type": "enabled" if enable_thinking else "disabled"}

    resolved_model = _resolve_model(model)

    if _WIKI_PENDING_INGEST_MAX_FILES_PER_CHAT > 0:
        # Fire-and-forget: don't delay the chat response for background ingest.
        # The ingest runs in a thread pool and may complete after streaming begins.
        async def _background_ingest():
            try:
                await asyncio.to_thread(
                    _ingest_pending_raw_files,
                    max_files=_WIKI_PENDING_INGEST_MAX_FILES_PER_CHAT,
                    respect_interval_gate=True,
                )
            except Exception:
                logger.debug("Background wiki ingest during chat request failed", exc_info=True)

        asyncio.create_task(_background_ingest())

    query = _extract_last_user_query(messages)

    if _WIKI_TOOL_RETRIEVAL:
        # Determine which tools are enabled. If enable_tools is set, use enabled_tools list.
        # Otherwise default to both wiki + web search.
        # Wiki is always available when tool retrieval is enabled — the frontend toggle
        # controls web_search only.
        if enable_tools:
            enabled_set = set(enabled_tools)
            enabled_set.add("read_wiki_page")
            enabled_set.add("search_wiki")
        else:
            enabled_set = {"read_wiki_page", "web_search", "search_wiki"}

        # Add database tools if a database URL is configured AND the frontend
        # toggle is on. When enable_tools is false, DB tools are never included
        # (the default enabled_set doesn't contain them).
        has_db_env = bool(os.getenv("ZOPEDIA_DATABASE_URL", "").strip()) and db.pool_available()
        db_tool_names = {t["function"]["name"] for t in DB_TOOLS}
        has_db = has_db_env and (not enable_tools or bool(enabled_set & db_tool_names))
        if has_db:
            enabled_set.update(db_tool_names)

        wiki_tools = [t for t in WIKI_TOOLS if t["function"]["name"] in enabled_set]
        if has_db:
            wiki_tools += [t for t in DB_TOOLS if t["function"]["name"] in enabled_set]
        # Alpaca market data tool is always available when the API keys are
        # configured (no frontend toggle — mirroring always-on wiki tools).
        has_alpaca = (
            bool(os.getenv("ZOPEDIA_ALPACA_API_KEY", "").strip())
            and bool(os.getenv("ZOPEDIA_ALPACA_API_SECRET", "").strip())
        )
        if has_alpaca:
            wiki_tools += ALPACA_TOOLS
        # Trading tools are OPT-IN, unlike the market-data tools above: they can
        # move money, so they follow the DB-tools pattern and are filtered by the
        # frontend's enabled_tools list rather than riding on key presence.
        trading_tool_names = {t["function"]["name"] for t in ALPACA_TRADING_TOOLS}
        has_trading = has_alpaca and (
            not enable_tools or bool(enabled_set & trading_tool_names)
        )
        if has_trading:
            wiki_tools += ALPACA_TRADING_TOOLS
        # Interactive tools (ask_user_question) are always available so the model
        # can pause and ask the user a clarifying question.
        wiki_tools += [ASK_USER_QUESTION_TOOL]
        # Add any custom tools from the request (only those not already known)
        _known_tool_names = (
            {t["function"]["name"] for t in WIKI_TOOLS}
            | {t["function"]["name"] for t in DB_TOOLS}
            | {t["function"]["name"] for t in ALPACA_TOOLS}
            | {t["function"]["name"] for t in ALPACA_TRADING_TOOLS}
            | {t["function"]["name"] for t in [ASK_USER_QUESTION_TOOL]}
        )
        wiki_tools += [t for t in tools if t.get("function", {}).get("name") not in _known_tool_names]

        has_wiki = "read_wiki_page" in enabled_set
        has_web = "web_search" in enabled_set

        # Prefer the hierarchical god-nodes index; fall back to flat concise index
        index_path = _WIKI_VAULT / "wiki" / "index-godnodes.md"
        if not index_path.exists():
            index_path = _WIKI_VAULT / "wiki" / "index-concise.md"
        index_text = ""
        if has_wiki and index_path.exists():
            try:
                index_text = index_path.read_text(encoding="utf-8", errors="ignore")
            except Exception:
                index_text = "(wiki index unavailable)"

        # Build system prompt dynamically based on enabled tools
        prompt_parts = []

        # Intro line
        today = datetime.now(timezone.utc).strftime("%A, %B %d, %Y")
        intro = chat_intro_prompt(today, has_wiki, has_web, has_db)
        if intro:
            prompt_parts.append(intro)

        # Budget info (only relevant when wiki is enabled)
        if has_wiki:
            prompt_parts.append(chat_budget_prompt(
                max_turns=_wiki_max_tool_turns(),
                max_reads_per_turn=_wiki_max_reads_per_turn(),
                max_chars_per_read=_wiki_max_chars_per_read(),
                max_cumulative_chars=_wiki_max_cumulative_read_chars(),
            ))

        # Available tools
        if wiki_tools:
            prompt_parts.append("AVAILABLE TOOLS:\n")
            for tool in wiki_tools:
                name = tool["function"]["name"]
                desc = tool["function"]["description"]
                prompt_parts.append(f"- {name}: {desc}\n")
            prompt_parts.append("\n")

        # Wiki usage instructions
        if has_wiki:
            prompt_parts.append(CHAT_WIKI_USAGE_PROMPT)

        # Web search guideline
        if has_web and not has_wiki:
            prompt_parts.append(CHAT_WEB_SEARCH_GUIDELINE)

        # Database schema summary
        if has_db:
            prompt_parts.append(CHAT_DATABASE_USAGE_PROMPT)
            # Inject a table listing so the LLM has immediate context
            try:
                tables_json = await db.list_tables()
                tables_data = json.loads(tables_json)
                table_list = tables_data.get("tables", [])
                if table_list:
                    lines = ["DATABASE SCHEMA:\n"]
                    for t in table_list:
                        lines.append(
                            f"- {t['schema']}.{t['table']} (~{t['approx_rows']:,} rows)"
                        )
                    lines.append("\n")
                    prompt_parts.append("".join(lines))
            except Exception:
                pass

        # Wiki index
        if has_wiki and index_text:
            prompt_parts.append(chat_wiki_index_prompt(index_text))

        if prompt_parts:
            wiki_system = {
                "role": "system",
                "content": "".join(prompt_parts),
            }
            messages = [wiki_system] + list(messages)

        # Inject current date into the last user message so the model always
        # knows what "today" is — even when continuing a conversation from days ago.
        _today = datetime.now(timezone.utc).strftime("%A, %B %d, %Y")
        for i in range(len(messages) - 1, -1, -1):
            if messages[i].get("role") == "user":
                content = messages[i].get("content", "")
                if isinstance(content, str):
                    messages[i]["content"] = chat_date_injection(_today, content)
                break

        # If the conversation was compacted, replace pre-boundary messages
        # with the summary so the LLM sees a short context instead of the
        # full history.  The UI still shows all messages — only the API
        # context is reduced.
        _boundary_idx = None
        for _i in range(len(messages) - 1, -1, -1):
            if messages[_i].get("subtype") == "compact":
                _boundary_idx = _i
                break
        if _boundary_idx is not None:
            _boundary = messages[_boundary_idx]
            _post = messages[_boundary_idx + 1:]
            _summary_text = _boundary.get("content", "")
            _summary_msg = {
                "role": "system",
                "content": (
                    "This session is being continued from a previous "
                    "conversation that ran out of context. The summary "
                    "below covers the earlier portion of the conversation.\n\n"
                    + str(_summary_text)
                    + "\n\nContinue the conversation from where it left off "
                    "without asking the user any further questions."
                ),
            }
            messages = [_summary_msg] + _post

        if stream:
            # ── Streaming with tool visibility ──────────────────────
            # The generation runs in a background task so it survives a client
            # disconnect (minimize, backgrounded iOS app, network blip).  If the
            # client goes away before the stream completes, the background task
            # finishes the generation and persists the assistant message to the
            # thread so it can be presented later via the existing thread sync.
            persist_username = None
            if session_id:
                try:
                    _require_subj = getattr(request.app.state, "require_valid_subject", None)
                    if _require_subj is not None:
                        persist_username = await _require_subj(request)
                except Exception as exc:
                    # Never fail the user's stream over persistence — but don't
                    # swallow it either: a silent None here means a dropped
                    # connection loses the answer with nothing in the logs.
                    logger.warning(
                        "chat: no valid subject for %s — background persistence "
                        "disabled for this generation: %s",
                        session_id, exc,
                    )
                    persist_username = None

            registered_msg_id = None
            if session_id:
                registered_msg_id = assistant_message_id or f"{session_id}-gen-{int(time.time())}"

            queue: asyncio.Queue = asyncio.Queue()  # unbounded
            client_gone = {"gone": False}
            consumer_done = asyncio.Event()

            async def _run_generation():
                # Required: this function both reads and writes the module-level
                # counter. Without it Python treats the name as local, so the
                # first read raises UnboundLocalError — and because that happens
                # in the `finally`, it also skips every line after the try block,
                # including the fallback persistence for a disconnected client.
                global _active_bg_generations

                chunk_id = f"chatcmpl-{int(time.time())}"
                created = int(time.time())
                acc_text: list[str] = []
                acc_reasoning: list[str] = []
                succeeded = False
                registered_bg = False
                try:
                    # Phase 1: tool resolution with progress events
                    try:
                        async for evt in _resolve_tool_calls_stream(messages, wiki_tools, resolved_model, thinking=thinking, session_id=session_id, client_gone=client_gone):
                            etype = evt["type"]
                            if etype == "tool_status":
                                _payload = json.dumps({'type': 'tool_status', 'content': evt['text']})
                            elif etype == "tool_start":
                                _payload = json.dumps({'type': 'tool_start', 'tool_name': evt['tool_name'], 'tool_call_id': evt['tool_call_id'], 'arguments': evt.get('arguments', {})})
                            elif etype == "tool_end":
                                _payload = json.dumps({'type': 'tool_end', 'tool_name': evt['tool_name'], 'tool_call_id': evt['tool_call_id'], 'result': evt.get('result', '')})
                            else:
                                continue
                            if not client_gone["gone"]:
                                await queue.put(f"data: {_payload}\n\n")

                        # Pop any non-tool-call assistant message (narration/planning text).
                        if messages and messages[-1].get("role") == "assistant" and messages[-1].get("content") and not messages[-1].get("tool_calls"):
                            messages.pop()
                        # Add instruction to break the model out of tool-calling mode and force synthesis.
                        # Marked so we can remove it after streaming — it should not persist into the next turn.
                        messages.append({"role": "user", "content": CHAT_SYNTHESIS_PROMPT, "_ephemeral": True})
                    except Exception as exc:
                        logger.warning("Tool-calling retrieval failed, falling back: %s", exc)
                        if not client_gone["gone"]:
                            await queue.put(f"data: {json.dumps({'type': 'tool_status', 'content': f'Error: {exc}'})}\n\n")
                        if query:
                            fallback_msgs, _ = _inject_rag_context(messages, query)
                            messages.clear()
                            messages.extend(fallback_msgs)

                    # Phase 2: always stream the final answer from the API.
                    # This ensures proper token-by-token output with full CoT visibility
                    # and prevents hallucinated/narration text from being treated as the answer.
                    async for event in chat_completions_stream(messages, model=resolved_model, temperature=temperature, max_tokens=max_tokens, tools=None, tool_choice=None, thinking=thinking):
                        etype = event["type"]
                        if etype == "reasoning":
                            acc_reasoning.append(event["content"])
                        elif etype == "text":
                            acc_text.append(event["content"])
                        elif etype == "error":
                            succeeded = False

                        # Once the client is gone we keep generating only to
                        # persist the completed answer — but only if the container
                        # isn't already busy with other disconnected generations
                        # (each runs for the full generation duration on CPU).
                        if client_gone["gone"]:
                            if not registered_bg:
                                registered_bg = True
                                if _active_bg_generations >= _MAX_BG_GENERATIONS:
                                    logger.warning(
                                        "chat: stopping disconnected generation for %s — cap reached (%d)",
                                        session_id, _MAX_BG_GENERATIONS,
                                    )
                                    break
                                _active_bg_generations += 1
                            continue  # don't queue to the (gone) client

                        if etype == "reasoning":
                            await queue.put(f"data: {json.dumps({'id': chunk_id, 'object': 'chat.completion.chunk', 'created': created, 'model': resolved_model, 'choices': [{'index': 0, 'delta': {'reasoning_content': event['content']}, 'finish_reason': None}]})}\n\n")
                        elif etype == "text":
                            await queue.put(f"data: {json.dumps({'id': chunk_id, 'object': 'chat.completion.chunk', 'created': created, 'model': resolved_model, 'choices': [{'index': 0, 'delta': {'content': event['content']}, 'finish_reason': None}]})}\n\n")
                        elif etype == "usage":
                            await queue.put(f"data: {json.dumps({'id': chunk_id, 'object': 'chat.completion.chunk', 'created': created, 'model': resolved_model, 'choices': [], 'usage': event['usage']})}\n\n")
                    # Remove ephemeral synthesis instruction so it doesn't leak into next turn.
                    # chat_completions_stream appended the assistant answer to messages, so
                    # messages[-1] is the answer, NOT the ephemeral prompt.  Search backwards.
                    for i in range(len(messages) - 1, -1, -1):
                        if messages[i].get("_ephemeral"):
                            messages.pop(i)
                            break

                    if "".join(acc_text).strip():
                        succeeded = True
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning("Streaming generation failed: %s", exc)
                    if not client_gone["gone"]:
                        await queue.put(f"data: {json.dumps({'error': str(exc)})}\n\n")
                finally:
                    if registered_bg:
                        _active_bg_generations -= 1

                await queue.put("data: [DONE]\n\n")
                # Wait for the consumer to finish consuming or to disconnect.
                # If neither ever surfaces (half-open connection), time out and
                # persist the fallback so the pending status cannot stick.
                try:
                    await asyncio.wait_for(consumer_done.wait(), timeout=30)
                except asyncio.TimeoutError:
                    client_gone["gone"] = True
                    logger.info(
                        "chat: consumer did not finish for %s; persisting fallback",
                        session_id,
                    )

                if succeeded and persist_username and session_id:
                    # The client normally persists its own copy (with tool-call
                    # parts and metadata) right after receiving the stream. This
                    # path is the fallback for when it never received it.
                    #
                    # We can't just test client_gone: a sleeping machine leaves
                    # the TCP connection half-open with no FIN, so the disconnect
                    # never surfaces as a CancelledError — generation completes
                    # here but the client got nothing. Instead, wait out the
                    # client's sync debounce and persist only if its copy never
                    # landed.  INSERT OR IGNORE makes a double write harmless.
                    msg_id = registered_msg_id or f"{session_id}-gen-{int(time.time())}"
                    needs_fallback = client_gone["gone"]
                    if not needs_fallback and assistant_message_id:
                        await asyncio.sleep(_PERSIST_GRACE_SECONDS)
                        from chat_history_store import message_exists
                        needs_fallback = not message_exists(
                            assistant_message_id, session_id, persist_username
                        )

                    if needs_fallback:
                        full_text = "".join(acc_text).strip()
                        full_reasoning = "".join(acc_reasoning).strip()
                        try:
                            from chat_history_store import append_thread_messages
                            _now = datetime.now(timezone.utc).isoformat()
                            append_thread_messages(
                                thread_id=session_id,
                                username=persist_username,
                                title=None,
                                updated_at=_now,
                                messages=[{
                                    "id": msg_id,
                                    "role": "assistant",
                                    "content": [{"type": "text", "text": full_text}],
                                    "reasoning_content": full_reasoning or None,
                                    "parent_id": parent_id,
                                    "created_at": _now,
                                }],
                            )
                            logger.info(
                                "chat: persisted generation for thread %s that the "
                                "client never synced (client_gone=%s)",
                                session_id, client_gone["gone"],
                            )
                        except Exception as exc:
                            logger.warning(
                                "chat: failed to persist fallback generation for %s: %s",
                                session_id, exc,
                            )

            if persist_username and session_id and registered_msg_id:
                register(persist_username, session_id, registered_msg_id, parent_id)

            task = asyncio.create_task(_run_generation())
            _background_tasks.add(task)
            task.add_done_callback(_background_tasks.discard)
            if persist_username and session_id and registered_msg_id:
                # Keep the pending flag until the task has finished persisting
                # the answer; the client polls this to know when to re-fetch.
                task.add_done_callback(
                    lambda _finished,
                    user=persist_username,
                    thread=session_id,
                    message=registered_msg_id: unregister(user, thread, message)
                )

            async def event_generator():
                try:
                    while True:
                        chunk = await queue.get()
                        yield chunk
                        if chunk == "data: [DONE]\n\n":
                            break
                except asyncio.CancelledError:
                    # Client disconnected mid-stream — the background task keeps
                    # running and will persist the completed generation.
                    client_gone["gone"] = True
                    raise
                finally:
                    consumer_done.set()

            return StreamingResponse(event_generator(), media_type="text/event-stream")
        else:
            # ── Non-streaming tool resolution ──────────────────────
            try:
                messages = await _resolve_tool_calls(list(messages), wiki_tools, resolved_model, thinking=thinking)
                if messages and messages[-1].get("role") == "assistant" and messages[-1].get("content") and not messages[-1].get("tool_calls"):
                    messages.pop()
                messages.append({"role": "user", "content": CHAT_SYNTHESIS_PROMPT, "_ephemeral": True})
            except Exception as exc:
                logger.warning("Tool-calling retrieval failed, falling back: %s", exc)
                if query:
                    messages, _ = _inject_rag_context(messages, query)
    else:
        if query:
            messages, _ = _inject_rag_context(messages, query)

        if stream:
            return StreamingResponse(
                _legacy_stream(
                    messages,
                    resolved_model,
                    temperature,
                    max_tokens,
                    thinking,
                ),
                media_type="text/event-stream",
            )

    # ── Non-streaming final response ───────────────────────────────

    if not stream:
        result = await chat_completions_non_streaming(messages, model=resolved_model, temperature=temperature, max_tokens=max_tokens, tools=tools, response_format=response_format, thinking=thinking)
        # Remove ephemeral synthesis instruction so it doesn't leak into the response
        for i in range(len(messages) - 1, -1, -1):
            if messages[i].get("_ephemeral"):
                messages.pop(i)
                break
        if "error" in result:
            raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=result["error"])
        result["model"] = resolved_model
        return result


# ── Ask-user answer delivery ────────────────────────────────────────


@router.post("/api/chat/tool-answer")
async def chat_tool_answer(request: Request):
    """Deliver a user's answer to a paused ask_user_question tool call.

    The in-flight generation is blocked on an asyncio.Event keyed by
    "session_id:tool_call_id". Storing the answer and setting the event wakes
    the generator, which yields tool_end and continues the same stream.
    """
    body = await request.json()
    key = f"{body.get('session_id', '')}:{body.get('tool_call_id', '')}"
    answer = body.get("answer", "")

    if not key or key.startswith(":"):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="session_id and tool_call_id are required")

    event = _chat_ask_events.get(key)
    if event is None:
        # No pause is waiting on this key. Previously we stored the answer and
        # returned 200 anyway, so the UI said "Answer sent" while the tool sat
        # until its timeout and handed the model {"answer": null}. Fail loudly
        # instead — both for the user and so a key mismatch is diagnosable.
        # Log the keys that ARE awaiting: an empty list means the pause never
        # registered or already ended, whereas a non-empty list that excludes
        # `key` means the two sides disagree on the key itself.
        logger.warning(
            "chat: answer arrived for a tool call that is not awaiting input "
            "(session=%r tool_call=%r) — the answer was discarded; awaiting=%r",
            body.get("session_id"), body.get("tool_call_id"), sorted(_chat_ask_events),
        )
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "This question is no longer awaiting an answer — it timed out, was "
                "already answered, or the request is no longer running."
            ),
        )

    _chat_ask_answers[key] = answer
    event.set()
    return {"status": "ok"}


@router.post("/api/chat/tool-approval")
async def chat_tool_approval(request: Request):
    """Deliver the user's approve/reject decision for a paused alpaca_trade call.

    Same pause mechanism as tool-answer, separate payload store — the decision is
    structured ({decision, note}), not free text.

    409 when no pause is in flight: that means the wait already ended (timeout,
    disconnect, or a second click), so returning an error here is what stops a
    stale decision being written after the fact.
    """
    body = await request.json()
    key = f"{body.get('session_id', '')}:{body.get('tool_call_id', '')}"
    decision = str(body.get("decision", "") or "").strip().lower()

    if not key or key.startswith(":"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="session_id and tool_call_id are required",
        )
    if decision not in {"approve", "reject"}:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="decision must be 'approve' or 'reject'",
        )

    event = _chat_ask_events.get(key)
    if event is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "This order is no longer awaiting approval — the request timed "
                "out, was already answered, or the connection dropped. Nothing "
                "was placed."
            ),
        )

    _chat_approval_decisions[key] = {
        "decision": decision,
        "note": body.get("note", ""),
    }
    event.set()
    return {"status": "ok", "decision": decision}


# ── Title generation ────────────────────────────────────────────────


@router.post("/api/chat/generate-title")
async def generate_title(body: dict):
    """Generate a concise chat title from the first user message.

    Calls the upstream LLM directly — no wiki injection, no tools.
    """
    if not llm_available():
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="No upstream LLM configured.")

    user_text = (body.get("userText") or "").strip()
    if not user_text:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="userText is required")

    assistant_text = (body.get("assistantText") or "").strip()

    context = f"User message: {user_text[:400]}"
    if assistant_text:
        context += f"\nAssistant replied: {assistant_text[:200]}"

    messages = [
        {
            "role": "system",
            "content": CHAT_TITLE_GENERATION_PROMPT,
        },
        {"role": "user", "content": context},
    ]

    result = await chat_completions_non_streaming(
        messages,
        temperature=0.2,
        max_tokens=20,
        thinking={"type": "disabled"},
    )

    if "error" in result:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=result["error"])

    raw = result.get("choices", [{}])[0].get("message", {}).get("content", "")
    title = (raw or "").split("\n", 1)[0].strip()
    # Strip common prefixes the model might emit
    title = re.sub(r"^#+\s*", "", title)  # Markdown heading markers
    title = title.replace("Title:", "").replace("title:", "").strip()
    title = title.strip("\"'`")
    # Reject titles that look like full sentences — a real title is 3-8 words
    # and should not contain sentence-ending punctuation or be excessively long.
    if not title or len(title) > 100:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Model returned unusable title")

    return {"title": title}


# ── Chat compaction ──────────────────────────────────────────────────


def _estimate_tokens(content: object, reasoning: str | None = None) -> float:
    """Rough token count using ~2.5 chars per token heuristic.

    Real-world content density varies widely: plain English ~4 chars/tok,
    code ~2-3, JSON ~1.5-2, CJK text <1.  A ratio of 2.5 is conservative
    enough to avoid false negatives (backend reporting 'nothing to compact'
    when the UI counter shows 196k tokens) while not over-estimating clean
    English prose by too much.
    """
    text = ""
    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict):
                block_type = block.get("type", "")
                if block_type == "text":
                    text += str(block.get("text", ""))
                # reasoning / thinking blocks also consume API tokens
                elif block_type in ("reasoning", "thinking"):
                    text += str(block.get("text", ""))
    elif isinstance(content, dict):
        text = str(content)
    elif content is not None:
        text = str(content)
    # Include reasoning_content (stored outside content blocks on DeepSeek/Claude)
    if reasoning:
        text += str(reasoning)
    return len(text) / 2.5


@router.post("/api/chat/threads/{thread_id}/compact")
async def compact_thread(thread_id: str, body: dict):
    """Summarize earlier messages so the LLM sees a compact context.

    Body:
        messages: list of message dicts (role, content, ...)
        max_context_tokens: int (default 128000) — keep this many tokens
            of recent messages verbatim; everything older is summarized

    Returns:
        summary: str — the LLM-generated summary text
        compacted_message_count: int — how many messages were summarized
        kept_message_count: int — how many messages remain verbatim
    """
    if not llm_available():
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                            detail="No upstream LLM configured.")

    messages: list[dict] = body.get("messages", [])
    if not messages:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail="messages is required")

    max_context_tokens = max(4096, int(body.get("max_context_tokens", 128000)))

    # Walk from most recent message backward, accumulating token estimates.
    # Split where cumulative tokens exceed the budget — keep the recent
    # messages verbatim, summarize everything older.
    cumulative = 0.0
    split_at = len(messages)
    for i in range(len(messages) - 1, -1, -1):
        cumulative += _estimate_tokens(
            messages[i].get("content", ""),
            reasoning=messages[i].get("reasoning_content"),
        )
        if cumulative > max_context_tokens:
            split_at = i + 1
            break

    # split_at == len(messages) means the whole conversation fits in budget
    if split_at >= len(messages) - 1:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Conversation fits within {max_context_tokens:,}-token "
                    f"budget — nothing to compact."
        )

    to_summarize = messages[:split_at]
    to_keep = messages[split_at:]

    # Build the compaction prompt with the messages to summarize as context.
    # We format them as a conversation transcript.
    transcript_lines: list[str] = []
    for m in to_summarize:
        role = m.get("role", "unknown")
        content = m.get("content", "")
        if isinstance(content, list):
            # Content blocks: extract text parts
            parts = []
            for block in content:
                if isinstance(block, dict) and block.get("type") == "text":
                    parts.append(str(block.get("text", "")))
            content = "\n".join(parts) if parts else "(non-text content)"
        elif isinstance(content, dict):
            content = json.dumps(content)
        elif content is None:
            content = "(empty)"
        transcript_lines.append(f"[{role}]: {str(content)[:2000]}")

    # Cap transcript at ~32k tokens so the compaction LLM call itself
    # doesn't exceed context.  Drop oldest messages first, add a note.
    _MAX_TRANSCRIPT_CHARS = 128_000  # ~32k tokens at 4 chars/token
    _total_chars = sum(len(line) + 2 for line in transcript_lines)
    if _total_chars > _MAX_TRANSCRIPT_CHARS:
        _kept_lines: list[str] = []
        _running = 0
        for line in reversed(transcript_lines):
            _line_len = len(line) + 2
            if _running + _line_len > _MAX_TRANSCRIPT_CHARS:
                break
            _kept_lines.append(line)
            _running += _line_len
        _dropped = len(transcript_lines) - len(_kept_lines)
        transcript_lines = list(reversed(_kept_lines))
        _note = (
            f"[system]: (Transcript truncated: {_dropped} oldest messages "
            f"dropped to stay within context limit. The summary below covers "
            f"the full conversation including these dropped messages.)"
        )
        transcript_lines.insert(0, _note)

    transcript = "\n\n".join(transcript_lines)

    compact_messages = [
        {"role": "system", "content": CHAT_COMPACT_PROMPT},
        {"role": "user", "content": f"Conversation to summarize:\n\n{transcript}"},
    ]

    result = await chat_completions_non_streaming(
        compact_messages,
        temperature=0.2,
        max_tokens=4096,
    )

    if "error" in result:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY,
                            detail=f"LLM call failed: {result['error']}")

    raw = result.get("choices", [{}])[0].get("message", {}).get("content", "")
    if not raw:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY,
                            detail="LLM returned empty compaction summary")

    # Strip <analysis> scratchpad, keep <summary> content
    import re as _re
    summary = _re.sub(r"<analysis>[\s\S]*?</analysis>", "", raw).strip()
    summary_match = _re.search(r"<summary>([\s\S]*?)</summary>", summary)
    if summary_match:
        summary = summary_match.group(1).strip()
    # If no XML tags found, use the raw output as-is

    logger.info("Compact: thread=%s summarized=%d keep=%d chars=%d",
                thread_id, len(to_summarize), len(to_keep), len(summary))

    return {
        "summary": summary,
        "compacted_message_count": len(to_summarize),
        "kept_message_count": len(to_keep),
    }


# ── OpenAI-compatible /v1 passthrough ──────────────────────────────


@router.api_route("/{path:path}", methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"])
async def openai_passthrough(request: Request, path: str):
    if not llm_available():
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="No upstream LLM configured.")

    base = _base_url()
    target_url = f"{base}/{path}"

    import httpx

    body = None
    if request.method in ("POST", "PUT", "PATCH"):
        body = await request.body()

    headers = dict(request.headers)
    headers.pop("host", None)
    headers["authorization"] = _headers().get("Authorization", "")

    async with httpx.AsyncClient(timeout=_LLM_TIMEOUT_SECONDS) as client:
        response = await client.request(request.method, target_url, content=body, headers=headers)
        return StreamingResponse(
            response.aiter_bytes(),
            status_code=response.status_code,
            headers=dict(response.headers),
            media_type=response.headers.get("content-type", "application/json"),
        )
