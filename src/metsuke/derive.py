"""取込済みファクトから導出テーブルと帰属を更新する段。

`ingest.run` の後段から呼ばれる。
"""

from __future__ import annotations

import json
import re
import time

from .config import PARSER_VERSION, normalize_model as _norm_model

_TASK_NOTIFICATION_HEAD = re.compile(
    r"\A\s*(?:\[SYSTEM NOTIFICATION[^\]]*\]\s*)?<task-notification>"
)
_TOOL_USE_ID = re.compile(r"<tool-use-id>([^<]+)</tool-use-id>")
_TASK_ID = re.compile(r"<task-id>([0-9a-f]+)</task-id>")
TASK_LABELS = {"feature", "incident", "design", "refactor", "chore"}
TASK_OUTCOMES = {"completed", "partial", "abandoned"}


def _hook_prompt(payload_json: str) -> str:
    try:
        payload = json.loads(payload_json).get("payload") or {}
        return str(payload.get("prompt") or "")
    except (TypeError, ValueError):
        return ""


def _derive_nudges(conn) -> None:
    """Materialize nudges and classify only behavior that is actually observed."""
    for row in conn.execute("SELECT ts,payload_json FROM hook_event WHERE kind='nudge_fired'"):
        try:
            payload = json.loads(row["payload_json"])["payload"]
            conn.execute(
                """INSERT OR IGNORE INTO nudge
                   (rule,fired_ts,session_id,detail_json,experiment_group)
                   VALUES (?,?,?,?,?)""",
                (
                    payload["rule"],
                    row["ts"],
                    payload.get("session_id") or "",
                    json.dumps(payload.get("detail") or {}, separators=(",", ":")),
                    payload.get("experiment_group") or "treatment",
                ),
            )
        except (KeyError, TypeError, ValueError):
            continue

    cutoff = time.time() - 600
    rows = conn.execute(
        "SELECT * FROM nudge WHERE outcome IS NULL AND fired_ts<=?",
        (cutoff,),
    ).fetchall()
    measured = {
        "coldcache_warn",
        "ctx_warn",
        "budget_warn_50",
        "budget_warn_80",
        "budget_warn_100",
        "runaway_guard",
    }
    for nudge in rows:
        rule, fired, sid = nudge["rule"], nudge["fired_ts"], nudge["session_id"]
        decided = fired + 600
        outcome = "unknown"
        reason = "no_observable_action"
        observed = {}
        if rule not in measured:
            conn.execute(
                """UPDATE nudge SET followed=NULL,decided_ts=?,outcome='unknown',
                     outcome_reason='rule_not_measured',observed_json='{}'
                   WHERE rule=? AND fired_ts=? AND session_id=?""",
                (decided, rule, fired, sid),
            )
            continue
        prompts = conn.execute(
            """SELECT payload_json FROM hook_event
               WHERE kind='UserPromptSubmit' AND session_id=? AND ts>? AND ts<=? ORDER BY ts""",
            (sid, fired, decided),
        ).fetchall()
        handed_off = any(_hook_prompt(row[0]).lstrip().startswith("/handoff") for row in prompts)
        observed["next_prompt_count"] = len(prompts)
        observed["handoff"] = handed_off
        if handed_off:
            outcome, reason = "followed", "explicit_handoff"
        elif rule in {"budget_warn_50", "budget_warn_80", "budget_warn_100"}:
            before = conn.execute(
                """SELECT in_usd,effort FROM v_request_cost
                   WHERE session_id=? AND ts<=? ORDER BY ts DESC LIMIT 1""",
                (sid, fired),
            ).fetchone()
            if before:
                cheaper = conn.execute(
                    """SELECT 1 FROM v_request_cost
                       WHERE session_id=? AND ts>? AND ts<=? AND in_usd<? LIMIT 1""",
                    (sid, fired, decided, before[0]),
                ).fetchone()
                effort_rank = {"low": 0, "medium": 1, "high": 2, "xhigh": 3, "max": 4}
                lower_effort = False
                if before["effort"] in effort_rank:
                    later = conn.execute(
                        """SELECT effort FROM request
                           WHERE session_id=? AND ts>? AND ts<=? AND effort IS NOT NULL""",
                        (sid, fired, decided),
                    ).fetchall()
                    lower_effort = any(
                        row["effort"] in effort_rank
                        and effort_rank[row["effort"]] < effort_rank[before["effort"]]
                        for row in later
                    )
                observed["cheaper_model"] = bool(cheaper)
                observed["lower_effort"] = lower_effort
                if cheaper or lower_effort:
                    outcome, reason = "followed", (
                        "cheaper_model" if cheaper else "lower_effort"
                    )
            if outcome == "unknown" and prompts:
                outcome, reason = "not_followed", "continued_without_observed_reduction"
        elif rule == "runaway_guard":
            interrupted = conn.execute(
                """SELECT 1 FROM request WHERE session_id=?
                   AND COALESCE(end_ts,ts)>? AND COALESCE(end_ts,ts)<=?
                   AND is_interrupted=1 LIMIT 1""",
                (sid, fired, decided),
            ).fetchone()
            fanout = conn.execute(
                """SELECT 1 FROM request r WHERE r.session_id=? AND r.agent_id IS NOT NULL
                   AND r.ts>? AND r.ts<=? AND NOT EXISTS (
                     SELECT 1 FROM request old WHERE old.agent_id=r.agent_id AND old.ts<=?) LIMIT 1""",
                (sid, fired, decided, fired),
            ).fetchone()
            samples = conn.execute(
                """SELECT json_extract(payload_json,'$.payload.cost.total_cost_usd') cost
                   FROM hook_event WHERE session_id=? AND kind='statusline_sample'
                     AND ts>? AND ts<=? ORDER BY ts""",
                (sid, fired, decided),
            ).fetchall()
            costs = [float(row["cost"]) for row in samples if row["cost"] is not None]
            continued_cost = len(costs) >= 2 and costs[-1] - costs[0] >= 0.25
            observed.update(
                interrupted=bool(interrupted),
                new_fanout=bool(fanout),
                continued_cost=continued_cost,
            )
            if interrupted:
                outcome, reason = "followed", "request_interrupted"
            elif fanout:
                outcome, reason = "not_followed", "new_agent_fanout"
            elif continued_cost:
                outcome, reason = "not_followed", "cost_continued"
        elif prompts:
            outcome, reason = "not_followed", "continued_without_handoff"
        followed = 1 if outcome == "followed" else (0 if outcome == "not_followed" else None)
        conn.execute(
            """UPDATE nudge SET followed=?,decided_ts=?,outcome=?,outcome_reason=?,observed_json=?
               WHERE rule=? AND fired_ts=? AND session_id=?""",
            (
                followed, decided, outcome, reason,
                json.dumps(observed, separators=(",", ":")), rule, fired, sid,
            ),
        )


