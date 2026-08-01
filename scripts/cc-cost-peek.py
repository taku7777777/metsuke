#!/usr/bin/env python3
"""Claude Code transcriptを読み取り専用で集計する単一ファイルCLI。

ファイルへの書き込み、ネットワーク送信、環境変更は一切行いません。表示するUSDは
ローカルusageのAPI単価換算値であって、契約上の請求額ではありません。
既定でもホームパスとホスト名をマスクし、--redactでは本文を一切出しません。
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import math
import re
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple


PRICE_DATA = {
    "version": "2026-07-25",
    "checked_at": "2026-07-25",
    "defaults": {
        "cache_read_x": 0.1,
        "cache_w5m_x": 1.25,
        "cache_w1h_x": 2.0,
    },
    "models": [
        {"model": "claude-fable-5", "valid_from": "2026-01-01",
         "in_usd": 10.0, "out_usd": 50.0},
        {"model": "claude-mythos-5", "valid_from": "2026-01-01",
         "in_usd": 10.0, "out_usd": 50.0},
        {"model": "claude-opus-5", "valid_from": "2026-01-01",
         "in_usd": 5.0, "out_usd": 25.0},
        {"model": "claude-opus-4-8", "valid_from": "2025-01-01",
         "in_usd": 5.0, "out_usd": 25.0},
        {"model": "claude-opus-4-7", "valid_from": "2025-01-01",
         "valid_to": "2026-07-24", "in_usd": 5.0, "out_usd": 25.0},
        {"model": "claude-opus-4-7", "valid_from": "2026-07-24",
         "in_usd": 5.0, "out_usd": 25.0},
        {"model": "claude-opus-4-6", "valid_from": "2025-01-01",
         "in_usd": 5.0, "out_usd": 25.0},
        {"model": "claude-opus-4-5", "valid_from": "2025-01-01",
         "in_usd": 5.0, "out_usd": 25.0},
        {"model": "claude-opus-4-1", "valid_from": "2025-01-01",
         "in_usd": 15.0, "out_usd": 75.0},
        {"model": "claude-sonnet-5", "valid_from": "2026-01-01",
         "valid_to": "2026-09-01", "in_usd": 2.0, "out_usd": 10.0},
        {"model": "claude-sonnet-5", "valid_from": "2026-09-01",
         "in_usd": 3.0, "out_usd": 15.0},
        {"model": "claude-sonnet-4-6", "valid_from": "2025-01-01",
         "in_usd": 3.0, "out_usd": 15.0},
        {"model": "claude-sonnet-4-5", "valid_from": "2025-01-01",
         "in_usd": 3.0, "out_usd": 15.0},
        {"model": "claude-haiku-4-5", "valid_from": "2025-01-01",
         "in_usd": 1.0, "out_usd": 5.0},
    ],
    "server_tools": [
        {"tool": "web_search_requests", "valid_from": "2025-01-01",
         "usd_per_unit": 0.01},
        {"tool": "web_fetch_requests", "valid_from": "2025-01-01",
         "usd_per_unit": 0.0},
    ],
}

MODEL_DATE_SUFFIX = re.compile(r"-\d{8}$")
AGENT_FILE = re.compile(r"^agent-([0-9a-f]+).*\.jsonl$")
SECRET_PATTERNS = [
    re.compile(r"Authorization\s*:\s*Bearer\s+\S+", re.IGNORECASE),
    re.compile(r"\bsk-ant-[A-Za-z0-9_-]+"),
    re.compile(r"\bsk-[A-Za-z0-9_-]+"),
    re.compile(r"\bghp_[A-Za-z0-9_]+"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]+"),
    re.compile(r"\bAKIA[0-9A-Z]{12,}"),
    re.compile(r"\bxox[abcdeprs]-[A-Za-z0-9-]+"),
    re.compile(r"\bAIza[A-Za-z0-9_-]+"),
    re.compile(r"\bglpat-[A-Za-z0-9_-]+"),
    re.compile(r"\bnpm_[A-Za-z0-9_-]+"),
    re.compile(r"\bhf_[A-Za-z0-9_-]+"),
    re.compile(
        r"\beyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\b"
    ),
]
HOME_PATH = re.compile(r"/(?:Users|home)/[^/\s]+/")
SHELL_USER_HOST = re.compile(r"\b[A-Za-z0-9._-]+@[A-Za-z0-9._-]+\b")
COMPONENTS = (
    ("input", "通常入力"),
    ("output", "出力"),
    ("cache_w5m", "cache write(5分)"),
    ("cache_w1h", "cache write(1時間)"),
    ("cache_read", "cache read"),
    ("server_tool", "server tool"),
)
COMPONENT_LABELS = dict(COMPONENTS)
COMPONENT_LABELS["cache_creation"] = "cache write"
DOMINANT_COMPONENTS = (
    ("cache_read", ("cache_read",)),
    ("cache_creation", ("cache_w5m", "cache_w1h")),
    ("output", ("output",)),
    ("input", ("input",)),
    ("server_tool", ("server_tool",)),
)
COUNT_BANDS = (
    (50, "<50"),
    (200, "50-199"),
    (500, "200-499"),
    (None, "500+"),
)
SHARE_CARD_DAYS = 7
RALLY_MIN_PROMPTS = 30
TAIL_TOP_N = 5
PROMPT_ID_MISSING_DEGRADE_PCT = 5.0
DAYS_DEFAULT = object()


def _number(value: Any) -> int:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, (int, float)):
        return int(value)
    return 0


def normalize_model(model: Any) -> Optional[str]:
    if not isinstance(model, str) or not model:
        return None
    return MODEL_DATE_SUFFIX.sub("", model)


def parse_timestamp(value: Any) -> Optional[dt.datetime]:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def cache_tokens(usage: Dict[str, Any]) -> Tuple[int, int, bool]:
    detail = usage.get("cache_creation")
    if not isinstance(detail, dict):
        detail = {}
    w5m = detail.get("ephemeral_5m_input_tokens")
    w1h = detail.get("ephemeral_1h_input_tokens")
    if w5m is None and w1h is None:
        fallback = _number(usage.get("cache_creation_input_tokens"))
        return 0, fallback, True
    return _number(w5m), _number(w1h), False


def _path_context(path: Path) -> Tuple[Optional[str], Optional[str], bool]:
    parts = path.parts
    if "subagents" in parts:
        index = parts.index("subagents")
        session_id = parts[index - 1] if index else None
        match = AGENT_FILE.match(path.name)
        agent_id = match.group(1) if match else None
        return session_id, agent_id, True
    return path.stem, None, False


def _lineage(session_id: Optional[str], agent_id: Optional[str]) -> str:
    if agent_id:
        return "%s/%s" % (session_id or "unknown-session", agent_id)
    return session_id or "unknown-session"


def _prompt_text(record: Dict[str, Any]) -> Optional[str]:
    message = record.get("message")
    if not isinstance(message, dict):
        return None
    content = message.get("content")
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return None
    pieces = []
    for block in content:
        if not isinstance(block, dict) or block.get("type") != "text":
            continue
        text = block.get("text")
        if isinstance(text, str):
            pieces.append(text)
    return "\n".join(pieces) if pieces else None


def redact_secrets(value: str) -> str:
    result = value
    for pattern in SECRET_PATTERNS:
        result = pattern.sub("[REDACTED]", result)
    return result


def mask_prompt_context(value: str) -> str:
    result = HOME_PATH.sub("~/", value)
    return SHELL_USER_HOST.sub("<user>@<host>", result)


def _one_line(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip()


def _request_from_record(
    record: Dict[str, Any],
    path_session: Optional[str],
    path_agent: Optional[str],
    path_is_subagent: bool,
    prompt_state: Dict[str, str],
) -> Optional[Dict[str, Any]]:
    message = record.get("message")
    if not isinstance(message, dict):
        return None
    usage = message.get("usage")
    if not isinstance(usage, dict):
        return None
    request_id = record.get("requestId") or message.get("id")
    if not request_id:
        return None
    session_id = record.get("sessionId") or path_session
    agent_id = record.get("agentId") or path_agent
    lineage = _lineage(session_id, agent_id)
    prompt_id = record.get("promptId") or prompt_state.get(lineage)
    return {
        "request_id": str(request_id),
        "session_id": session_id,
        "agent_id": agent_id,
        "lineage": lineage,
        "prompt_id": prompt_id,
        "timestamp": parse_timestamp(record.get("timestamp")),
        "model": normalize_model(message.get("model")),
        "raw_model": message.get("model"),
        "usage": usage,
        "stop_reason": message.get("stop_reason"),
        "synthetic": bool(
            message.get("model") == "<synthetic>"
            or record.get("isApiErrorMessage")
        ),
        "is_subagent": bool(path_is_subagent or agent_id),
    }


def scan_transcripts(root: Path) -> Dict[str, Any]:
    files = sorted(path for path in root.rglob("*.jsonl") if path.is_file())
    candidates = {}
    prompt_state = {}
    prompts = {}
    parse_failures = 0
    sequence = 0

    for path in files:
        path_session, path_agent, path_is_subagent = _path_context(path)
        lineage = _lineage(path_session, path_agent)
        try:
            stream = path.open("r", encoding="utf-8", errors="replace")
        except OSError:
            parse_failures += 1
            continue
        with stream:
            for line in stream:
                if not line.strip():
                    continue
                try:
                    record = json.loads(line)
                except (ValueError, TypeError):
                    parse_failures += 1
                    continue
                if not isinstance(record, dict):
                    parse_failures += 1
                    continue
                record_session = record.get("sessionId") or path_session
                record_agent = record.get("agentId") or path_agent
                lineage = _lineage(record_session, record_agent)
                if record.get("type") == "user":
                    prompt_id = record.get("promptId")
                    if prompt_id:
                        prompt_state[lineage] = str(prompt_id)
                        text = _prompt_text(record)
                        if text is not None and str(prompt_id) not in prompts:
                            prompts[str(prompt_id)] = {
                                "text": text,
                                "timestamp": parse_timestamp(record.get("timestamp")),
                            }
                    continue
                if record.get("type") != "assistant":
                    continue
                request = _request_from_record(
                    record,
                    path_session,
                    path_agent,
                    path_is_subagent,
                    prompt_state,
                )
                if request is None:
                    continue
                sequence += 1
                request["sequence"] = sequence
                request_id = request["request_id"]
                slot = candidates.setdefault(request_id, {"last": None, "final": None})
                slot["last"] = request
                if request["stop_reason"] is not None:
                    slot["final"] = request

    selected = []
    for slot in candidates.values():
        request = slot["final"] or slot["last"]
        request["used_stop_fallback"] = slot["final"] is None
        selected.append(request)
    return {
        "files": files,
        "requests": selected,
        "prompts": prompts,
        "parse_failures": parse_failures,
    }


def load_prices(path: Optional[Path]) -> Dict[str, Any]:
    if path is None:
        return PRICE_DATA
    with path.open("r", encoding="utf-8") as stream:
        data = json.load(stream)
    if not isinstance(data, dict) or not isinstance(data.get("models"), list):
        raise ValueError("単価JSONにmodels配列がありません")
    if not data.get("checked_at"):
        raise ValueError("単価JSONにchecked_atがありません")
    return data


def price_at(
    prices: Dict[str, Any], model: Optional[str], timestamp: dt.datetime
) -> Optional[Dict[str, Any]]:
    if model is None:
        return None
    day = timestamp.date().isoformat()
    matches = []
    for row in prices.get("models", []):
        if not isinstance(row, dict) or row.get("model") != model:
            continue
        valid_from = row.get("valid_from")
        valid_to = row.get("valid_to")
        if isinstance(valid_from, str) and valid_from <= day:
            if valid_to is None or (isinstance(valid_to, str) and day < valid_to):
                matches.append(row)
    if len(matches) != 1:
        return None
    return matches[0]


def usage_item(
    usage: Dict[str, Any],
    model: Optional[str],
    timestamp: dt.datetime,
    prices: Dict[str, Any],
    kind: str,
) -> Dict[str, Any]:
    w5m, w1h, ttl_fallback = cache_tokens(usage)
    tokens = {
        "input": _number(usage.get("input_tokens")),
        "output": _number(usage.get("output_tokens")),
        "cache_w5m": w5m,
        "cache_w1h": w1h,
        "cache_read": _number(usage.get("cache_read_input_tokens")),
        "server_tool": 0,
    }
    server_usage = usage.get("server_tool_use")
    if not isinstance(server_usage, dict):
        server_usage = {}
    web_search = _number(server_usage.get("web_search_requests"))
    web_fetch = _number(server_usage.get("web_fetch_requests"))
    tokens["server_tool"] = web_search + web_fetch
    price = price_at(prices, model, timestamp)
    costs = dict((name, None) for name, _label in COMPONENTS)
    if price is not None:
        input_price = float(price["in_usd"])
        output_price = float(price["out_usd"])
        costs.update({
            "input": tokens["input"] * input_price / 1000000.0,
            "output": tokens["output"] * output_price / 1000000.0,
            "cache_w5m": tokens["cache_w5m"] * 1.25 * input_price / 1000000.0,
            "cache_w1h": tokens["cache_w1h"] * 2.0 * input_price / 1000000.0,
            "cache_read": tokens["cache_read"] * 0.1 * input_price / 1000000.0,
            "server_tool": web_search * 0.01,
        })
    effective = (
        tokens["input"]
        + tokens["cache_w5m"] * 1.25
        + tokens["cache_w1h"] * 2.0
        + tokens["cache_read"] * 0.1
    )
    return {
        "kind": kind,
        "model": model,
        "tokens": tokens,
        "costs": costs,
        "cost_usd": None if price is None else sum(costs.values()),
        "effective_input": effective,
        "ttl_fallback": ttl_fallback,
        "unknown_model": price is None,
    }


def request_items(request: Dict[str, Any], prices: Dict[str, Any]) -> List[Dict[str, Any]]:
    usage = request["usage"]
    timestamp = request["timestamp"]
    items = [usage_item(usage, request["model"], timestamp, prices, "message")]
    iterations = usage.get("iterations")
    if isinstance(iterations, list):
        for iteration in iterations:
            if not isinstance(iteration, dict):
                continue
            kind = iteration.get("type")
            if kind not in ("advisor_message", "fallback_message"):
                continue
            model = normalize_model(iteration.get("model")) or request["model"]
            items.append(usage_item(iteration, model, timestamp, prices, str(kind)))
    return items


def _nullable_sum(values: Iterable[Optional[float]]) -> Optional[float]:
    result = 0.0
    for value in values:
        if value is None:
            return None
        result += value
    return result


def _dominant(costs: Dict[str, Optional[float]]) -> Tuple[str, Optional[float]]:
    if any(value is None for value in costs.values()):
        return "判定不能（未知モデル）", None
    grouped = dict(
        (name, sum(costs[key] or 0.0 for key in keys))
        for name, keys in DOMINANT_COMPONENTS
    )
    total = sum(grouped.values())
    if total <= 0:
        return "該当なし", 0.0
    name = max(
        DOMINANT_COMPONENTS,
        key=lambda component: grouped[component[0]],
    )[0]
    return name, grouped[name] * 100.0 / total


def _count_band(count: int) -> str:
    for upper, label in COUNT_BANDS:
        if upper is None or count < upper:
            return label
    raise AssertionError("count band is incomplete")


def _nearest_rank(values: List[int], percentile: float) -> Optional[int]:
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, int(math.ceil(len(ordered) * percentile)))
    return ordered[min(rank, len(ordered)) - 1]


def _share_window(
    now: Optional[dt.datetime] = None,
) -> Tuple[dt.datetime, dt.datetime, dt.date, dt.date, int]:
    if now is None:
        local_now = dt.datetime.now().astimezone()
        today = local_now.date()
        start_local = dt.datetime.combine(
            today - dt.timedelta(days=SHARE_CARD_DAYS), dt.time.min
        ).astimezone()
        end_local = dt.datetime.combine(today, dt.time.min).astimezone()
    else:
        if now.tzinfo is None:
            local_now = now.astimezone()
        else:
            local_now = now
        today = local_now.date()
        start_local = dt.datetime.combine(
            today - dt.timedelta(days=SHARE_CARD_DAYS),
            dt.time.min,
            tzinfo=local_now.tzinfo,
        )
        end_local = dt.datetime.combine(
            today, dt.time.min, tzinfo=local_now.tzinfo
        )
    offset = local_now.utcoffset() or dt.timedelta(0)
    return (
        start_local.astimezone(dt.timezone.utc),
        end_local.astimezone(dt.timezone.utc),
        today - dt.timedelta(days=SHARE_CARD_DAYS),
        today - dt.timedelta(days=1),
        int(offset.total_seconds() / 60),
    )


def _share_pct(numerator: float, denominator: float) -> Optional[float]:
    if denominator == 0:
        return None
    return numerator * 100.0 / denominator


def _model_families() -> Tuple[str, ...]:
    # 外部の--pricesから任意文字列を持ち込まず、同梱表だけを閉じたenumの源にする。
    families = []
    for row in PRICE_DATA["models"]:
        model = row["model"]
        family = model[len("claude-"):] if model.startswith("claude-") else model
        if family not in families:
            families.append(family)
    return tuple(families)


def _model_family(model: Optional[str]) -> str:
    if model and model.startswith("claude-"):
        family = model[len("claude-"):]
        if family in _model_families():
            return family
    return "other"


def build_share_card(
    scan: Dict[str, Any],
    prices: Dict[str, Any],
    now: Optional[dt.datetime] = None,
) -> Dict[str, Any]:
    start, end, start_date, end_date, offset_minutes = _share_window(now)
    selected = []
    previous_timestamps = {}
    for original in scan["requests"]:
        timestamp = original["timestamp"]
        if timestamp is None or timestamp >= end or original["synthetic"]:
            continue
        if timestamp < start:
            previous = previous_timestamps.get(original["lineage"])
            if previous is None or timestamp > previous:
                previous_timestamps[original["lineage"]] = timestamp
            continue
        request = dict(original)
        request["items"] = request_items(request, prices)
        request["cost_usd"] = _nullable_sum(
            item["cost_usd"] for item in request["items"]
        )
        request["effective_input"] = sum(
            item["effective_input"] for item in request["items"]
        )
        selected.append(request)

    component_costs = dict((name, 0.0) for name, _label in COMPONENTS)
    model_costs = dict((family, 0.0) for family in _model_families())
    model_costs["other"] = 0.0
    known_total_cost = 0.0
    unknown_requests = 0
    for request in selected:
        request_unknown = False
        for item in request["items"]:
            if item["unknown_model"]:
                request_unknown = True
                continue
            item_cost = item["cost_usd"] or 0.0
            known_total_cost += item_cost
            family = _model_family(item["model"])
            model_costs[family] += item_cost
            for name, _label in COMPONENTS:
                component_costs[name] += item["costs"][name] or 0.0
        unknown_requests += int(request_unknown)

    grouped_costs = dict(
        (name, sum(component_costs[key] for key in keys))
        for name, keys in DOMINANT_COMPONENTS
    )
    if known_total_cost:
        dominant_term = max(
            DOMINANT_COMPONENTS,
            key=lambda component: grouped_costs[component[0]],
        )[0]
        dominant_share = _share_pct(
            grouped_costs[dominant_term], known_total_cost
        )
    else:
        dominant_term = None
        dominant_share = None

    main_requests = [request for request in selected if not request["is_subagent"]]
    prompt_groups = defaultdict(list)
    for request in main_requests:
        prompt_id = request.get("prompt_id")
        if prompt_id:
            prompt_groups[str(prompt_id)].append(request)
    rally_values = [len(requests) for requests in prompt_groups.values()]
    missing_prompt_ids = sum(
        int(not request.get("prompt_id")) for request in selected
    )
    missing_prompt_share = _share_pct(missing_prompt_ids, len(selected))
    degraded = []
    if (
        missing_prompt_share is not None
        and missing_prompt_share > PROMPT_ID_MISSING_DEGRADE_PCT
    ) or len(prompt_groups) < RALLY_MIN_PROMPTS:
        rally = {"p50": None, "p90": None}
        degraded.append("rally")
    else:
        rally = {
            "p50": _nearest_rank(rally_values, 0.50),
            "p90": _nearest_rank(rally_values, 0.90),
        }

    tail_prompt_costs = defaultdict(float)
    for request in selected:
        prompt_id = request.get("prompt_id")
        if not prompt_id:
            continue
        prompt_key = str(prompt_id)
        tail_prompt_costs[prompt_key] += sum(
            item["cost_usd"] or 0.0
            for item in request["items"]
            if item["cost_usd"] is not None
        )
    tail_degraded = (
        missing_prompt_share is not None
        and missing_prompt_share > PROMPT_ID_MISSING_DEGRADE_PCT
    ) or len(tail_prompt_costs) < RALLY_MIN_PROMPTS
    if tail_degraded:
        tail_share = None
        degraded.append("tail")
    else:
        tail_costs = sorted(tail_prompt_costs.values(), reverse=True)
        tail_share = _share_pct(
            sum(tail_costs[:TAIL_TOP_N]), sum(tail_costs)
        )

    bucket_keys = ("under_5m", "5_to_60m", "over_60m")
    buckets = dict(
        (key, {"cache_write": 0, "prefix": 0, "effective_input": 0.0})
        for key in bucket_keys
    )
    by_lineage = defaultdict(list)
    for request in selected:
        by_lineage[request["lineage"]].append(request)
    for requests in by_lineage.values():
        requests.sort(key=lambda request: (request["timestamp"], request["sequence"]))
        previous = previous_timestamps.get(requests[0]["lineage"])
        for request in requests:
            if previous is None:
                previous = request["timestamp"]
                continue
            gap_seconds = (request["timestamp"] - previous).total_seconds()
            previous = request["timestamp"]
            if gap_seconds < 300:
                key = "under_5m"
            elif gap_seconds <= 3600:
                key = "5_to_60m"
            else:
                key = "over_60m"
            for item in request["items"]:
                tokens = item["tokens"]
                creation = tokens["cache_w5m"] + tokens["cache_w1h"]
                buckets[key]["cache_write"] += creation
                buckets[key]["prefix"] += (
                    tokens["input"] + tokens["cache_read"] + creation
                )
                buckets[key]["effective_input"] += item["effective_input"]

    total_effective = sum(request["effective_input"] for request in selected)
    main_over_200k = 0
    for request in main_requests:
        tokens = request["items"][0]["tokens"]
        prefix = (
            tokens["input"]
            + tokens["cache_read"]
            + tokens["cache_w5m"]
            + tokens["cache_w1h"]
        )
        main_over_200k += int(prefix > 200000)

    subagent_requests = sum(int(request["is_subagent"]) for request in selected)
    subagent_known_cost = sum(
        item["cost_usd"] or 0.0
        for request in selected
        if request["is_subagent"]
        for item in request["items"]
        if item["cost_usd"] is not None
    )
    sessions = set(
        request["session_id"] for request in selected if request["session_id"]
    )
    cost_share_order = (
        "input", "output", "cache_creation", "cache_read", "server_tool"
    )
    return {
        "schema_version": "share-card/1",
        "window": {
            "start_date": start_date.isoformat(),
            "end_date": end_date.isoformat(),
            "days": SHARE_CARD_DAYS,
            "tz_offset_minutes": offset_minutes,
        },
        "counts_band": {
            "prompts": _count_band(len(prompt_groups)),
            "requests": _count_band(len(selected)),
            "sessions": _count_band(len(sessions)),
        },
        "dominant": {"term": dominant_term, "share_pct": dominant_share},
        "cost_share_pct": dict(
            (name, _share_pct(grouped_costs[name], known_total_cost))
            for name in cost_share_order
        ),
        "model_cost_share_pct": dict(
            (name, _share_pct(cost, known_total_cost))
            for name, cost in model_costs.items()
        ),
        "gap": {
            "under_5m": {
                "rewrite_rate_pct": _share_pct(
                    buckets["under_5m"]["cache_write"],
                    buckets["under_5m"]["prefix"],
                )
            },
            "5_to_60m": {
                "rewrite_rate_pct": _share_pct(
                    buckets["5_to_60m"]["cache_write"],
                    buckets["5_to_60m"]["prefix"],
                )
            },
            "over_60m": {
                "rewrite_rate_pct": _share_pct(
                    buckets["over_60m"]["cache_write"],
                    buckets["over_60m"]["prefix"],
                )
            },
            "over_60_effective_share_pct": _share_pct(
                buckets["over_60m"]["effective_input"], total_effective
            ),
        },
        "context": {
            "over_200k_prefix_share_pct": _share_pct(
                main_over_200k, len(main_requests)
            )
        },
        "subagent": {
            "request_share_pct": _share_pct(subagent_requests, len(selected)),
            "cost_share_pct": _share_pct(subagent_known_cost, known_total_cost),
        },
        "rally": rally,
        "tail": {"top5_cost_share_pct": tail_share},
        "data_quality": {
            "prompt_id_missing_request_share_pct": missing_prompt_share,
            "subagent_requests_detected": bool(subagent_requests),
            "unknown_model_share_pct": _share_pct(
                unknown_requests, len(selected)
            ),
            "json_parse_failures": scan["parse_failures"],
            "degraded": degraded,
        },
    }


def analyze(
    scan: Dict[str, Any],
    prices: Dict[str, Any],
    days: int,
    top: int,
    redact: bool,
    now: Optional[dt.datetime] = None,
) -> Dict[str, Any]:
    current = now or dt.datetime.now(dt.timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=dt.timezone.utc)
    current = current.astimezone(dt.timezone.utc)
    start = current - dt.timedelta(days=days)
    excluded = 0
    selected = []
    previous_timestamps = {}
    for request in scan["requests"]:
        timestamp = request["timestamp"]
        if timestamp is None or timestamp > current:
            continue
        if request["synthetic"]:
            if timestamp >= start:
                excluded += 1
            continue
        if timestamp < start:
            previous = previous_timestamps.get(request["lineage"])
            if previous is None or timestamp > previous:
                previous_timestamps[request["lineage"]] = timestamp
            continue
        request = dict(request)
        request["items"] = request_items(request, prices)
        request["cost_usd"] = _nullable_sum(
            item["cost_usd"] for item in request["items"]
        )
        request["effective_input"] = sum(
            item["effective_input"] for item in request["items"]
        )
        selected.append(request)

    component_tokens = dict((name, 0) for name, _label in COMPONENTS)
    component_effective = dict((name, 0.0) for name, _label in COMPONENTS)
    component_cost_values = dict((name, []) for name, _label in COMPONENTS)
    unknown_models = 0
    ttl_fallbacks = 0
    for request in selected:
        for item in request["items"]:
            unknown_models += int(item["unknown_model"])
            ttl_fallbacks += int(item["ttl_fallback"])
            for name, _label in COMPONENTS:
                tokens = item["tokens"][name]
                component_tokens[name] += tokens
                if name == "input":
                    component_effective[name] += tokens
                elif name == "cache_w5m":
                    component_effective[name] += tokens * 1.25
                elif name == "cache_w1h":
                    component_effective[name] += tokens * 2.0
                elif name == "cache_read":
                    component_effective[name] += tokens * 0.1
                component_cost_values[name].append(item["costs"][name])
    component_costs = dict(
        (name, _nullable_sum(values))
        for name, values in component_cost_values.items()
    )
    dominant_name, dominant_share = _dominant(component_costs)

    prompt_groups = {}
    for request in selected:
        prompt_id = request.get("prompt_id") or "（promptIdなし）"
        group = prompt_groups.setdefault(
            prompt_id,
            {
                "prompt_id": prompt_id,
                "timestamp": None,
                "requests": [],
                "component_cost_values": defaultdict(list),
            },
        )
        group["requests"].append(request)
        if group["timestamp"] is None or request["timestamp"] < group["timestamp"]:
            group["timestamp"] = request["timestamp"]
        for item in request["items"]:
            for name, _label in COMPONENTS:
                group["component_cost_values"][name].append(item["costs"][name])

    prompt_rows = []
    for prompt_id, group in prompt_groups.items():
        costs = dict(
            (name, _nullable_sum(group["component_cost_values"][name]))
            for name, _label in COMPONENTS
        )
        cost_usd = _nullable_sum(request["cost_usd"] for request in group["requests"])
        group_dominant, _share = _dominant(costs)
        prompt = scan["prompts"].get(prompt_id, {})
        text = prompt.get("text") or "（本文を取得できません）"
        safe_text = mask_prompt_context(redact_secrets(text))
        if redact:
            body = "長さ=%d hash=%s" % (
                len(text),
                hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:8],
            )
        else:
            body = _one_line(safe_text)[:60]
        prompt_rows.append({
            "prompt_id": prompt_id,
            "timestamp": group["timestamp"],
            "request_count": len(group["requests"]),
            "cost_usd": cost_usd,
            "dominant": group_dominant,
            "body": body,
        })
    prompt_rows.sort(
        key=lambda row: (
            row["cost_usd"] is not None,
            row["cost_usd"] if row["cost_usd"] is not None else 0.0,
            row["timestamp"],
        ),
        reverse=True,
    )
    prompt_rows = prompt_rows[:top]

    bucket_specs = (
        ("under_5m", "5分未満"),
        ("5_to_60m", "5〜60分"),
        ("over_60m", "60分超"),
    )
    buckets = dict(
        (
            key,
            {
                "key": key,
                "label": label,
                "count": 0,
                "cache_write": 0,
                "prefix": 0,
                "effective_input": 0.0,
            },
        )
        for key, label in bucket_specs
    )
    by_lineage = defaultdict(list)
    for request in selected:
        by_lineage[request["lineage"]].append(request)
    for requests in by_lineage.values():
        requests.sort(key=lambda request: (request["timestamp"], request["sequence"]))
        previous = previous_timestamps.get(requests[0]["lineage"])
        for request in requests:
            if previous is None:
                previous = request["timestamp"]
                continue
            gap = (request["timestamp"] - previous).total_seconds()
            previous = request["timestamp"]
            if gap < 300:
                key = "under_5m"
            elif gap <= 3600:
                key = "5_to_60m"
            else:
                key = "over_60m"
            bucket = buckets[key]
            bucket["count"] += 1
            for item in request["items"]:
                tokens = item["tokens"]
                creation = tokens["cache_w5m"] + tokens["cache_w1h"]
                prefix = tokens["input"] + tokens["cache_read"] + creation
                bucket["cache_write"] += creation
                bucket["prefix"] += prefix
                bucket["effective_input"] += item["effective_input"]
    bucket_rows = []
    for key, _label in bucket_specs:
        bucket = buckets[key]
        bucket["average_cache_write"] = (
            bucket["cache_write"] / float(bucket["count"])
            if bucket["count"] else 0.0
        )
        bucket["rewrite_rate"] = (
            bucket["cache_write"] * 100.0 / bucket["prefix"]
            if bucket["prefix"] else 0.0
        )
        bucket_rows.append(bucket)
    total_effective = sum(request["effective_input"] for request in selected)
    over_60_share = (
        buckets["over_60m"]["effective_input"] * 100.0 / total_effective
        if total_effective else 0.0
    )

    sessions = set(
        request["session_id"] for request in selected if request["session_id"]
    )
    subagent_requests = sum(int(request["is_subagent"]) for request in selected)
    stop_fallbacks = sum(
        int(request["used_stop_fallback"]) for request in selected
    )
    subagent_cost = _nullable_sum(
        request["cost_usd"] for request in selected if request["is_subagent"]
    )
    total_cost = _nullable_sum(request["cost_usd"] for request in selected)
    subagent_request_share = (
        subagent_requests * 100.0 / len(selected) if selected else 0.0
    )
    subagent_cost_share = (
        subagent_cost * 100.0 / total_cost
        if subagent_cost is not None and total_cost not in (None, 0)
        else None
    )

    components = []
    total_component_cost = _nullable_sum(component_costs.values())
    for name, label in COMPONENTS:
        cost = component_costs[name]
        share = (
            cost * 100.0 / total_component_cost
            if cost is not None and total_component_cost not in (None, 0)
            else None
        )
        components.append({
            "key": name,
            "label": label,
            "tokens": component_tokens[name],
            "effective_input": component_effective[name],
            "cost_usd": cost,
            "share_pct": share,
        })

    return {
        "price_checked_at": prices.get("checked_at"),
        "disclaimer": "これはAPI単価換算値であり請求額ではない",
        "A": {
            "start": start,
            "end": current,
            "days": days,
            "files": len(scan["files"]),
            "sessions": len(sessions),
            "requests": len(selected),
            "subagent_requests": subagent_requests,
            "excluded": excluded,
            "unknown_models": unknown_models,
            "ttl_fallbacks": ttl_fallbacks,
            "stop_fallbacks": stop_fallbacks,
            "json_parse_failures": scan["parse_failures"],
        },
        "B": {
            "components": components,
            "dominant": dominant_name,
            "dominant_share_pct": dominant_share,
            "total_cost_usd": total_component_cost,
            "total_effective_input": total_effective,
        },
        "C": prompt_rows,
        "D": {
            "buckets": bucket_rows,
            "over_60_effective_share_pct": over_60_share,
        },
        "E": {
            "dominant": dominant_name,
            "dominant_share_pct": dominant_share,
            "over_60_count": buckets["over_60m"]["count"],
            "over_60_effective_input": buckets["over_60m"]["effective_input"],
            "over_60_effective_share_pct": over_60_share,
            "subagent_requests": subagent_requests,
            "subagent_request_share_pct": subagent_request_share,
            "subagent_cost_share_pct": subagent_cost_share,
        },
    }


def _fmt_int(value: float) -> str:
    return format(int(round(value)), ",")


def _fmt_usd(value: Optional[float]) -> str:
    return "NULL" if value is None else "$%0.4f" % value


def _fmt_pct(value: Optional[float]) -> str:
    return "NULL" if value is None else "%5.1f%%" % value


def _local_time(value: dt.datetime) -> str:
    return value.astimezone().strftime("%Y-%m-%d %H:%M")


def render_text(report: Dict[str, Any]) -> str:
    a = report["A"]
    b = report["B"]
    d = report["D"]
    e = report["E"]
    lines = [
        "Claude Code コスト・ピーク",
        "単価確認日: %s / %s" % (
            report["price_checked_at"], report["disclaimer"]
        ),
        "",
        "A. 計測範囲",
        "  対象期間                         %s 〜 %s"
        % (_local_time(a["start"]), _local_time(a["end"])),
        "  走査ファイル数                   %8s" % _fmt_int(a["files"]),
        "  セッション数                     %8s" % _fmt_int(a["sessions"]),
        "  重複除去後のrequest数             %8s" % _fmt_int(a["requests"]),
        "    うちサブエージェント             %8s" % _fmt_int(a["subagent_requests"]),
        "  要確認（0でなければ疑う）",
        "    未知モデル                      %8s" % _fmt_int(a["unknown_models"]),
        "    JSONパース失敗行                %8s" % _fmt_int(a["json_parse_failures"]),
        "  参考（0でなくても正常）",
        "    除外(synthetic/APIエラー)        %8s" % _fmt_int(a["excluded"]),
        "    TTL内訳なし                     %8s" % _fmt_int(a["ttl_fallbacks"]),
        "    stop_reason無しで代替採用        %8s" % _fmt_int(a["stop_fallbacks"]),
        "  ※ 未知モデルまたはJSONパース失敗行が0でない場合は、この先の数字より先に"
        "そちらを疑ってください。それ以外の項目は0でなくても正常です。",
        "",
        "B. 費目内訳",
        "  %-22s %14s %16s %12s %8s"
        % ("費目", "トークン数/回数", "実効入力", "概算USD", "シェア"),
    ]
    for row in b["components"]:
        token_value = (
            "%s 回" % _fmt_int(row["tokens"])
            if row["key"] == "server_tool"
            else _fmt_int(row["tokens"])
        )
        effective_value = (
            "—"
            if row["key"] in ("output", "server_tool")
            else _fmt_int(row["effective_input"])
        )
        lines.append(
            "  %-22s %14s %16s %12s %8s"
            % (
                row["label"],
                token_value,
                effective_value,
                _fmt_usd(row["cost_usd"]),
                _fmt_pct(row["share_pct"]),
            )
        )
    lines.append(
        "  支配費目: %s%s"
        % (
            COMPONENT_LABELS.get(b["dominant"], b["dominant"]),
            " (%0.1f%%)" % b["dominant_share_pct"]
            if b["dominant_share_pct"] is not None else "",
        )
    )
    lines.extend([
        "",
        "C. 高額プロンプト Top %d" % len(report["C"]),
        "  %-16s %7s %12s %-22s %s"
        % ("時刻", "request", "概算USD", "支配費目", "本文先頭60字"),
    ])
    for row in report["C"]:
        lines.append(
            "  %-16s %7d %12s %-22s %s"
            % (
                _local_time(row["timestamp"]),
                row["request_count"],
                _fmt_usd(row["cost_usd"]),
                COMPONENT_LABELS.get(row["dominant"], row["dominant"]),
                row["body"],
            )
        )
    lines.extend([
        "",
        "D. 離席とプレフィックス再作成",
        "  %-10s %8s %18s %16s %16s"
        % ("経過時間", "件数", "平均cache write", "再書込率", "実効入力"),
    ])
    for row in d["buckets"]:
        marker = " ◀" if row["key"] == "over_60m" else ""
        lines.append(
            "  %-10s %8d %18s %15.1f%% %16s%s"
            % (
                row["label"],
                row["count"],
                _fmt_int(row["average_cache_write"]),
                row["rewrite_rate"],
                _fmt_int(row["effective_input"]),
                marker,
            )
        )
    lines.append(
        "  60分超バケットの実効入力は全体の %0.1f%%"
        % d["over_60_effective_share_pct"]
    )
    dominant = COMPONENT_LABELS.get(e["dominant"], e["dominant"])
    if e["dominant_share_pct"] is not None:
        dominant += " (%0.1f%%)" % e["dominant_share_pct"]
    cost_share = _fmt_pct(e["subagent_cost_share_pct"])
    lines.extend([
        "",
        "E. まとめ3行",
        "  1. あなたの支配費目: %s" % dominant,
        "  2. 60分超の離席後に作り直したプレフィックス: %d件 / 実効%sトークン / 全体の%0.1f%%"
        % (
            e["over_60_count"],
            _fmt_int(e["over_60_effective_input"]),
            e["over_60_effective_share_pct"],
        ),
        "  3. サブエージェント構成比: request %0.1f%% / 概算USD %s"
        % (e["subagent_request_share_pct"], cost_share),
    ])
    return "\n".join(lines)


def _json_ready(value: Any) -> Any:
    if isinstance(value, dt.datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return dict((key, _json_ready(item)) for key, item in value.items())
    if isinstance(value, list):
        return [_json_ready(item) for item in value]
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Claude Codeのローカルtranscriptを読み取り専用で集計し、"
            "API単価換算の支配費目を表示します。"
        ),
        epilog="ファイル書込・ネットワーク送信は行いません。",
    )
    parser.add_argument(
        "--days", type=int, default=DAYS_DEFAULT, help="直近の日数（既定: 14）"
    )
    parser.add_argument("--top", type=int, default=5, help="高額プロンプト件数（既定: 5）")
    parser.add_argument(
        "--redact",
        action="store_true",
        help=(
            "既定でもホームパスとホスト名はマスク。指定時は本文を一切出さず、"
            "長さとSHA-256先頭8桁だけ表示"
        ),
    )
    parser.add_argument("--json", action="store_true", help="機械可読JSONで出力")
    parser.add_argument(
        "--share-card",
        action="store_true",
        help="昨日までの完結した7日を共有用JSONで出力",
    )
    parser.add_argument(
        "--dir",
        type=Path,
        default=Path.home() / ".claude" / "projects",
        help="transcriptルート（既定: ~/.claude/projects）",
    )
    parser.add_argument(
        "--prices",
        type=Path,
        help="同梱単価の代わりに使うSCD2形式のJSON",
    )
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.share_card and args.days is not DAYS_DEFAULT:
        parser.error("--share-card と --days は同時に指定できません")
    if args.share_card and args.json:
        parser.error("--share-card と --json は同時に指定できません")
    days = 14 if args.days is DAYS_DEFAULT else args.days
    if days <= 0:
        parser.error("--days は1以上を指定してください")
    if args.top < 0:
        parser.error("--top は0以上を指定してください")
    if not args.dir.is_dir():
        print(
            "Claude Codeのtranscriptが見つかりません。`--dir` で指定してください",
            file=sys.stderr,
        )
        return 1
    try:
        prices = load_prices(args.prices)
        scan = scan_transcripts(args.dir)
    except (OSError, ValueError, json.JSONDecodeError) as error:
        print("読み取りに失敗しました: %s" % error, file=sys.stderr)
        return 1
    if args.share_card:
        card = build_share_card(scan, prices)
        print(json.dumps(card, ensure_ascii=False, indent=2, sort_keys=True))
        return 0
    report = analyze(scan, prices, days, args.top, args.redact)
    if report["A"]["requests"] == 0:
        message = (
            "対象期間内にrequestがありません。`--days` を伸ばして再実行してください。"
        )
        if args.json:
            output = _json_ready(report)
            output["message"] = message
            print(json.dumps(output, ensure_ascii=False, indent=2, sort_keys=True))
        else:
            print(
                "単価確認日: %s / %s"
                % (report["price_checked_at"], report["disclaimer"])
            )
            print(message)
        return 0
    if args.json:
        print(json.dumps(
            _json_ready(report), ensure_ascii=False, indent=2, sort_keys=True
        ))
    else:
        print(render_text(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
