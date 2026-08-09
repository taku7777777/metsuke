"""Ingester: replays the archive manifest into ledger.db (single writer).

The archive is the ONLY input — live ingest and `metsuke rebuild` are the same code
path, so "not archived" implies "not analyzed" and the ledger is always
reconstructible. Intake rules (docs/02 §2) are enforced here and frozen by
golden-fixture tests:
  1. dedupe by requestId (one API response spans multiple assistant records)
  2. branches kept (billing truth), narrative flag deferred
  3. subagents linked via agentId + meta.json toolUseId
  4. unknown/unparsable lines quarantined, never dropped
  5. lineage = session × agent
  6. interrupted requests: output_tokens is trusted iff stop_reason is set;
     NULL only for a genuine mid-stream cut, while is_interrupted is always recorded
  7. (OTel enrichment — Stage 5)
  8. agent requests: causal prompt_id via parent_tool_use_id overrides the
     time-sliced observed value; unresolved chains keep the observed value
  9. task-notification pseudo-prompts fold into their spawn-origin prompt via
     tool-use-id, then task-id fallback; head-anchored only, unresolved kept
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import archiver, codex_ingest, config, derive, ledger, official_cost
from .config import PARSER_VERSION, normalize_model as _norm_model
from .derive import (
    _derive_commits as _derive_commits,
    _derive_nudges as _derive_nudges,
    _derive_prompt_attribution as _derive_prompt_attribution,
    _derive_workflow_links as _derive_workflow_links,
)
from .redaction import REDACTION_VERSION, redact

_ITERATION_KINDS = {"message", "advisor_message", "fallback_message"}
_IGNORED_TRANSCRIPT_TYPES = {
    "agent-name",
    "ai-title",
    "attachment",
    "custom-title",
    "file-history-delta",
    "file-history-snapshot",
    "frame-link",
    "last-prompt",
    "mode",
    "pr-link",
    "progress",
    "queue-operation",
    "result",
    "started",
    "summary",
    "system",
}
_OTEL_SAFE_ATTRIBUTES = {
    "event.name", "event.sequence", "session.id", "prompt.id", "request_id",
    "model", "effort", "query_source", "speed", "input_tokens", "output_tokens",
    "cache_read_tokens", "cache_creation_tokens", "cost_usd", "duration_ms",
    "error", "status_code", "attempt", "agent.name", "skill.name", "plugin.name",
    "marketplace.name", "mcp_server.name", "mcp_tool.name", "workflow.run_id",
    "tool_name", "tool_use_id", "decision", "source", "tool_source",
    "from_mode", "to_mode", "trigger",
}
def _purge_now_ignored_quarantine(conn) -> None:
    """Drop only legacy unknown-type quarantines now classified as metadata."""
    reasons = [
        repr(ValueError(f"unknown transcript record type: {record_type!r}"))
        for record_type in sorted(_IGNORED_TRANSCRIPT_TYPES | {"permission-mode"})
    ]
    reasons.append(
        repr(ValueError("permission-mode record missing session, timestamp, or mode"))
    )
    placeholders = ",".join("?" for _ in reasons)
    conn.execute(
        f"""DELETE FROM quarantine
             WHERE reason IN ({placeholders})""",
        reasons,
    )


def _quarantine_text(value: bytes | str) -> str:
    text = value.decode("utf-8", "replace") if isinstance(value, bytes) else value
    return redact(text)[0][:4000]


@dataclass
class IngestStats:
    segments: int = 0
    records: int = 0
    quarantined: int = 0
    new_models: list[str] = field(default_factory=list)


def _ts(record: dict) -> float | None:
    t = record.get("timestamp")
    if not t:
        return None
    try:
        return dt.datetime.fromisoformat(t.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _path_context(rel: str) -> dict:
    """Derive project/session/agent identity from the archive-relative path."""
    path = Path(rel)
    parts = path.parts
    project = path.parent.name if path.is_absolute() else (parts[0] if parts else None)
    ctx = {"project": project, "agent_id": None, "session_id": None}
    if "subagents" in parts:
        i = parts.index("subagents")
        ctx["session_id"] = parts[i - 1] if i >= 1 else None
        stem = Path(parts[-1]).name
        m = re.match(r"agent-([0-9a-f]+)", stem)
        if m:
            ctx["agent_id"] = m.group(1)
    elif path.suffix == ".jsonl" and (path.is_absolute() or len(parts) == 2):
        ctx["session_id"] = path.stem
    return ctx


def run(conn=None, from_start: bool = False) -> IngestStats:
    own = conn is None
    if own:
        conn = ledger.connect()
    stats = IngestStats()
    _archive_spool()
    known = ledger.known_models(conn)
    _purge_now_ignored_quarantine(conn)
    # prompt attribution state (assistant records carry no promptId on real data)
    state: dict[str, str] = {
        r[0]: r[1] for r in conn.execute("SELECT lineage_id, prompt_id FROM lineage_state")
    }

    pos = 0
    byte_offset = 0
    if not from_start:
        row = conn.execute("SELECT value FROM meta WHERE key='manifest_pos'").fetchone()
        pos = int(row[0]) if row else 0
        row = conn.execute(
            "SELECT value FROM meta WHERE key='manifest_byte_offset'"
        ).fetchone()
        byte_offset = int(row[0]) if row else 0

    mp = config.manifest_path()
    if not mp.exists():
        derive._derive_workflow_links(conn)
        derive._derive_prompt_attribution(conn)
        derive._derive_nudges(conn)
        derive._derive_judgments(conn)
        derive._derive_commits(conn)
        derive._derive_otel(conn)
        official_cost.ingest(conn)
        conn.execute(
            "INSERT OR REPLACE INTO meta VALUES ('redaction_version', ?)",
            (str(REDACTION_VERSION),),
        )
        conn.execute(
            "INSERT INTO ingest_log VALUES (?,?,?,?,?,?)",
            (time.time(), 0, 0, 0, 0, PARSER_VERSION),
        )
        conn.commit()
        return stats
    with open(mp, "rb") as f:
        if byte_offset == 0 and pos > 0:
            # One-time migration from the legacy line cursor.
            for _ in range(pos):
                if not f.readline():
                    raise ValueError("manifest line cursor exceeds file length")
            byte_offset = f.tell()
        if byte_offset > mp.stat().st_size:
            raise ValueError("manifest byte cursor exceeds file length")
        f.seek(byte_offset)
        lines = f.readlines()
        new_byte_offset = f.tell()

    for entry_line in lines:
        if not entry_line.strip():
            continue
        entry = json.loads(entry_line)
        stats.segments += 1
        if stats.segments % 200 == 0:
            conn.commit()  # bound WAL size on large replays; upserts keep this idempotent
        if entry["kind"] == "hooks":
            _ingest_hooks(conn, entry, stats)
            continue
        if entry["kind"] == "otel":
            _ingest_otel(conn, entry, stats)
            continue
        if entry["kind"] == "codex":
            codex_ingest.ingest_segment(
                conn, entry, stats, known, parser_version=PARSER_VERSION
            )
            continue
        if entry["kind"] == "snapshot" and entry["path"].endswith(".meta.json"):
            _ingest_meta_json(conn, entry, stats)
            continue
        if entry["kind"] != "jsonl":
            continue
        ctx = _path_context(entry["path"])
        seg = config.segments_dir() / entry["seg"]
        try:
            raw = archiver._decompress(seg.read_bytes(), entry.get("codec", "zstd"))
        except OSError as e:
            conn.execute(
                "INSERT INTO quarantine VALUES (?,?,?,?)",
                (time.time(), entry["seg"], f"segment read failed: {e}", ""),
            )
            stats.quarantined += 1
            continue
        generation = int(entry.get("gen", 1))
        state_row = conn.execute(
            """SELECT last_ts FROM transcript_file_state
               WHERE raw_path=? AND generation=?""",
            (entry["path"], generation),
        ).fetchone()
        previous_ts = state_row["last_ts"] if state_row else None

        parsed = []
        for line in raw.splitlines():
            if not line.strip():
                continue
            stats.records += 1
            try:
                parsed.append((line, json.loads(line)))
            except Exception as e:  # quarantine, never drop
                conn.execute(
                    "INSERT INTO quarantine VALUES (?,?,?,?)",
                    (
                        time.time(), entry["path"], repr(e)[:200],
                        _quarantine_text(line),
                    ),
                )
                stats.quarantined += 1

        # permission-mode records have no timestamp.  Keep the closest earlier
        # observed timestamp, including across archived segments; only a record
        # at the beginning of a file falls back to the closest later timestamp.
        next_timestamps: list[float | None] = [None] * len(parsed)
        next_ts = None
        for index in range(len(parsed) - 1, -1, -1):
            next_timestamps[index] = next_ts
            observed_ts = _ts(parsed[index][1])
            if observed_ts is not None:
                next_ts = observed_ts

        for index, (line, rec) in enumerate(parsed):
            observed_ts = _ts(rec)
            inferred_ts = None
            if rec.get("type") == "permission-mode" and observed_ts is None:
                inferred_ts = (
                    previous_ts
                    if previous_ts is not None
                    else next_timestamps[index]
                )
            try:
                _ingest_record(
                    conn,
                    rec,
                    ctx,
                    entry["path"],
                    known,
                    stats,
                    state,
                    inferred_ts=inferred_ts,
                )
            except Exception as e:  # quarantine, never drop
                conn.execute(
                    "INSERT INTO quarantine VALUES (?,?,?,?)",
                    (
                        time.time(), entry["path"], repr(e)[:200],
                        _quarantine_text(line),
                    ),
                )
                stats.quarantined += 1
            if observed_ts is not None:
                previous_ts = observed_ts

        if previous_ts is not None:
            conn.execute(
                """INSERT INTO transcript_file_state(raw_path,generation,last_ts)
                   VALUES (?,?,?)
                   ON CONFLICT(raw_path,generation) DO UPDATE SET
                     last_ts=excluded.last_ts""",
                (entry["path"], generation, previous_ts),
            )

    derive._derive_workflow_links(conn)
    derive._derive_prompt_attribution(conn)
    for lineage_id, pid in state.items():
        conn.execute(
            "INSERT OR REPLACE INTO lineage_state VALUES (?,?)", (lineage_id, pid)
        )
    new_pos = pos + len(lines)
    conn.execute(
        "INSERT OR REPLACE INTO meta VALUES ('manifest_pos', ?)", (str(new_pos),)
    )
    conn.execute(
        "INSERT OR REPLACE INTO meta VALUES ('manifest_byte_offset', ?)",
        (str(new_byte_offset),),
    )
    conn.execute(
        "INSERT INTO ingest_log VALUES (?,?,?,?,?,?)",
        (time.time(), new_pos, stats.segments, stats.records, stats.quarantined, PARSER_VERSION),
    )
    derive._derive_nudges(conn)
    derive._derive_judgments(conn)
    derive._derive_commits(conn)
    derive._derive_otel(conn)
    official_cost.ingest(conn)
    conn.execute(
        "INSERT OR REPLACE INTO meta VALUES ('redaction_version', ?)",
        (str(REDACTION_VERSION),),
    )
    conn.commit()
    if own:
        conn.close()
    return stats


def _archive_spool() -> None:
    """Batch complete hook files into one immutable segment, archive first."""
    config.ensure_dirs()
    spool = config.hooks_spool_dir()
    if not spool.exists():
        return
    files = sorted(spool.glob("*.ndjson"))
    if not files:
        return
    readable = []
    chunks = []
    for path in files:
        try:
            chunks.append(path.read_bytes())
            readable.append(path)
        except OSError:
            continue
    if not chunks:
        return
    raw = b"".join(chunk if chunk.endswith(b"\n") else chunk + b"\n" for chunk in chunks)
    name = f"batch-{time.time_ns()}-{os.getpid()}.ndjson"
    try:
        with open(config.manifest_path(), "a") as manifest:
            os.chmod(config.manifest_path(), config.FILE_MODE)
            archiver.archive_bytes(f"__hooks__/{name}", raw, "hooks", manifest, 1)
            manifest.flush()
            os.fsync(manifest.fileno())
        for path in readable:
            path.unlink(missing_ok=True)
    except OSError:
        return


def _ingest_hooks(conn, entry, stats) -> None:
    seg = config.segments_dir() / entry["seg"]
    try:
        raw = archiver._decompress(seg.read_bytes(), entry.get("codec", "zstd"))
    except Exception as exc:
        conn.execute("INSERT INTO quarantine VALUES (?,?,?,?)", (time.time(), entry["path"], repr(exc)[:200], ""))
        stats.quarantined += 1
        return
    for line in raw.splitlines():
        if not line.strip():
            continue
        stats.records += 1
        try:
            rec = json.loads(line)
            payload = rec.get("payload") or {}
            # Accept legacy envelope keys so archived hook data remains replayable.
            kind = rec.get("metsuke_event") if "metsuke_event" in rec else rec.get("ccw_event")
            ts_value = rec.get("metsuke_ts") if "metsuke_ts" in rec else rec.get("ccw_ts")
            if not isinstance(payload, dict) or not kind or ts_value is None:
                raise ValueError("invalid hook envelope")
            ts = float(ts_value)
            clean, _ = redact(line.decode("utf-8", "replace"))
            conn.execute(
                "INSERT OR IGNORE INTO hook_event VALUES (?,?,?,?,?)",
                (ts, kind, payload.get("session_id"), payload.get("prompt_id"), clean),
            )
        except Exception as exc:
            conn.execute(
                "INSERT INTO quarantine VALUES (?,?,?,?)",
                (time.time(), entry["path"], repr(exc)[:200], _quarantine_text(line)),
            )
            stats.quarantined += 1


def _otel_value(value: dict):
    if not isinstance(value, dict):
        return None
    for key in ("stringValue", "intValue", "doubleValue", "boolValue"):
        if key in value:
            return value[key]
    return None


def _otel_attributes(record: dict) -> dict:
    result = {}
    for item in record.get("attributes") or []:
        if isinstance(item, dict) and item.get("key"):
            result[item["key"]] = _otel_value(item.get("value"))
    return result


def _otel_resource_attributes(resource: dict) -> dict:
    value = resource.get("resource") if isinstance(resource, dict) else None
    return _otel_attributes(value) if isinstance(value, dict) else {}


def _int_value(value) -> int | None:
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _float_value(value) -> float | None:
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _ingest_otel(conn, entry, stats) -> None:
    seg = config.segments_dir() / entry["seg"]
    try:
        raw = archiver._decompress(seg.read_bytes(), entry.get("codec", "zstd"))
    except Exception as exc:
        conn.execute(
            "INSERT INTO quarantine VALUES (?,?,?,?)",
            (time.time(), entry["path"], repr(exc)[:200], ""),
        )
        stats.quarantined += 1
        return
    for line in raw.splitlines():
        if not line.strip():
            continue
        try:
            envelope = json.loads(line)
            records = [
                (record, _otel_resource_attributes(resource))
                for resource in envelope["resourceLogs"]
                for scope in resource["scopeLogs"]
                for record in scope["logRecords"]
            ]
            if not isinstance(records, list):
                raise ValueError("OTLP logRecords must be a list")
        except (AttributeError, KeyError, TypeError, ValueError) as exc:
            conn.execute(
                "INSERT INTO quarantine VALUES (?,?,?,?)",
                (
                    time.time(), entry["path"], repr(exc)[:200],
                    _quarantine_text(line),
                ),
            )
            stats.quarantined += 1
            continue
        for record, resource_attrs in records:
            stats.records += 1
            try:
                attrs = resource_attrs | _otel_attributes(record)
                kind = attrs.get("event.name")
                if kind not in {
                    "api_request",
                    "api_error",
                    "tool_decision",
                    "permission_mode_changed",
                }:
                    continue
                request_id = attrs.get("request_id")
                session_id = attrs.get("session.id") or attrs.get("session_id")
                sequence = attrs.get("event.sequence")
                if sequence is None:
                    sequence = attrs.get("event_sequence")
                if kind == "tool_decision":
                    dedup = attrs.get("tool_use_id")
                    if not dedup:
                        raise ValueError("OTel tool_decision missing tool_use_id")
                elif kind == "permission_mode_changed":
                    # This event's wire shape has not yet been observed locally.
                    # Incomplete records are ignored instead of quarantined.
                    if not session_id or sequence is None:
                        continue
                    dedup = f"{session_id}:{sequence}:{kind}"
                elif request_id is None and (not session_id or sequence is None):
                    raise ValueError("OTel event missing request_id or session/sequence identity")
                else:
                    dedup = request_id or f"{session_id}:{sequence}:{kind}"
                ts = int(record["timeUnixNano"]) / 1e9
                safe_attrs = {
                    key: value for key, value in attrs.items()
                    if key in _OTEL_SAFE_ATTRIBUTES and value is not None
                }
                raw_record = json.dumps(
                    {"timeUnixNano": record["timeUnixNano"], "attributes": safe_attrs},
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
                conn.execute(
                    """INSERT OR IGNORE INTO otel_event
                       (ts,kind,session_id,request_id,prompt_id,model,effort,query_source,speed,
                        input_tok,output_tok,cache_read_tok,cache_creation_tok,cost_usd_sdk,
                        duration_ms,error,status_code,dedup_key,raw_json)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        ts, kind, session_id, request_id,
                        attrs.get("prompt.id") or attrs.get("prompt_id"),
                        attrs.get("model"), attrs.get("effort"), attrs.get("query_source"),
                        attrs.get("speed"), _int_value(attrs.get("input_tokens")),
                        _int_value(attrs.get("output_tokens")),
                        _int_value(attrs.get("cache_read_tokens")),
                        _int_value(attrs.get("cache_creation_tokens")),
                        _float_value(attrs.get("cost_usd")),
                        _float_value(attrs.get("duration_ms")), attrs.get("error"),
                        str(attrs["status_code"]) if attrs.get("status_code") is not None else None,
                        str(dedup), raw_record,
                    ),
                )
            except (AttributeError, KeyError, TypeError, ValueError) as exc:
                conn.execute(
                    "INSERT INTO quarantine VALUES (?,?,?,?)",
                    (
                        time.time(), entry["path"], repr(exc)[:200],
                        _quarantine_text(json.dumps(record)),
                    ),
                )
                stats.quarantined += 1


