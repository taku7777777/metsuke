"""Anthropic Cost API synchronization and rebuildable fact ingestion."""

# Source: https://platform.claude.com/docs/en/api/admin-api/usage-cost/get-cost-report
# Guide: https://platform.claude.com/docs/en/manage-claude/usage-cost-api
# Checked: 2026-07-25

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from . import config
from .redaction import redact


ENDPOINT = "https://api.anthropic.com/v1/organizations/cost_report"
SUPPORTED_COST_TYPES = {"tokens", "web_search", "code_execution", "session_usage"}


def _quarantine(conn, src: str, reason: str, value) -> None:
    raw = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    reason = reason[:200]
    raw = redact(raw)[0][:4000]
    exists = conn.execute(
        """SELECT 1 FROM quarantine
           WHERE src=? AND reason=? AND raw=? LIMIT 1""",
        (src, reason, raw),
    ).fetchone()
    if not exists:
        conn.execute(
            "INSERT INTO quarantine VALUES (?,?,?,?)",
            (time.time(), src, reason, raw),
        )


def _date(value: str) -> dt.date:
    try:
        parsed = dt.date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError("date must be YYYY-MM-DD") from exc
    if parsed.isoformat() != value:
        raise ValueError("date must be YYYY-MM-DD")
    return parsed


def _workspace(value: str | None) -> str:
    result = value or config.value("METSUKE_ANTHROPIC_WORKSPACE_ID")
    if not result:
        raise ValueError(
            "Claude Code workspace is required (--workspace or "
            "METSUKE_ANTHROPIC_WORKSPACE_ID)"
        )
    if result == "default":
        return ""
    if not result.startswith("wrkspc_"):
        raise ValueError(
            "workspace must be a Claude workspace ID beginning with wrkspc_ "
            "or the literal default"
        )
    return result


def _fetch_page(
    params: list[tuple[str, str]], admin_key: str, opener=urllib.request.urlopen
) -> dict:
    url = ENDPOINT + "?" + urllib.parse.urlencode(params)
    request = urllib.request.Request(
        url,
        headers={
            "anthropic-version": "2023-06-01",
            "x-api-key": admin_key,
            "User-Agent": "metsuke/official-cost-sync",
        },
    )
    try:
        with opener(request, timeout=30) as response:
            payload = json.loads(response.read())
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")[:500]
        raise RuntimeError(f"Anthropic Cost API returned HTTP {exc.code}: {body}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Anthropic Cost API request failed: {exc.reason}") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        raise ValueError("unexpected Anthropic Cost API response")
    return payload


def _write_snapshot(payload: dict, observed_at: float, scope: dict) -> Path:
    config.ensure_dirs()
    envelope = {
        "schema": 1,
        "observed_at": observed_at,
        "scope": scope,
        "payload": payload,
    }
    raw = (json.dumps(envelope, sort_keys=True, separators=(",", ":")) + "\n").encode()
    digest = hashlib.sha256(raw).hexdigest()[:16]
    target = config.official_cost_dir() / f"{int(observed_at * 1_000_000):020d}-{digest}.json"
    temporary = target.with_name("." + target.name + f".tmp-{os.getpid()}")
    temporary.write_bytes(raw)
    os.chmod(temporary, config.FILE_MODE)
    os.replace(temporary, target)
    return target


def sync(
    date_from: str,
    date_to: str,
    workspace_id: str | None = None,
    *,
    opener=urllib.request.urlopen,
) -> dict:
    """Fetch [date_from,date_to) daily costs and save immutable snapshots."""
    start = _date(date_from)
    end = _date(date_to)
    if end <= start:
        raise ValueError("--to must be later than --from (the end date is exclusive)")
    if (end - start).days > 31:
        raise ValueError("Cost API sync range must be 31 days or fewer")
    workspace = _workspace(workspace_id)
    admin_key = os.environ.get("ANTHROPIC_ADMIN_KEY")
    if not admin_key:
        raise ValueError("ANTHROPIC_ADMIN_KEY is required and is never persisted")

    base = [
        ("starting_at", f"{start.isoformat()}T00:00:00Z"),
        ("ending_at", f"{end.isoformat()}T00:00:00Z"),
        ("bucket_width", "1d"),
        ("group_by[]", "workspace_id"),
        ("group_by[]", "description"),
        ("limit", "31"),
    ]
    page = None
    pages = 0
    rows = 0
    buckets: list[dict] = []
    while True:
        params = base + ([("page", page)] if page else [])
        payload = _fetch_page(params, admin_key, opener=opener)
        pages += 1
        buckets.extend(payload["data"])
        rows += sum(len(bucket.get("results") or []) for bucket in payload["data"])
        if not payload.get("has_more"):
            break
        page = payload.get("next_page")
        if not isinstance(page, str) or not page:
            raise ValueError("Cost API said has_more without next_page")
    observed_at = time.time()
    merged = {"data": buckets, "has_more": False, "next_page": None}
    snapshot = _write_snapshot(
        merged,
        observed_at,
        {
            "starting_at": f"{start.isoformat()}T00:00:00Z",
            "ending_at": f"{end.isoformat()}T00:00:00Z",
            "workspace_id": workspace,
        },
    )
    return {
        "from": start.isoformat(),
        "to_exclusive": end.isoformat(),
        "workspace_id": workspace,
        "pages": pages,
        "rows": rows,
        "snapshots": [str(snapshot)],
    }