def _quarantine_judgment(conn, row, reason: str) -> None:
    raw = row["payload_json"]
    exists = conn.execute(
        "SELECT 1 FROM quarantine WHERE src='judgment' AND reason=? AND raw=? LIMIT 1",
        (reason, raw),
    ).fetchone()
    if not exists:
        conn.execute(
            "INSERT INTO quarantine VALUES (?,?,?,?)",
            (row["ts"], "judgment", reason, raw),
        )


def _required(payload: dict, keys: tuple[str, ...]) -> None:
    missing = [key for key in keys if key not in payload or payload[key] is None]
    if missing:
        raise ValueError(f"missing keys: {','.join(missing)}")


def _derive_judgments(conn) -> None:
    """Replay judgment events in logical order into their fact tables."""
    rows = conn.execute(
        "SELECT ts,payload_json FROM hook_event WHERE kind='judgment' ORDER BY ts,payload_json"
    ).fetchall()
    verdicts = {"win", "loss", "inconclusive"}
    outcomes = {"completed", "reverted", "abandoned", "partial"}
    for row in rows:
        try:
            envelope = json.loads(row["payload_json"])
            payload = envelope.get("payload")
            if not isinstance(payload, dict):
                raise ValueError("payload must be an object")
            kind = payload.get("kind")
            if kind == "marker_start":
                _required(payload, ("marker_id", "ts_start", "category", "hypothesis"))
                conn.execute(
                    """INSERT OR IGNORE INTO marker
                       (marker_id,ts_start,category,hypothesis,expected_effect)
                       VALUES (?,?,?,?,?)""",
                    (
                        payload["marker_id"],
                        payload["ts_start"],
                        payload["category"],
                        payload["hypothesis"],
                        payload.get("expected_effect"),
                    ),
                )
            elif kind == "marker_end":
                _required(payload, ("marker_id", "ts_end"))
                conn.execute(
                    "UPDATE marker SET ts_end=? WHERE marker_id=?",
                    (payload["ts_end"], payload["marker_id"]),
                )
                if conn.execute("SELECT changes()").fetchone()[0] == 0:
                    raise ValueError("marker not found")
            elif kind == "marker_verdict":
                _required(payload, ("marker_id", "verdict", "decided_by", "verdict_ts"))
                if payload["verdict"] not in verdicts:
                    raise ValueError("invalid verdict")
                if payload["decided_by"] not in {"human", "ai+human"}:
                    raise ValueError("invalid decided_by")
                conn.execute(
                    """UPDATE marker SET verdict=?,decided_by=?,verdict_ts=?,saving_usd=?,
                         saving_low_usd=?,saving_high_usd=?,saving_basis=?,verdict_note=?
                       WHERE marker_id=?""",
                    (
                        payload["verdict"],
                        payload["decided_by"],
                        payload["verdict_ts"],
                        payload.get("saving_usd"),
                        payload.get("saving_low_usd"),
                        payload.get("saving_high_usd"),
                        payload.get("saving_basis"),
                        payload.get("note"),
                        payload["marker_id"],
                    ),
                )
                if conn.execute("SELECT changes()").fetchone()[0] == 0:
                    raise ValueError("marker not found")
            elif kind == "outcome":
                _required(payload, ("prompt_id", "ts", "label", "source"))
                if payload["label"] not in outcomes or payload["source"] not in {"auto", "manual"}:
                    raise ValueError("invalid outcome")
                conn.execute(
                    """INSERT OR IGNORE INTO outcome
                       (prompt_id,ts,label,lines_added,lines_removed,commits,source)
                       VALUES (?,?,?,?,?,?,?)""",
                    (
                        payload["prompt_id"],
                        payload["ts"],
                        payload["label"],
                        payload.get("lines_added"),
                        payload.get("lines_removed"),
                        payload.get("commits"),
                        payload["source"],
                    ),
                )
            elif kind == "task_label":
                _required(payload, ("prompt_id", "label"))
                if payload["label"] not in TASK_LABELS:
                    raise ValueError("invalid task label")
                conn.execute(
                    "UPDATE prompt SET task_label=? WHERE prompt_id=?",
                    (payload["label"], payload["prompt_id"]),
                )
                if conn.execute("SELECT changes()").fetchone()[0] == 0:
                    raise ValueError("prompt not found")
            elif kind == "task_start":
                _required(payload, ("task_id", "title", "category", "ts_start"))
                if payload["category"] not in TASK_LABELS:
                    raise ValueError("invalid task category")
                conn.execute(
                    """INSERT OR IGNORE INTO work_task
                       (task_id,title,goal,category,project,ts_start,created_by)
                       VALUES (?,?,?,?,?,?,?)""",
                    (
                        payload["task_id"], payload["title"], payload.get("goal"),
                        payload["category"], payload.get("project"), payload["ts_start"],
                        payload.get("created_by") or "human",
                    ),
                )
            elif kind == "task_attach":
                _required(payload, ("task_id", "prompt_id", "attached_ts"))
                if not conn.execute(
                    "SELECT 1 FROM work_task WHERE task_id=?", (payload["task_id"],)
                ).fetchone():
                    raise ValueError("task not found")
                if not conn.execute(
                    "SELECT 1 FROM prompt WHERE prompt_id=?", (payload["prompt_id"],)
                ).fetchone():
                    raise ValueError("prompt not found")
                conn.execute(
                    """INSERT INTO task_prompt
                       (task_id,prompt_id,attached_ts,source,confidence)
                       VALUES (?,?,?,?,?)
                       ON CONFLICT(prompt_id) DO UPDATE SET
                         task_id=excluded.task_id,attached_ts=excluded.attached_ts,
                         source=excluded.source,confidence=excluded.confidence""",
                    (
                        payload["task_id"], payload["prompt_id"], payload["attached_ts"],
                        payload.get("source") or "manual", payload.get("confidence", 1.0),
                    ),
                )
            elif kind == "task_finish":
                _required(payload, ("task_id", "ts_end", "outcome"))
                if payload["outcome"] not in TASK_OUTCOMES:
                    raise ValueError("invalid task outcome")
                quality = payload.get("quality_score")
                if quality is not None and (not isinstance(quality, int) or not 1 <= quality <= 5):
                    raise ValueError("quality_score must be 1..5")
                rework = payload.get("rework_minutes")
                if rework is not None and (
                    not isinstance(rework, (int, float)) or rework < 0
                ):
                    raise ValueError("rework_minutes must be non-negative")
                conn.execute(
                    """UPDATE work_task SET ts_end=?,status='finished',outcome=?,
                         quality_score=?,rework_minutes=?,note=? WHERE task_id=?""",
                    (
                        payload["ts_end"], payload["outcome"], quality,
                        rework, payload.get("note"),
                        payload["task_id"],
                    ),
                )
                if conn.execute("SELECT changes()").fetchone()[0] == 0:
                    raise ValueError("task not found")
            elif kind == "roi_cost":
                _required(payload, ("cost_id", "ts", "cost_kind"))
                if payload.get("minutes") is None and payload.get("usd") is None:
                    raise ValueError("roi cost requires minutes or usd")
                conn.execute(
                    """INSERT OR IGNORE INTO roi_cost
                       (cost_id,ts,kind,minutes,usd,note,source) VALUES (?,?,?,?,?,?,?)""",
                    (
                        payload["cost_id"], payload["ts"], payload["cost_kind"],
                        payload.get("minutes"), payload.get("usd"), payload.get("note"),
                        payload.get("source") or "human",
                    ),
                )
            elif kind == "regime":
                _required(payload, ("ts", "regime_kind", "detail"))
                conn.execute(
                    "INSERT OR IGNORE INTO regime_event VALUES (?,?,?)",
                    (payload["ts"], payload["regime_kind"], payload["detail"]),
                )
            elif kind == "invoice":
                _required(payload, ("month", "billed_usd", "ts"))
                conn.execute(
                    "INSERT OR REPLACE INTO invoice(month,billed_usd,note,ts) VALUES (?,?,?,?)",
                    (payload["month"], payload["billed_usd"], payload.get("note"), payload["ts"]),
                )
            else:
                raise ValueError(f"unknown judgment kind: {kind}")
        except (KeyError, TypeError, ValueError) as exc:
            _quarantine_judgment(conn, row, str(exc))
    _derive_task_links(conn)


