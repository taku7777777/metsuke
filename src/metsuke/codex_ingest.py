"""Codex CLI rollout ingestion into the shared metsuke ledger."""

from __future__ import annotations

import datetime as dt
import json
import re
import time
from pathlib import Path

from . import archiver, config
from .redaction import redact

_THREAD_ID = re.compile(
    r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.jsonl$",
    re.IGNORECASE,
)
_IGNORED_TOP_LEVEL = {"world_state"}
_IGNORED_EVENT_MESSAGES = {
    "agent_message",
    "compacted",
    "reasoning",
    "message",
    "task_started",
    "task_complete",
    "thread_settings_applied",
    "sub_agent_activity",
    "inter_agent_communication_metadata",
}
_IGNORED_RESPONSE_ITEMS = {"reasoning", "message", "agent_message"}


def _timestamp(record: dict) -> float | None:
    value = record.get("timestamp")
    if not value:
        return None
    try:
        return dt.datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _quarantine_text(value: bytes | str) -> str:
    text = value.decode("utf-8", "replace") if isinstance(value, bytes) else value
    return redact(text)[0][:4000]


def _quarantine(conn, stats, source: str, reason: str, raw: bytes | str) -> None:
    conn.execute(
        "INSERT INTO quarantine VALUES (?,?,?,?)",
        (time.time(), source, reason[:200], _quarantine_text(raw)),
    )
    stats.quarantined += 1


def _thread_id_from_path(path: str) -> str | None:
    match = _THREAD_ID.search(Path(path).name)
    return match.group(1) if match else None


def _state(conn, thread_id: str):
    return conn.execute(
        "SELECT * FROM codex_thread_state WHERE thread_id=?", (thread_id,)
    ).fetchone()


def _update_state(conn, thread_id: str, **values) -> None:
    columns = (
        "model",
        "effort",
        "approval_policy",
        "cwd",
        "prompt_id",
        "meta_thread_id",
    )
    current = _state(conn, thread_id)
    merged = {
        column: (
            values[column]
            if values.get(column) is not None
            else current[column] if current is not None else None
        )
        for column in columns
    }
    conn.execute(
        """INSERT INTO codex_thread_state
           (thread_id,model,effort,approval_policy,cwd,prompt_id,meta_thread_id)
           VALUES (?,?,?,?,?,?,?)
           ON CONFLICT(thread_id) DO UPDATE SET
             model=excluded.model,
             effort=excluded.effort,
             approval_policy=excluded.approval_policy,
             cwd=excluded.cwd,
             prompt_id=excluded.prompt_id,
             meta_thread_id=excluded.meta_thread_id""",
        (thread_id, *(merged[column] for column in columns)),
    )


def _meta_thread_id(conn, path_thread_id: str) -> str:
    state = _state(conn, path_thread_id)
    if state is not None and state["meta_thread_id"]:
        return state["meta_thread_id"]
    return path_thread_id


def _source_kind(source) -> str | None:
    if isinstance(source, str):
        return source
    if not isinstance(source, dict) or not source:
        return None
    subagent = source.get("subagent")
    if isinstance(subagent, dict):
        if isinstance(subagent.get("other"), str):
            return subagent["other"]
        if subagent:
            return next(iter(subagent))
        return "subagent"
    return next(iter(source))


def _identity(conn, thread_id: str) -> tuple[str, str | None, str]:
    agent = conn.execute(
        "SELECT session_id FROM agent WHERE agent_id=?", (thread_id,)
    ).fetchone()
    if agent is not None:
        return agent["session_id"], thread_id, f"{agent['session_id']}/{thread_id}"
    session = conn.execute(
        "SELECT session_id FROM session WHERE session_id=?", (thread_id,)
    ).fetchone()
    session_id = session["session_id"] if session is not None else thread_id
    return session_id, None, session_id