def _ingest_meta_json(conn, entry, stats) -> None:
    seg = config.segments_dir() / entry["seg"]
    try:
        meta = json.loads(archiver._decompress(seg.read_bytes(), entry.get("codec", "zstd")))
    except Exception as e:
        conn.execute(
            "INSERT INTO quarantine VALUES (?,?,?,?)",
            (time.time(), entry["path"], repr(e)[:200], ""),
        )
        stats.quarantined += 1
        return
    ctx = _path_context(entry["path"])
    m = re.match(r"agent-([0-9a-f]+)", Path(entry["path"]).name)
    agent_id = m.group(1) if m else None
    workflow = re.search(r"(?:^|/)subagents/workflows/(wf_[^/]+)/", entry["path"])
    workflow_run_id = workflow.group(1) if workflow else None
    if agent_id:
        conn.execute(
            """INSERT INTO agent
               (agent_id, session_id, agent_type, parent_tool_use_id, spawn_depth, workflow_run_id)
               VALUES (?,?,?,?,?,?)
               ON CONFLICT(agent_id) DO UPDATE SET
                 agent_type=COALESCE(excluded.agent_type, agent.agent_type),
                 parent_tool_use_id=COALESCE(excluded.parent_tool_use_id, agent.parent_tool_use_id),
                 spawn_depth=COALESCE(excluded.spawn_depth, agent.spawn_depth),
                 workflow_run_id=COALESCE(excluded.workflow_run_id, agent.workflow_run_id)""",
            (
                agent_id,
                ctx["session_id"],
                meta.get("agentType"),
                meta.get("toolUseId"),
                meta.get("spawnDepth"),
                workflow_run_id,
            ),
        )