def _derive_task_links(conn) -> None:
    """Attach prompts exposed while a task was active, with bounded time fallback."""
    rows = conn.execute(
        "SELECT ts,session_id,prompt_id,payload_json FROM hook_event "
        "WHERE kind='UserPromptSubmit' ORDER BY ts"
    ).fetchall()
    for row in rows:
        try:
            payload = json.loads(row["payload_json"]).get("payload") or {}
            task_id = payload.get("metsuke_task_id")
        except (TypeError, ValueError):
            continue
        if not task_id or not conn.execute(
            "SELECT 1 FROM work_task WHERE task_id=?", (task_id,)
        ).fetchone():
            continue
        prompt_id = payload.get("prompt_id") or row["prompt_id"]
        confidence = 1.0
        if not prompt_id:
            prompt = conn.execute(
                """SELECT prompt_id,ABS(ts-?) distance FROM prompt
                   WHERE session_id=? AND ABS(ts-?)<=120 ORDER BY distance LIMIT 1""",
                (row["ts"], row["session_id"], row["ts"]),
            ).fetchone()
            if prompt:
                prompt_id = prompt["prompt_id"]
                confidence = max(0.5, 1.0 - float(prompt["distance"]) / 240.0)
        if prompt_id and conn.execute(
            "SELECT 1 FROM prompt WHERE prompt_id=?", (prompt_id,)
        ).fetchone():
            conn.execute(
                """INSERT INTO task_prompt
                   (task_id,prompt_id,attached_ts,source,confidence) VALUES (?,?,?,?,?)
                   ON CONFLICT(prompt_id) DO NOTHING""",
                (task_id, prompt_id, row["ts"], "active_task_hook", confidence),
            )