def _ingest_session_meta(conn, record: dict, path_thread_id: str) -> None:
    payload = record.get("payload")
    if not isinstance(payload, dict):
        raise ValueError("Codex session_meta missing payload")
    content_thread_id = payload.get("id")
    session_id = payload.get("session_id")
    if not content_thread_id or not session_id:
        raise ValueError("Codex session_meta missing id or session_id")
    state = _state(conn, path_thread_id)
    if state is None or not state["meta_thread_id"]:
        _update_state(conn, path_thread_id, meta_thread_id=content_thread_id)
    cwd = payload.get("cwd")
    project = Path(cwd).name if isinstance(cwd, str) and cwd else None
    git = payload.get("git") if isinstance(payload.get("git"), dict) else {}
    cli_version = payload.get("cli_version")
    ts = _timestamp(record)
    conn.execute(
        """INSERT INTO session
           (session_id,project,git_branch,cc_version,first_ts,last_ts,provider)
           VALUES (?,?,?,?,?,?, 'openai')
           ON CONFLICT(session_id) DO UPDATE SET
             project=COALESCE(excluded.project,session.project),
             git_branch=COALESCE(excluded.git_branch,session.git_branch),
             cc_version=COALESCE(excluded.cc_version,session.cc_version),
             first_ts=MIN(COALESCE(session.first_ts,excluded.first_ts),
                          COALESCE(excluded.first_ts,session.first_ts)),
             last_ts=MAX(COALESCE(session.last_ts,excluded.last_ts),
                         COALESCE(excluded.last_ts,session.last_ts)),
             provider='openai'""",
        (
            session_id,
            project,
            git.get("branch"),
            f"codex/{cli_version}" if cli_version else "codex",
            ts,
            ts,
        ),
    )
    if content_thread_id != session_id:
        conn.execute(
            """INSERT INTO agent
               (agent_id,session_id,agent_type,parent_tool_use_id,resolved_model)
               VALUES (?,?,?,NULL,?)
               ON CONFLICT(agent_id) DO UPDATE SET
                 session_id=excluded.session_id,
                 agent_type=COALESCE(excluded.agent_type,agent.agent_type),
                 resolved_model=COALESCE(excluded.resolved_model,agent.resolved_model)""",
            (
                content_thread_id,
                session_id,
                _source_kind(payload.get("source")),
                payload.get("model"),
            ),
        )


def _ingest_turn_context(conn, record: dict, thread_id: str, rel: str) -> None:
    payload = record.get("payload")
    if not isinstance(payload, dict):
        raise ValueError("Codex turn_context missing payload")
    _update_state(
        conn,
        thread_id,
        model=payload.get("model"),
        effort=payload.get("effort"),
        approval_policy=payload.get("approval_policy"),
        cwd=payload.get("cwd"),
    )
    meta_thread_id = _meta_thread_id(conn, thread_id)
    session_id, agent_id, _ = _identity(conn, meta_thread_id)
    if agent_id and payload.get("model"):
        conn.execute(
            "UPDATE agent SET resolved_model=? WHERE agent_id=?",
            (payload["model"], agent_id),
        )
    mode = payload.get("approval_policy")
    ts = _timestamp(record)
    if agent_id is None and mode and ts is not None:
        conn.execute(
            """INSERT OR IGNORE INTO permission_mode_event
               (session_id,ts,mode,raw_path,ts_source,src)
               VALUES (?,?,?,?, 'observed','codex')""",
            (session_id, ts, str(mode), rel),
        )


def _ingest_prompt(conn, record: dict, thread_id: str) -> None:
    payload = record.get("payload")
    if not isinstance(payload, dict):
        raise ValueError("Codex user_message missing payload")
    timestamp = record.get("timestamp")
    ts = _timestamp(record)
    if not timestamp or ts is None:
        raise ValueError("Codex user_message missing timestamp")
    meta_thread_id = _meta_thread_id(conn, thread_id)
    prompt_id = f"codex:{meta_thread_id}:{timestamp}"
    message = payload.get("message")
    if not isinstance(message, str):
        message = json.dumps(message, ensure_ascii=False, separators=(",", ":"))
    clean, _ = redact(message)
    session_id, _, _ = _identity(conn, meta_thread_id)
    conn.execute(
        """INSERT INTO prompt (prompt_id,session_id,ts,text)
           VALUES (?,?,?,?)
           ON CONFLICT(prompt_id) DO NOTHING""",
        (prompt_id, session_id, ts, clean[:20000]),
    )
    _update_state(conn, thread_id, prompt_id=prompt_id)