def _ingest_record(
    conn,
    rec: dict,
    ctx: dict,
    rel: str,
    known: set,
    stats: IngestStats,
    state: dict,
    *,
    inferred_ts: float | None = None,
) -> None:
    rtype = rec.get("type")
    session_id = rec.get("sessionId") or ctx["session_id"]
    agent_id = rec.get("agentId") or ctx["agent_id"]
    lineage = f"{session_id}/{agent_id}" if agent_id else session_id
    observed_ts = _ts(rec)
    ts = observed_ts if observed_ts is not None else inferred_ts

    if session_id:
        conn.execute(
            """INSERT INTO session (session_id, project, slug, git_branch, cc_version, first_ts, last_ts)
               VALUES (?,?,?,?,?,?,?)
               ON CONFLICT(session_id) DO UPDATE SET
                 slug=COALESCE(excluded.slug, session.slug),
                 git_branch=COALESCE(excluded.git_branch, session.git_branch),
                 cc_version=COALESCE(excluded.cc_version, session.cc_version),
                 first_ts=MIN(COALESCE(session.first_ts, excluded.first_ts), COALESCE(excluded.first_ts, session.first_ts)),
                 last_ts=MAX(COALESCE(session.last_ts, excluded.last_ts), COALESCE(excluded.last_ts, session.last_ts))""",
            (session_id, ctx["project"], rec.get("slug"), rec.get("gitBranch"), rec.get("version"), ts, ts),
        )
    if rec.get("version"):
        conn.execute(
            "INSERT OR IGNORE INTO regime_event VALUES (?,?,?)",
            (ts or time.time(), "cc_version", rec["version"]),
        )

    if rtype == "assistant":
        _ingest_assistant(conn, rec, session_id, agent_id, lineage, ts, rel, known, stats, state)
    elif rtype == "user":
        if rec.get("promptId"):
            state[lineage] = rec["promptId"]
        _ingest_user(conn, rec, session_id, agent_id, ts)
    elif rtype == "permission-mode":
        mode = rec.get("mode") or rec.get("permissionMode")
        if not session_id or ts is None or not isinstance(mode, str) or not mode.strip():
            raise ValueError("permission-mode record missing session, timestamp, or mode")
        conn.execute(
            """INSERT OR IGNORE INTO permission_mode_event
               (session_id,ts,mode,raw_path,ts_source)
               VALUES (?,?,?,?,?)""",
            (
                session_id,
                ts,
                mode.strip(),
                rel,
                "observed" if observed_ts is not None else "adjacent",
            ),
        )
    elif rtype not in _IGNORED_TRANSCRIPT_TYPES:
        raise ValueError(f"unknown transcript record type: {rtype!r}")