def ingest(conn) -> int:
    """Replay all immutable Cost API snapshots into the fact table."""
    directory = config.official_cost_dir()
    if not directory.exists():
        return 0
    ingested = 0
    for path in sorted(directory.glob("*.json")):
        raw_snapshot = ""
        try:
            raw_snapshot = path.read_text()
            envelope = json.loads(raw_snapshot)
            if not isinstance(envelope, dict):
                raise ValueError("Cost API snapshot must be an object")
            observed_at = float(envelope["observed_at"])
            payload = envelope["payload"]
            if not isinstance(payload, dict):
                raise ValueError("Cost API snapshot payload must be an object")
            buckets = payload.get("data") or []
            if not isinstance(buckets, list):
                raise ValueError("Cost API snapshot data must be a list")
            scope = envelope.get("scope")
            if scope is not None and not isinstance(scope, dict):
                raise ValueError("Cost API snapshot scope must be an object")
        except (OSError, KeyError, TypeError, ValueError) as exc:
            _quarantine(conn, path.name, repr(exc), raw_snapshot)
            continue
        if scope:
            try:
                scope_workspace = scope["workspace_id"]
                if not isinstance(scope_workspace, str):
                    raise ValueError("Cost API snapshot workspace_id must be a string")
                snapshot_result_rows = 0
                snapshot_workspaces: set[str] = set()
                for bucket in buckets:
                    if not isinstance(bucket, dict):
                        continue
                    results = bucket.get("results")
                    if not isinstance(results, list):
                        continue
                    snapshot_result_rows += len(results)
                    for item in results:
                        if not isinstance(item, dict):
                            continue
                        item_workspace = item.get("workspace_id")
                        if item_workspace is None:
                            snapshot_workspaces.add("")
                        elif isinstance(item_workspace, str):
                            snapshot_workspaces.add(item_workspace)
                        else:
                            snapshot_workspaces.add("<invalid>")
                scope_values = (
                    scope["starting_at"],
                    scope["ending_at"],
                    scope_workspace,
                    observed_at,
                )
            except (KeyError, ValueError) as exc:
                _quarantine(conn, path.name, repr(exc), raw_snapshot)
                continue
            conn.executemany(
                """INSERT INTO meta(key,value)
                   VALUES (?,?)
                   ON CONFLICT(key) DO UPDATE SET value=excluded.value""",
                (
                    ("official_cost_workspace_id", scope_workspace),
                    (
                        "official_cost_snapshot_result_rows",
                        str(snapshot_result_rows),
                    ),
                    (
                        "official_cost_snapshot_workspaces",
                        json.dumps(
                            sorted(snapshot_workspaces),
                            ensure_ascii=False,
                            separators=(",", ":"),
                        ),
                    ),
                ),
            )
            conn.execute(
                """DELETE FROM official_cost_daily
                   WHERE starting_at>=? AND starting_at<?
                     AND workspace_id=? AND observed_at<=?""",
                scope_values,
            )
        for bucket in buckets:
            if not isinstance(bucket, dict):
                _quarantine(
                    conn,
                    path.name,
                    "ValueError('Cost API bucket must be an object')",
                    bucket,
                )
                continue
            starting_at = bucket.get("starting_at")
            ending_at = bucket.get("ending_at")
            if not isinstance(starting_at, str) or not isinstance(ending_at, str):
                _quarantine(
                    conn,
                    path.name,
                    "ValueError('invalid Cost API bucket')",
                    bucket,
                )
                continue
            results = bucket.get("results")
            if not isinstance(results, list):
                _quarantine(
                    conn,
                    path.name,
                    "ValueError('Cost API bucket results must be a list')",
                    bucket,
                )
                continue
            for item in results:
                try:
                    if not isinstance(item, dict):
                        raise ValueError("Cost API result must be an object")
                    item_workspace = item.get("workspace_id") or ""
                    if scope and item_workspace != scope_workspace:
                        continue
                    cost_type = item.get("cost_type")
                    if cost_type not in SUPPORTED_COST_TYPES:
                        raise ValueError(f"unknown Cost API cost_type {cost_type!r}")
                    if item.get("currency") != "USD":
                        raise ValueError(
                            f"unsupported Cost API currency {item.get('currency')!r}"
                        )
                    amount_usd = float(item["amount"]) / 100.0
                except (KeyError, TypeError, ValueError) as exc:
                    _quarantine(conn, path.name, repr(exc), item)
                    continue
                values = (
                    starting_at,
                    ending_at,
                    item_workspace,
                    cost_type,
                    item.get("description") or "",
                    item.get("model") or "",
                    item.get("token_type") or "",
                    item.get("context_window") or "",
                    item.get("inference_geo") or "",
                    item.get("service_tier") or "",
                    amount_usd,
                    observed_at,
                )
                conn.execute(
                    """INSERT INTO official_cost_daily(
                           starting_at,ending_at,workspace_id,cost_type,description,
                           model,token_type,context_window,inference_geo,service_tier,
                           amount_usd,observed_at
                       ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
                       ON CONFLICT(
                           starting_at,workspace_id,cost_type,description,model,token_type,
                           context_window,inference_geo,service_tier
                       ) DO UPDATE SET
                           ending_at=excluded.ending_at,
                           amount_usd=excluded.amount_usd,
                           observed_at=excluded.observed_at
                       WHERE excluded.observed_at>=official_cost_daily.observed_at""",
                    values,
                )
                ingested += 1
    return ingested