def _ingest_token_count(
    conn,
    record: dict,
    thread_id: str,
    rel: str,
    known: set,
    stats,
    parser_version: int,
) -> None:
    payload = record.get("payload")
    info = payload.get("info") if isinstance(payload, dict) else None
    if info is None:
        return
    if not isinstance(info, dict):
        raise ValueError("Codex token_count info is not an object")
    total = info.get("total_token_usage")
    last = info.get("last_token_usage")
    if not isinstance(total, dict) or not isinstance(last, dict):
        raise ValueError("Codex token_count missing total or last usage")
    total_tokens = total.get("total_tokens")
    if total_tokens is None:
        raise ValueError("Codex token_count missing total_tokens")
    usage_fields = (
        "input_tokens",
        "cached_input_tokens",
        "cache_write_input_tokens",
        "output_tokens",
        "reasoning_output_tokens",
    )
    if all(int(last.get(field, 0) or 0) == 0 for field in usage_fields):
        return
    meta_thread_id = _meta_thread_id(conn, thread_id)
    request_id = f"codex:{meta_thread_id}:{int(total_tokens)}"
    state = _state(conn, thread_id)
    model = state["model"] if state is not None else None
    effort = state["effort"] if state is not None else None
    prompt_id = state["prompt_id"] if state is not None else None
    if model and model not in known:
        conn.execute(
            "INSERT OR IGNORE INTO regime_event VALUES (?,?,?)",
            (_timestamp(record) or time.time(), "model_new", model),
        )
        known.add(model)
        stats.new_models.append(model)
    input_tokens = int(last.get("input_tokens", 0) or 0)
    cached_tokens = int(last.get("cached_input_tokens", 0) or 0)
    if cached_tokens > input_tokens:
        raise ValueError("Codex cached_input_tokens exceeds input_tokens")
    session_id, agent_id, lineage_id = _identity(conn, meta_thread_id)
    ts = _timestamp(record)
    conn.execute(
        """INSERT INTO request
           (request_id,session_id,agent_id,lineage_id,prompt_id,ts,model,
            input_tok,output_tok,cache_read_tok,cache_w5m_tok,cache_w1h_tok,
            is_synthetic,is_interrupted,on_main_path,source,parser_version,raw_path,
            effort,provider,reasoning_tok,end_ts)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,0,0,0,1,'codex',?,?,?,'openai',?,?)
           ON CONFLICT(request_id) DO UPDATE SET
             session_id=excluded.session_id,
             agent_id=excluded.agent_id,
             lineage_id=excluded.lineage_id,
             prompt_id=excluded.prompt_id,
             ts=excluded.ts,
             model=excluded.model,
             input_tok=excluded.input_tok,
             output_tok=excluded.output_tok,
             cache_read_tok=excluded.cache_read_tok,
             cache_w5m_tok=excluded.cache_w5m_tok,
             cache_w1h_tok=excluded.cache_w1h_tok,
             source='codex',
             parser_version=excluded.parser_version,
             raw_path=excluded.raw_path,
             effort=excluded.effort,
             provider='openai',
             reasoning_tok=excluded.reasoning_tok,
             end_ts=excluded.end_ts""",
        (
            request_id,
            session_id,
            agent_id,
            lineage_id,
            prompt_id,
            ts,
            model,
            input_tokens - cached_tokens,
            int(last.get("output_tokens", 0) or 0),
            cached_tokens,
            int(last.get("cache_write_input_tokens", 0) or 0),
            parser_version,
            rel,
            effort,
            int(last.get("reasoning_output_tokens", 0) or 0),
            ts,
        ),
    )


def _output_error(output) -> int:
    value = output
    if isinstance(output, str):
        try:
            value = json.loads(output)
        except (TypeError, ValueError):
            return 0
    if isinstance(value, dict):
        return int(
            value.get("is_error") is True
            or value.get("success") is False
            or (value.get("error") not in (None, "", False))
        )
    return 0