def _ingest_assistant(
    conn, rec, session_id, agent_id, lineage, ts, rel, known, stats, state
) -> None:
    msg = rec.get("message") or {}
    usage = msg.get("usage")
    request_id = rec.get("requestId") or msg.get("id")
    if not request_id or usage is None:
        raise ValueError("assistant record missing request id or usage")
    existing_request = conn.execute(
        "SELECT source,stop_reason FROM request WHERE request_id=?", (request_id,)
    ).fetchone()
    prompt_id = rec.get("promptId") or state.get(lineage)
    model = _norm_model(msg.get("model"))
    synthetic = 1 if (msg.get("model") == "<synthetic>" or rec.get("isApiErrorMessage")) else 0
    if model and not synthetic and model not in known:
        conn.execute(
            "INSERT OR IGNORE INTO regime_event VALUES (?,?,?)",
            (ts or time.time(), "model_new", model),
        )
        known.add(model)
        stats.new_models.append(model)

    cc_detail = usage.get("cache_creation") or {}
    w5m = cc_detail.get("ephemeral_5m_input_tokens")
    w1h = cc_detail.get("ephemeral_1h_input_tokens")
    if w5m is None and w1h is None:
        # no TTL breakdown observed: fall back to the calibrated 1h (2.0x) assumption
        w5m, w1h = 0, usage.get("cache_creation_input_tokens", 0)

    conn.execute(
        """INSERT INTO request
           (request_id, message_id, session_id, agent_id, lineage_id, prompt_id, ts, model,
            input_tok, output_tok, cache_read_tok, cache_w5m_tok, cache_w1h_tok,
            server_tool_use, service_tier, speed, geo, stop_reason,
            is_synthetic, is_interrupted, on_main_path, source, parser_version, raw_path,
            end_ts)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0,1,'transcript',?,?,?)
           ON CONFLICT(request_id) DO UPDATE SET
             message_id=CASE WHEN request.source='otel' THEN excluded.message_id ELSE request.message_id END,
             session_id=CASE WHEN request.source='otel' THEN excluded.session_id ELSE request.session_id END,
             agent_id=CASE WHEN request.source='otel' THEN excluded.agent_id ELSE request.agent_id END,
             lineage_id=CASE WHEN request.source='otel' THEN excluded.lineage_id ELSE request.lineage_id END,
             prompt_id=CASE WHEN request.source='otel' THEN excluded.prompt_id ELSE request.prompt_id END,
             ts=CASE WHEN request.source='otel' THEN excluded.ts ELSE request.ts END,
             model=CASE WHEN request.source='otel' THEN excluded.model
                        WHEN excluded.stop_reason IS NOT NULL
                             AND request.stop_reason IS NULL THEN excluded.model
                        ELSE request.model END,
             input_tok=CASE WHEN request.source='otel' THEN excluded.input_tok
                            WHEN excluded.stop_reason IS NOT NULL
                                 AND request.stop_reason IS NULL THEN excluded.input_tok
                            ELSE request.input_tok END,
             output_tok=CASE WHEN request.source='otel' THEN excluded.output_tok
                             WHEN excluded.stop_reason IS NOT NULL
                                  AND request.stop_reason IS NULL THEN excluded.output_tok
                             WHEN request.is_interrupted=1
                                  AND COALESCE(excluded.stop_reason,
                                               request.stop_reason) IS NULL THEN NULL
                             ELSE MAX(COALESCE(request.output_tok,0),
                                      COALESCE(excluded.output_tok,0)) END,
             cache_read_tok=CASE WHEN request.source='otel' THEN excluded.cache_read_tok
                                 WHEN excluded.stop_reason IS NOT NULL
                                      AND request.stop_reason IS NULL THEN excluded.cache_read_tok
                                 ELSE request.cache_read_tok END,
             cache_w5m_tok=CASE WHEN request.source='otel' THEN excluded.cache_w5m_tok
                                WHEN excluded.stop_reason IS NOT NULL
                                     AND request.stop_reason IS NULL THEN excluded.cache_w5m_tok
                                ELSE request.cache_w5m_tok END,
             cache_w1h_tok=CASE WHEN request.source='otel' THEN excluded.cache_w1h_tok
                                WHEN excluded.stop_reason IS NOT NULL
                                     AND request.stop_reason IS NULL THEN excluded.cache_w1h_tok
                                ELSE request.cache_w1h_tok END,
             cache_wunknown_tok=CASE WHEN request.source='otel'
                                     THEN excluded.cache_wunknown_tok
                                     ELSE request.cache_wunknown_tok END,
             server_tool_use=CASE WHEN request.source='otel' THEN excluded.server_tool_use
                                  WHEN excluded.stop_reason IS NOT NULL
                                       AND request.stop_reason IS NULL THEN excluded.server_tool_use
                                  ELSE request.server_tool_use END,
             service_tier=CASE WHEN request.source='otel' THEN excluded.service_tier
                               WHEN excluded.stop_reason IS NOT NULL
                                    AND request.stop_reason IS NULL THEN excluded.service_tier
                               ELSE request.service_tier END,
             speed=CASE WHEN request.source='otel' THEN excluded.speed
                        WHEN excluded.stop_reason IS NOT NULL
                             AND request.stop_reason IS NULL THEN excluded.speed
                        ELSE request.speed END,
             geo=CASE WHEN request.source='otel' THEN excluded.geo
                      WHEN excluded.stop_reason IS NOT NULL
                           AND request.stop_reason IS NULL THEN excluded.geo
                      ELSE request.geo END,
             stop_reason=CASE WHEN request.source='otel' THEN excluded.stop_reason
                              ELSE COALESCE(excluded.stop_reason,request.stop_reason) END,
             is_synthetic=CASE WHEN request.source='otel' THEN excluded.is_synthetic ELSE request.is_synthetic END,
             on_main_path=CASE WHEN request.source='otel' THEN excluded.on_main_path ELSE request.on_main_path END,
             source=CASE WHEN request.source='otel' THEN excluded.source ELSE request.source END,
             parser_version=CASE WHEN request.source='otel' THEN excluded.parser_version ELSE request.parser_version END,
             raw_path=CASE WHEN request.source='otel' THEN excluded.raw_path ELSE request.raw_path END,
             end_ts=CASE
               WHEN request.source='otel' THEN excluded.end_ts
               WHEN excluded.raw_path != request.raw_path THEN request.end_ts
               WHEN request.end_ts IS NULL THEN excluded.end_ts
               WHEN excluded.end_ts IS NULL THEN request.end_ts
               ELSE MAX(request.end_ts, excluded.end_ts) END,
             api_duration_ms=COALESCE(request.api_duration_ms, excluded.api_duration_ms)""",
        (
            request_id,
            msg.get("id"),
            session_id,
            agent_id,
            lineage,
            prompt_id,
            ts,
            model,
            usage.get("input_tokens", 0),
            usage.get("output_tokens", 0),
            usage.get("cache_read_input_tokens", 0),
            w5m or 0,
            w1h or 0,
            json.dumps(usage.get("server_tool_use")) if usage.get("server_tool_use") else None,
            usage.get("service_tier"),
            usage.get("speed"),
            usage.get("inference_geo"),
            msg.get("stop_reason"),
            synthetic,
            PARSER_VERSION,
            rel,
            ts,
        ),
    )
    accepts_final_usage = (
        msg.get("stop_reason") is not None
        and (
            existing_request is None
            or existing_request["source"] == "otel"
            or existing_request["stop_reason"] is None
        )
    )
    if accepts_final_usage:
        _ingest_iterations(
            conn, request_id, usage, model, ts, rel, known, stats
        )
    # tool_use blocks: register calls (name lives here, results arrive in user records)
    content = msg.get("content")
    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and block.get("type") == "tool_use" and block.get("id"):
                file_path, lines_changed = _tool_change(block.get("name"), block.get("input"))
                conn.execute(
                    """INSERT INTO tool_call
                       (tool_use_id,request_id,session_id,agent_id,prompt_id,name,ts,
                        file_path,lines_changed)
                       VALUES (?,?,?,?,?,?,?,?,?)
                       ON CONFLICT(tool_use_id) DO UPDATE SET
                         request_id=COALESCE(tool_call.request_id, excluded.request_id),
                         session_id=COALESCE(tool_call.session_id, excluded.session_id),
                         agent_id=COALESCE(tool_call.agent_id, excluded.agent_id),
                         prompt_id=COALESCE(tool_call.prompt_id, excluded.prompt_id),
                         name=COALESCE(tool_call.name, excluded.name),
                         ts=COALESCE(tool_call.ts, excluded.ts),
                         file_path=COALESCE(tool_call.file_path, excluded.file_path),
                         lines_changed=COALESCE(tool_call.lines_changed, excluded.lines_changed)""",
                    (
                        block["id"], request_id, session_id, agent_id, prompt_id,
                        block.get("name"), ts, file_path, lines_changed,
                    ),
                )