def _commit_payload(payload_json: str) -> dict | None:
    try:
        payload = json.loads(payload_json).get("payload")
        return payload if isinstance(payload, dict) else None
    except (TypeError, ValueError):
        return None


def _derive_commits(conn) -> None:
    """Materialize git commits, attribute nearby prompts, and derive outcomes."""
    hooks = conn.execute(
        "SELECT ts,payload_json FROM hook_event WHERE kind='git_commit' ORDER BY ts,payload_json"
    ).fetchall()
    for row in hooks:
        payload = _commit_payload(row["payload_json"])
        if not payload or not payload.get("sha"):
            continue
        conn.execute(
            """INSERT OR IGNORE INTO commit_event
               (sha,ts,repo,repo_path,branch,subject,insertions,deletions,files_json)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (
                payload["sha"], row["ts"], payload.get("repo"), payload.get("repo_path"),
                payload.get("branch"), payload.get("subject"), payload.get("insertions"),
                payload.get("deletions"),
                json.dumps(payload.get("files") or [], ensure_ascii=False, separators=(",", ":")),
            ),
        )
    pending = conn.execute(
        "SELECT sha,ts,repo_path FROM commit_event WHERE prompt_id IS NULL"
    ).fetchall()
    for commit in pending:
        slug = (commit["repo_path"] or "").replace("/", "-")
        prompt = conn.execute(
            """SELECT p.prompt_id FROM prompt p JOIN session s ON s.session_id=p.session_id
               WHERE s.project=? AND p.ts<=? AND ?-p.ts<=21600
               ORDER BY p.ts DESC LIMIT 1""",
            (slug, commit["ts"], commit["ts"]),
        ).fetchone()
        if prompt:
            conn.execute(
                "UPDATE commit_event SET prompt_id=? WHERE sha=?",
                (prompt["prompt_id"], commit["sha"]),
            )
    conn.execute(
        """INSERT OR IGNORE INTO outcome
           (prompt_id,ts,label,lines_added,lines_removed,commits,source)
           SELECT prompt_id,ts,'completed',insertions,deletions,1,'auto'
           FROM commit_event WHERE prompt_id IS NOT NULL"""
    )
    revert_pattern = re.compile(r"This reverts commit ([0-9a-fA-F]+)")
    for row in hooks:
        payload = _commit_payload(row["payload_json"])
        if not payload:
            continue
        match = revert_pattern.search(str(payload.get("body") or ""))
        if not match:
            continue
        original = conn.execute(
            """SELECT prompt_id FROM commit_event
               WHERE sha LIKE ? AND prompt_id IS NOT NULL ORDER BY length(sha) LIMIT 1""",
            (match.group(1) + "%",),
        ).fetchone()
        if original:
            conn.execute(
                """INSERT INTO outcome
                   (prompt_id,ts,label,commits,source) VALUES (?,?,'reverted',1,'auto')
                   ON CONFLICT(prompt_id,ts,source) DO UPDATE SET
                     label='reverted',lines_added=NULL,lines_removed=NULL,commits=1""",
                (original["prompt_id"], row["ts"]),
            )


def _derive_otel(conn) -> None:
    """Derive OTel enrichment while preserving transcript billing truth (rule 7)."""
    decision_events = conn.execute(
        "SELECT * FROM otel_event WHERE kind='tool_decision' ORDER BY ts"
    ).fetchall()
    for event in decision_events:
        attrs = json.loads(event["raw_json"]).get("attributes") or {}
        tool_use_id = attrs.get("tool_use_id")
        if not tool_use_id:
            continue
        conn.execute(
            """INSERT OR IGNORE INTO tool_decision
               (tool_use_id,ts,session_id,prompt_id,tool_name,decision,source,tool_source)
               VALUES (?,?,?,?,?,?,?,?)""",
            (
                tool_use_id,
                event["ts"],
                event["session_id"],
                event["prompt_id"],
                attrs.get("tool_name"),
                attrs.get("decision"),
                attrs.get("source"),
                attrs.get("tool_source"),
            ),
        )

    mode_events = conn.execute(
        "SELECT * FROM otel_event WHERE kind='permission_mode_changed' ORDER BY ts"
    ).fetchall()
    for event in mode_events:
        attrs = json.loads(event["raw_json"]).get("attributes") or {}
        from_mode = attrs.get("from_mode")
        to_mode = attrs.get("to_mode")
        change_trigger = attrs.get("trigger")
        # The wire shape is not yet locally observed, so require only to_mode:
        # it is the load-bearing value stored as mode. Optional attributes are
        # retained when present and otherwise remain NULL.
        if (
            not event["session_id"]
            or not isinstance(to_mode, str)
            or not to_mode
        ):
            continue
        if not isinstance(from_mode, str) or not from_mode:
            from_mode = None
        if not isinstance(change_trigger, str) or not change_trigger:
            change_trigger = None
        # Transcript and OTel timestamps can differ slightly for the same mode
        # change. Both facts remain: the latest as-of match has the same mode.
        conn.execute(
            """INSERT OR IGNORE INTO permission_mode_event
               (session_id,ts,mode,raw_path,ts_source,src,from_mode,change_trigger)
               VALUES (?,?,?,NULL,'observed','otel',?,?)""",
            (
                event["session_id"],
                event["ts"],
                to_mode,
                from_mode,
                change_trigger,
            ),
        )

    events = conn.execute(
        "SELECT * FROM otel_event WHERE kind='api_request' AND request_id IS NOT NULL ORDER BY ts"
    ).fetchall()
    for event in events:
        existing = conn.execute(
            "SELECT source,server_tool_use FROM request WHERE request_id=?", (event["request_id"],)
        ).fetchone()
        if existing:
            inferred_server_tools = None
            if (
                not existing["server_tool_use"]
                and event["query_source"] == "web_search_tool"
            ):
                inferred_server_tools = json.dumps(
                    {"web_search_requests": 1}, sort_keys=True, separators=(",", ":")
                )
            conn.execute(
                """UPDATE request SET
                     query_source=COALESCE(query_source,?),
                     effort=COALESCE(effort,?),
                     cost_usd_sdk=COALESCE(cost_usd_sdk,?),
                     api_duration_ms=COALESCE(api_duration_ms,?),
                     server_tool_use=COALESCE(server_tool_use,?),
                     cache_w5m_tok=CASE WHEN source='otel' THEN 0 ELSE cache_w5m_tok END,
                     cache_w1h_tok=CASE WHEN source='otel' THEN 0 ELSE cache_w1h_tok END,
                     cache_wunknown_tok=CASE WHEN source='otel' THEN ?
                                             ELSE cache_wunknown_tok END
                   WHERE request_id=?""",
                (
                    event["query_source"], event["effort"], event["cost_usd_sdk"],
                    event["duration_ms"], inferred_server_tools,
                    event["cache_creation_tok"] or 0,
                    event["request_id"],
                ),
            )
            continue
        if event["session_id"]:
            conn.execute(
                """INSERT OR IGNORE INTO session
                   (session_id,project,slug,git_branch,cc_version,first_ts,last_ts)
                   VALUES (?,NULL,NULL,NULL,NULL,?,?)""",
                (event["session_id"], event["ts"], event["ts"]),
            )
        conn.execute(
            """INSERT OR IGNORE INTO request
               (request_id,session_id,lineage_id,prompt_id,ts,model,input_tok,output_tok,
                cache_read_tok,cache_w5m_tok,cache_w1h_tok,cache_wunknown_tok,
                server_tool_use,
                speed,is_synthetic,is_interrupted,
                on_main_path,source,parser_version,query_source,effort,cost_usd_sdk,
                end_ts,api_duration_ms)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?, ?,0,0,1,'otel',?,?,?,?,?,?)""",
            (
                event["request_id"], event["session_id"], event["session_id"],
                event["prompt_id"], event["ts"], _norm_model(event["model"]),
                event["input_tok"] or 0, event["output_tok"] or 0,
                event["cache_read_tok"] or 0, 0, 0, event["cache_creation_tok"] or 0,
                (
                    json.dumps(
                        {"web_search_requests": 1},
                        sort_keys=True,
                        separators=(",", ":"),
                    )
                    if event["query_source"] == "web_search_tool"
                    else None
                ),
                event["speed"], PARSER_VERSION, event["query_source"], event["effort"],
                event["cost_usd_sdk"],
                event["ts"], event["duration_ms"],
            ),
        )


def _derive_workflow_links(conn) -> None:
    conn.execute(
        """UPDATE agent SET parent_tool_use_id = (
               SELECT tool_use_id FROM tool_call
               WHERE tool_call.workflow_run_id = agent.workflow_run_id
               ORDER BY ts, tool_use_id LIMIT 1)
           WHERE workflow_run_id IS NOT NULL"""
    )


def _derive_prompt_attribution(conn, max_iterations: int = 16) -> None:
    """Fold notifications and propagate spawn-time prompts to a fixed point."""
    notifications = []
    for prompt_id, prompt_text in conn.execute(
        "SELECT prompt_id, text FROM prompt WHERE text IS NOT NULL ORDER BY prompt_id"
    ):
        head = _TASK_NOTIFICATION_HEAD.match(prompt_text)
        if not head:
            continue
        close = prompt_text.find("</task-notification>", head.end())
        body = prompt_text[head.end():close if close >= 0 else None]
        tool = _TOOL_USE_ID.search(body)
        task = _TASK_ID.search(body)
        if tool or task:
            notifications.append(
                (prompt_id, tool.group(1) if tool else None, task.group(1) if task else None)
            )

    for _ in range(max_iterations):
        notification_changes = 0
        if notifications:
            values = ",".join("(?,?,?)" for _ in notifications)
            params = [value for pair in notifications for value in pair]
            conn.execute(
                f"""WITH notification(prompt_id, tool_use_id, agent_id) AS (VALUES {values}),
                    origin AS (
                      SELECT n.prompt_id AS notification_prompt_id,
                        COALESCE(
                          (SELECT tc.prompt_id FROM tool_call tc
                           WHERE tc.tool_use_id = n.tool_use_id),
                          (SELECT tc.prompt_id FROM agent a
                           JOIN tool_call tc ON tc.tool_use_id = a.parent_tool_use_id
                           WHERE a.agent_id = n.agent_id)
                        ) AS origin_prompt_id
                      FROM notification n)
                    UPDATE request AS r SET prompt_id = (
                      SELECT o.origin_prompt_id FROM origin o
                      WHERE o.notification_prompt_id = r.prompt_id)
                    WHERE EXISTS (
                      SELECT 1 FROM origin o
                      WHERE o.notification_prompt_id = r.prompt_id
                        AND o.origin_prompt_id IS NOT NULL
                        AND o.origin_prompt_id != o.notification_prompt_id)""",
                params,
            )
            notification_changes = conn.execute("SELECT changes()").fetchone()[0]
        conn.execute(
            """UPDATE request SET prompt_id = (
                   SELECT tc.prompt_id FROM agent a
                   JOIN tool_call tc ON tc.tool_use_id = a.parent_tool_use_id
                   WHERE a.agent_id = request.agent_id)
               WHERE agent_id IS NOT NULL
                 AND EXISTS (
                   SELECT 1 FROM agent a
                   JOIN tool_call tc ON tc.tool_use_id = a.parent_tool_use_id
                   WHERE a.agent_id = request.agent_id
                     AND tc.prompt_id IS NOT NULL)
                 AND prompt_id IS NOT (
                   SELECT tc.prompt_id FROM agent a
                   JOIN tool_call tc ON tc.tool_use_id = a.parent_tool_use_id
                   WHERE a.agent_id = request.agent_id)"""
        )
        request_changes = conn.execute("SELECT changes()").fetchone()[0]
        conn.execute(
            """UPDATE tool_call SET prompt_id = (
                   SELECT prompt_id FROM request
                   WHERE request.request_id = tool_call.request_id)
               WHERE EXISTS (
                   SELECT 1 FROM request
                   WHERE request.request_id = tool_call.request_id)
                 AND prompt_id IS NOT (
                   SELECT prompt_id FROM request
                   WHERE request.request_id = tool_call.request_id)"""
        )
        tool_changes = conn.execute("SELECT changes()").fetchone()[0]
        if notification_changes == 0 and request_changes == 0 and tool_changes == 0:
            break