def _ingest_tool_call(conn, record: dict, thread_id: str) -> None:
    payload = record.get("payload")
    if not isinstance(payload, dict) or not payload.get("call_id"):
        raise ValueError("Codex tool call missing call_id")
    session_id, agent_id, _ = _identity(conn, _meta_thread_id(conn, thread_id))
    state = _state(conn, thread_id)
    prompt_id = state["prompt_id"] if state is not None else None
    conn.execute(
        """INSERT INTO tool_call
           (tool_use_id,session_id,agent_id,prompt_id,name,ts)
           VALUES (?,?,?,?,?,?)
           ON CONFLICT(tool_use_id) DO UPDATE SET
             session_id=COALESCE(tool_call.session_id,excluded.session_id),
             agent_id=COALESCE(tool_call.agent_id,excluded.agent_id),
             prompt_id=COALESCE(tool_call.prompt_id,excluded.prompt_id),
             name=COALESCE(tool_call.name,excluded.name),
             ts=COALESCE(tool_call.ts,excluded.ts)""",
        (
            payload["call_id"],
            session_id,
            agent_id,
            prompt_id,
            payload.get("name"),
            _timestamp(record),
        ),
    )


def _ingest_tool_output(conn, record: dict) -> None:
    payload = record.get("payload")
    if not isinstance(payload, dict) or not payload.get("call_id"):
        raise ValueError("Codex tool output missing call_id")
    output = payload.get("output")
    serialized = json.dumps(output, ensure_ascii=False, separators=(",", ":"))
    conn.execute(
        """INSERT INTO tool_call (tool_use_id,is_error,result_bytes,result_ts)
           VALUES (?,?,?,?)
           ON CONFLICT(tool_use_id) DO UPDATE SET
             is_error=excluded.is_error,
             result_bytes=excluded.result_bytes,
             result_ts=excluded.result_ts""",
        (
            payload["call_id"],
            _output_error(output),
            len(serialized.encode()),
            _timestamp(record),
        ),
    )


def _changed_lines(change: dict) -> int:
    diff = change.get("unified_diff")
    if isinstance(diff, str):
        return sum(
            1
            for line in diff.splitlines()
            if (line.startswith("+") and not line.startswith("+++"))
            or (line.startswith("-") and not line.startswith("---"))
        )
    content = change.get("content")
    return len(content.splitlines()) if isinstance(content, str) else 0


def _ingest_patch(conn, record: dict) -> None:
    payload = record.get("payload")
    if not isinstance(payload, dict) or not payload.get("call_id"):
        raise ValueError("Codex patch_apply_end missing call_id")
    changes = payload.get("changes")
    if not isinstance(changes, dict):
        changes = {}
    paths = sorted(str(path) for path in changes)
    lines_changed = sum(
        _changed_lines(change) for change in changes.values() if isinstance(change, dict)
    )
    conn.execute(
        """INSERT INTO tool_call
           (tool_use_id,is_error,file_path,lines_changed,result_ts)
           VALUES (?,?,?,?,?)
           ON CONFLICT(tool_use_id) DO UPDATE SET
             is_error=excluded.is_error,
             file_path=excluded.file_path,
             lines_changed=excluded.lines_changed,
             result_ts=COALESCE(tool_call.result_ts,excluded.result_ts)""",
        (
            payload["call_id"],
            0 if payload.get("success", payload.get("status") == "completed") else 1,
            paths[0] if paths else None,
            lines_changed,
            _timestamp(record),
        ),
    )


def _ingest_web_search(conn, record: dict, thread_id: str) -> None:
    payload = record.get("payload")
    if not isinstance(payload, dict) or not payload.get("call_id"):
        raise ValueError("Codex web_search_end missing call_id")
    session_id, agent_id, _ = _identity(conn, _meta_thread_id(conn, thread_id))
    state = _state(conn, thread_id)
    conn.execute(
        """INSERT INTO tool_call
           (tool_use_id,session_id,agent_id,prompt_id,name,ts,result_ts)
           VALUES (?,?,?,?, 'web_search',?,?)
           ON CONFLICT(tool_use_id) DO UPDATE SET
             name='web_search',
             result_ts=excluded.result_ts""",
        (
            payload["call_id"],
            session_id,
            agent_id,
            state["prompt_id"] if state is not None else None,
            _timestamp(record),
            _timestamp(record),
        ),
    )


def _ingest_compaction(conn, record: dict, thread_id: str) -> None:
    ts = _timestamp(record)
    if ts is None:
        raise ValueError("Codex compaction missing timestamp")
    state = _state(conn, thread_id)
    meta_thread_id = _meta_thread_id(conn, thread_id)
    payload_json = json.dumps(
        {
            "source": "codex",
            "thread_id": meta_thread_id,
            "timestamp": record["timestamp"],
        },
        separators=(",", ":"),
    )
    conn.execute(
        "INSERT OR IGNORE INTO hook_event VALUES (?,?,?,?,?)",
        (
            ts,
            "PostCompact",
            _identity(conn, meta_thread_id)[0],
            state["prompt_id"] if state is not None else None,
            payload_json,
        ),
    )