def _quarantine_iteration_issue(
    conn, stats: IngestStats, rel: str, reason: str, detail: dict
) -> None:
    raw = json.dumps(detail, sort_keys=True, separators=(",", ":"))
    conn.execute(
        """INSERT INTO quarantine(ts,src,reason,raw)
           SELECT ?,?,?,?
           WHERE NOT EXISTS (
             SELECT 1 FROM quarantine WHERE reason=? AND raw=?
           )""",
        (time.time(), rel, reason, raw, reason, raw),
    )
    stats.quarantined += conn.execute("SELECT changes()").fetchone()[0]


def _ingest_iterations(
    conn,
    request_id: str,
    usage: dict,
    request_model: str | None,
    ts: float | None,
    rel: str,
    known: set,
    stats: IngestStats,
) -> None:
    iterations = usage.get("iterations")
    if iterations is not None and not isinstance(iterations, list):
        raise ValueError("assistant usage iterations is not a list")
    if not iterations:
        # An empty list means no iteration records were captured, like a missing key.
        conn.execute("DELETE FROM request_iteration WHERE request_id=?", (request_id,))
        return

    baseline_kind = (
        "fallback_message"
        if any(
            isinstance(iteration, dict) and iteration.get("type") == "fallback_message"
            for iteration in iterations
        )
        else "message"
    )
    rows = []
    baseline_totals = {
        "input_tokens": 0,
        "output_tokens": 0,
        "cache_read_input_tokens": 0,
        "cache_creation_input_tokens": 0,
    }
    for seq, iteration in enumerate(iterations):
        if not isinstance(iteration, dict):
            raise ValueError(f"assistant usage iteration {seq} is not an object")
        kind = iteration.get("type")
        if kind not in _ITERATION_KINDS:
            _quarantine_iteration_issue(
                conn,
                stats,
                rel,
                "unknown iteration type",
                {"request_id": request_id, "seq": seq, "type": kind},
            )
            continue
        iteration_model = _norm_model(iteration.get("model"))
        effective_model = iteration_model or request_model
        if effective_model and effective_model not in known:
            conn.execute(
                "INSERT OR IGNORE INTO regime_event VALUES (?,?,?)",
                (ts or time.time(), "model_new", effective_model),
            )
            known.add(effective_model)
            stats.new_models.append(effective_model)
        detail = iteration.get("cache_creation") or {}
        w5m = detail.get("ephemeral_5m_input_tokens")
        w1h = detail.get("ephemeral_1h_input_tokens")
        if w5m is None and w1h is None:
            w5m, w1h = 0, iteration.get("cache_creation_input_tokens", 0)
        rows.append(
            (
                request_id,
                seq,
                kind,
                iteration_model,
                iteration.get("input_tokens", 0),
                iteration.get("output_tokens", 0),
                iteration.get("cache_read_input_tokens", 0),
                w5m or 0,
                w1h or 0,
            )
        )
        if kind == baseline_kind:
            for field in baseline_totals:
                baseline_totals[field] += iteration.get(field, 0) or 0

    conn.execute("DELETE FROM request_iteration WHERE request_id=?", (request_id,))
    conn.executemany(
        """INSERT INTO request_iteration
           (request_id,seq,kind,model,input_tok,output_tok,cache_read_tok,
            cache_w5m_tok,cache_w1h_tok)
           VALUES (?,?,?,?,?,?,?,?,?)""",
        rows,
    )
    top_level = {
        field: usage.get(field, 0) or 0
        for field in baseline_totals
    }
    if baseline_totals != top_level:
        _quarantine_iteration_issue(
            conn,
            stats,
            rel,
            "iteration usage mismatch",
            {
                "request_id": request_id,
                "baseline_totals": baseline_totals,
                "top_level": top_level,
            },
        )


def _line_count(value) -> int:
    return str(value or "").count("\n") + 1


def _tool_change(name, tool_input) -> tuple[str | None, int | None]:
    if name not in {"Edit", "Write", "MultiEdit", "NotebookEdit"} or not isinstance(tool_input, dict):
        return None, None
    path = tool_input.get("file_path") or tool_input.get("notebook_path")
    if name == "Write":
        return path, _line_count(tool_input.get("content"))
    if name in {"Edit", "NotebookEdit"}:
        old = tool_input.get("old_string") or tool_input.get("old_source")
        new = tool_input.get("new_string") or tool_input.get("new_source")
        return path, max(_line_count(old), _line_count(new))
    changed = 0
    for edit in tool_input.get("edits") or []:
        if isinstance(edit, dict):
            changed += max(_line_count(edit.get("old_string")), _line_count(edit.get("new_string")))
    return path, changed


def _ingest_user(conn, rec, session_id, agent_id, ts) -> None:
    # interruption marker: only a genuine mid-stream cut has placeholder output (rule 6)
    imid = rec.get("interruptedMessageId")
    if imid:
        conn.execute(
            "UPDATE request SET is_interrupted=1, "
            "output_tok=CASE WHEN stop_reason IS NULL THEN NULL ELSE output_tok END "
            "WHERE message_id=?",
            (imid,),
        )
        if rec.get("promptId"):
            conn.execute(
                "UPDATE prompt SET interrupted_message_id=? WHERE prompt_id=?",
                (imid, rec["promptId"]),
            )

    msg = rec.get("message") or {}
    content = msg.get("content")

    # tool results → enrich tool_call
    if isinstance(content, list):
        result_blocks = [
            block for block in content
            if isinstance(block, dict)
            and block.get("type") == "tool_result"
            and block.get("tool_use_id")
        ]
        for block in result_blocks:
            if ts is not None:
                body = block.get("content")
                size = len(json.dumps(body)) if body is not None else 0
                workflow_run_id = None
                tur = rec.get("toolUseResult")
                if len(result_blocks) == 1 and isinstance(tur, dict) and tur.get("runId"):
                    workflow_run_id = tur["runId"]
                conn.execute(
                    """INSERT INTO tool_call
                       (tool_use_id,session_id,agent_id,is_error,result_bytes,result_ts,
                        workflow_run_id)
                       VALUES (?,?,?,?,?,?,?)
                       ON CONFLICT(tool_use_id) DO UPDATE SET
                         is_error=CASE WHEN tool_call.result_ts IS NULL
                                       THEN excluded.is_error ELSE tool_call.is_error END,
                         result_bytes=CASE WHEN tool_call.result_ts IS NULL
                                           THEN excluded.result_bytes ELSE tool_call.result_bytes END,
                         result_ts=COALESCE(tool_call.result_ts, excluded.result_ts),
                         workflow_run_id=COALESCE(tool_call.workflow_run_id,
                                                  excluded.workflow_run_id)""",
                    (
                        block["tool_use_id"], session_id, agent_id,
                        1 if block.get("is_error") else 0, size, ts, workflow_run_id,
                    ),
                )

    # agent spawn results (parent side): resolved model etc.
    tur = rec.get("toolUseResult")
    if isinstance(tur, dict) and tur.get("agentId"):
        conn.execute(
            """INSERT INTO agent (agent_id, session_id, agent_type, resolved_model)
               VALUES (?,?,?,?)
               ON CONFLICT(agent_id) DO UPDATE SET
                 resolved_model=COALESCE(excluded.resolved_model, agent.resolved_model),
                 agent_type=COALESCE(excluded.agent_type, agent.agent_type)""",
            (tur["agentId"], session_id, tur.get("agentType"), tur.get("resolvedModel")),
        )

    # the human prompt itself (first textual user record per promptId, main thread only)
    pid = rec.get("promptId")
    if pid and agent_id is None and not rec.get("isSidechain"):
        text = None
        if isinstance(content, str):
            text = content
        elif isinstance(content, list):
            texts = [b.get("text") for b in content
                     if isinstance(b, dict) and b.get("type") == "text" and b.get("text")]
            text = "\n".join(texts) if texts else None
        if text and not text.startswith("[Request interrupted"):
            from .redaction import redact

            clean, _ = redact(text)
            clean = clean[:20000]
            conn.execute(
                """INSERT INTO prompt (prompt_id, session_id, ts, text)
                   VALUES (?,?,?,?)
                   ON CONFLICT(prompt_id) DO NOTHING""",
                (pid, session_id, ts, clean),
            )




def rebuild() -> IngestStats:
    """Drop ledger, replay entire manifest. Judgment tables survive via spool replay
    (none exist yet in Stage 1)."""
    p = ledger.db_path()
    for suffix in ("", "-wal", "-shm"):
        Path(str(p) + suffix).unlink(missing_ok=True)
    conn = ledger.connect()
    stats = run(conn, from_start=True)
    conn.close()
    return stats