def _ingest_event(conn, record: dict, thread_id: str, rel: str, known, stats, version) -> None:
    payload = record.get("payload")
    subtype = payload.get("type") if isinstance(payload, dict) else None
    if subtype == "user_message":
        _ingest_prompt(conn, record, thread_id)
    elif subtype == "token_count":
        _ingest_token_count(conn, record, thread_id, rel, known, stats, version)
    elif subtype == "patch_apply_end":
        _ingest_patch(conn, record)
    elif subtype == "web_search_end":
        _ingest_web_search(conn, record, thread_id)
    elif subtype == "turn_aborted":
        prefix = f"codex:{_meta_thread_id(conn, thread_id)}:"
        abort_ts = _timestamp(record)
        if abort_ts is None:
            raise ValueError("Codex turn_aborted missing timestamp")
        total_offset = len(prefix) + 1
        conn.execute(
            """UPDATE request SET is_interrupted=1
               WHERE request_id=(
                 SELECT request_id FROM request
                 WHERE source='codex' AND substr(request_id,1,?)=?
                   AND ts<=?
                 ORDER BY ts DESC,
                          CAST(substr(request_id,?) AS INTEGER) DESC
                 LIMIT 1)""",
            (len(prefix), prefix, abort_ts, total_offset),
        )
    elif subtype in {"context_compacted", "compacted"}:
        _ingest_compaction(conn, record, thread_id)
    elif subtype in _IGNORED_EVENT_MESSAGES:
        return
    else:
        raise ValueError(f"unknown Codex event_msg type: {subtype!r}")


def _ingest_response_item(conn, record: dict, thread_id: str) -> None:
    payload = record.get("payload")
    subtype = payload.get("type") if isinstance(payload, dict) else None
    if subtype in {"custom_tool_call", "function_call"}:
        _ingest_tool_call(conn, record, thread_id)
    elif subtype in {"custom_tool_call_output", "function_call_output"}:
        _ingest_tool_output(conn, record)
    elif subtype == "compacted":
        _ingest_compaction(conn, record, thread_id)
    elif subtype in _IGNORED_RESPONSE_ITEMS:
        return
    else:
        raise ValueError(f"unknown Codex response_item type: {subtype!r}")


def ingest_segment(conn, entry: dict, stats, known: set, *, parser_version: int) -> None:
    """Replay one archived Codex JSONL segment using only content-derived IDs."""
    seg = config.segments_dir() / entry["seg"]
    try:
        raw = archiver._decompress(seg.read_bytes(), entry.get("codec", "zstd"))
    except Exception as exc:
        _quarantine(conn, stats, entry["path"], f"segment read failed: {exc!r}", b"")
        return
    thread_id = _thread_id_from_path(entry["path"])
    for line in raw.splitlines():
        if not line.strip():
            continue
        stats.records += 1
        try:
            record = json.loads(line)
            record_type = record.get("type")
            if record_type == "session_meta":
                if thread_id is None:
                    payload = record.get("payload") or {}
                    thread_id = payload.get("id")
                if thread_id is None:
                    raise ValueError("Codex rollout path and session_meta have no thread id")
                _ingest_session_meta(conn, record, thread_id)
            elif thread_id is None:
                raise ValueError("Codex rollout path has no thread id")
            elif record_type == "turn_context":
                _ingest_turn_context(conn, record, thread_id, entry["path"])
            elif record_type == "event_msg":
                _ingest_event(
                    conn,
                    record,
                    thread_id,
                    entry["path"],
                    known,
                    stats,
                    parser_version,
                )
            elif record_type == "response_item":
                _ingest_response_item(conn, record, thread_id)
            elif record_type == "compacted":
                _ingest_compaction(conn, record, thread_id)
            elif record_type in _IGNORED_TOP_LEVEL:
                continue
            elif record_type == "inter_agent_communication_metadata":
                continue
            else:
                raise ValueError(f"unknown Codex record type: {record_type!r}")
        except Exception as exc:
            _quarantine(conn, stats, entry["path"], repr(exc), line)
