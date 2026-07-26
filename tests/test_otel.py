import datetime as dt
import json
import sqlite3
import time
from pathlib import Path

import pytest

from metsuke import archiver, ingest, ledger


ROOT = Path(__file__).parents[1]
TOOL_DECISION_FIXTURE = ROOT / "tests" / "fixtures" / "otel" / "tool_decision.json"


def _attr(key, value, value_type="stringValue"):
    return {"key": key, "value": {value_type: value}}


def _record(kind, ts, request_id, *, session_id="session-1", sequence=1):
    attrs = [
        _attr("event.name", kind),
        _attr("session.id", session_id),
        _attr("event.sequence", str(sequence), "intValue"),
    ]
    if request_id is not None:
        attrs.append(_attr("request_id", request_id))
    if kind == "api_request":
        attrs.extend(
            [
                _attr("prompt.id", "prompt-1"),
                _attr("model", "claude-sonnet-5-20260701"),
                _attr("effort", "high"),
                _attr("query_source", "away_summary"),
                _attr("speed", "fast"),
                _attr("input_tokens", 100, "intValue"),
                _attr("output_tokens", "200", "intValue"),
                _attr("cache_read_tokens", 300, "intValue"),
                _attr("cache_creation_tokens", 400, "intValue"),
                _attr("cost_usd", 0.123, "doubleValue"),
                _attr("duration_ms", 42.5, "doubleValue"),
            ]
        )
    elif kind == "api_error":
        attrs.extend([_attr("error", "overloaded"), _attr("status_code", 529, "intValue")])
    else:
        attrs.append(_attr("prompt", "private full text must be dropped"))
    return {"timeUnixNano": str(int(ts * 1e9)), "attributes": attrs}


def _envelope(records, resource_attributes=None):
    resource = {}
    if resource_attributes:
        resource["resource"] = {"attributes": resource_attributes}
    resource["scopeLogs"] = [{"logRecords": records}]
    return {"resourceLogs": [resource]}


def _write_otel(home, name, records):
    directory = home / "otel"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / name).write_text(json.dumps(_envelope(records)) + "\n")


def _write_transcript(source, ts):
    stamp = dt.datetime.fromtimestamp(ts, dt.UTC).isoformat().replace("+00:00", "Z")
    user_stamp = dt.datetime.fromtimestamp(ts - 1, dt.UTC).isoformat().replace("+00:00", "Z")
    path = source / "project" / "session-1.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    records = [
        {
            "type": "user",
            "sessionId": "session-1",
            "promptId": "prompt-1",
            "timestamp": user_stamp,
            "message": {"role": "user", "content": "work"},
        },
        {
            "type": "assistant",
            "sessionId": "session-1",
            "requestId": "req_same",
            "promptId": "prompt-1",
            "timestamp": stamp,
            "message": {
                "id": "message-transcript",
                "model": "claude-sonnet-5-20260701",
                "usage": {
                    "input_tokens": 11,
                    "output_tokens": 13,
                    "cache_read_input_tokens": 17,
                    "cache_creation_input_tokens": 42,
                    "cache_creation": {
                        "ephemeral_5m_input_tokens": 19,
                        "ephemeral_1h_input_tokens": 23,
                    },
                },
                "speed": "normal",
                "stop_reason": "end_turn",
                "content": [],
            },
        },
    ]
    path.write_text("\n".join(json.dumps(row) for row in records) + "\n")


def _add_tool_call_to_transcript(source, permission_ts):
    path = source / "project" / "session-1.jsonl"
    records = [json.loads(line) for line in path.read_text().splitlines()]
    records.insert(
        1,
        {
            "type": "permission-mode",
            "sessionId": "session-1",
            "timestamp": dt.datetime.fromtimestamp(
                permission_ts, dt.UTC
            ).isoformat().replace("+00:00", "Z"),
            "mode": "auto",
        },
    )
    records[-1]["message"]["content"] = [
        {
            "type": "tool_use",
            "id": "toolu_01TzHbfjUwcRx2pTroxjbfjn",
            "name": "Bash",
            "input": {"command": "true"},
        }
    ]
    path.write_text("\n".join(json.dumps(row) for row in records) + "\n")


@pytest.fixture()
def env(tmp_path, monkeypatch):
    home = tmp_path / "home"
    source = tmp_path / "source"
    source.mkdir()
    monkeypatch.setenv("METSUKE_HOME", str(home))
    monkeypatch.setenv("METSUKE_SOURCE", str(source))
    return home, source


def test_otlp_expansion_filter_and_dedup(env):
    home, source = env
    now = 1_784_250_000.0
    records = [
        _record("api_request", now, "req_same", sequence=1),
        _record("api_error", now + 1, "req_error", sequence=2),
        _record("user_prompt", now + 2, None, sequence=3),
    ]
    _write_otel(home, "events.json", records)
    _write_otel(home, "rotated.json", records)
    stats = archiver.run(source)
    assert stats.segments == 2
    entries = [row for row in archiver.manifest_entries() if row["kind"] == "otel"]
    assert len(entries) == 2 and all(row["path"].startswith("__otel__/") for row in entries)
    conn = ledger.connect()
    ingest.run(conn)
    events = list(conn.execute("SELECT * FROM otel_event ORDER BY kind"))
    assert len(events) == 2 and {row["kind"] for row in events} == {"api_request", "api_error"}
    request = next(row for row in events if row["kind"] == "api_request")
    assert request["input_tok"] == 100 and request["output_tok"] == 200
    assert request["cost_usd_sdk"] == 0.123 and request["query_source"] == "away_summary"
    assert "resourceLogs" not in request["raw_json"]
    assert json.loads(request["raw_json"])["attributes"]["session.id"] == "session-1"
    conn.close()


def test_observed_tool_decision_is_derived_joinable_idempotent_and_cost_neutral(env):
    home, source = env
    decision_envelope = json.loads(TOOL_DECISION_FIXTURE.read_text())
    decision_record = decision_envelope["resourceLogs"][0]["scopeLogs"][0]["logRecords"][0]
    decision_ts = int(decision_record["timeUnixNano"]) / 1e9
    _write_transcript(source, decision_ts - 1)
    _add_tool_call_to_transcript(source, decision_ts - 2)
    archiver.run(source)
    conn = ledger.connect()
    ingest.run(conn)
    cost_before = conn.execute("SELECT SUM(cost_usd) FROM v_daily").fetchone()[0]

    directory = home / "otel"
    directory.mkdir(parents=True, exist_ok=True)
    for name in ("decision.json", "decision-copy.json"):
        (directory / name).write_text(json.dumps(decision_envelope) + "\n")
    archiver.run(source)
    ingest.run(conn)
    ingest.run(conn)

    event = conn.execute(
        "SELECT * FROM otel_event WHERE kind='tool_decision'"
    ).fetchone()
    assert event["dedup_key"] == "toolu_01TzHbfjUwcRx2pTroxjbfjn"
    assert event["input_tok"] is None and event["cost_usd_sdk"] is None
    safe = json.loads(event["raw_json"])["attributes"]
    assert safe["decision"] == "accept" and safe["source"] == "config"
    assert "terminal.type" not in safe and "event.timestamp" not in safe

    row = conn.execute(
        """SELECT td.*,tc.request_id,tc.name
           FROM tool_decision td
           JOIN tool_call tc USING(tool_use_id)"""
    ).fetchone()
    assert row["tool_use_id"] == "toolu_01TzHbfjUwcRx2pTroxjbfjn"
    assert row["session_id"] == "session-1" and row["prompt_id"] == "prompt-1"
    assert row["tool_name"] == "Bash" and row["name"] == "Bash"
    assert row["decision"] == "accept" and row["source"] == "config"
    assert row["tool_source"] == "builtin" and row["request_id"] == "req_same"
    daily = conn.execute("SELECT * FROM v_tool_decision_daily").fetchone()
    assert daily["day_utc"] == dt.datetime.fromtimestamp(
        decision_ts, dt.UTC
    ).date().isoformat()
    assert daily["permission_mode"] == "auto"
    assert daily["decision"] == "accept" and daily["source"] == "config"
    assert daily["n_decisions"] == 1
    assert conn.execute("SELECT COUNT(*) FROM tool_decision").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM otel_event").fetchone()[0] == 1
    assert conn.execute("SELECT SUM(cost_usd) FROM v_daily").fetchone()[0] == pytest.approx(
        cost_before
    )

    expected = tuple(row)
    conn.close()
    ingest.rebuild()
    rebuilt = ledger.connect_readonly()
    rebuilt_row = rebuilt.execute(
        """SELECT td.*,tc.request_id,tc.name
           FROM tool_decision td
           JOIN tool_call tc USING(tool_use_id)"""
    ).fetchone()
    assert tuple(rebuilt_row) == expected
    rebuilt.close()


def test_permission_mode_changed_derives_complete_event_and_skips_missing_attributes(env):
    home, source = env
    now = 1_784_250_000.0
    complete = _record("permission_mode_changed", now, None, sequence=50)
    complete["attributes"].extend(
        [
            _attr("from_mode", "default"),
            _attr("to_mode", "auto"),
            _attr("trigger", "auto_opt_in"),
        ]
    )
    missing_derive_attributes = _record(
        "permission_mode_changed", now + 1, None, sequence=51
    )
    missing_identity = _record(
        "permission_mode_changed", now + 2, None, session_id="", sequence=52
    )
    missing_from_mode = _record(
        "permission_mode_changed", now + 3, None, sequence=53
    )
    missing_from_mode["attributes"].extend(
        [
            _attr("to_mode", "auto"),
            _attr("trigger", "auto_gate_denied"),
        ]
    )
    missing_trigger = _record(
        "permission_mode_changed", now + 4, None, sequence=54
    )
    missing_trigger["attributes"].extend(
        [
            _attr("from_mode", "auto"),
            _attr("to_mode", "default"),
        ]
    )
    _write_otel(
        home,
        "permission-mode.json",
        [
            complete,
            missing_derive_attributes,
            missing_identity,
            missing_from_mode,
            missing_trigger,
        ],
    )
    archiver.run(source)
    conn = ledger.connect()
    stats = ingest.run(conn)

    events = list(
        conn.execute(
            """SELECT dedup_key FROM otel_event
               WHERE kind='permission_mode_changed' ORDER BY ts"""
        )
    )
    assert [row["dedup_key"] for row in events] == [
        "session-1:50:permission_mode_changed",
        "session-1:51:permission_mode_changed",
        "session-1:53:permission_mode_changed",
        "session-1:54:permission_mode_changed",
    ]
    modes = list(conn.execute("SELECT * FROM permission_mode_event ORDER BY ts"))
    mode = modes[0]
    assert mode["session_id"] == "session-1" and mode["ts"] == now
    assert mode["mode"] == "auto" and mode["from_mode"] == "default"
    assert mode["change_trigger"] == "auto_opt_in"
    assert mode["ts_source"] == "observed" and mode["src"] == "otel"
    assert mode["raw_path"] is None
    assert modes[1]["mode"] == "auto"
    assert modes[1]["from_mode"] is None
    assert modes[1]["change_trigger"] == "auto_gate_denied"
    assert modes[2]["mode"] == "default"
    assert modes[2]["from_mode"] == "auto"
    assert modes[2]["change_trigger"] is None
    assert stats.quarantined == 0
    assert conn.execute("SELECT COUNT(*) FROM quarantine").fetchone()[0] == 0

    ingest.run(conn)
    assert conn.execute("SELECT COUNT(*) FROM permission_mode_event").fetchone()[0] == 3
    conn.close()


def test_resource_attributes_are_merged_and_identity_is_not_persisted(env):
    home, source = env
    now = 1_784_250_000.0
    record = _record("api_request", now, "req-resource")
    record["attributes"] = [
        item for item in record["attributes"] if item["key"] != "session.id"
    ]
    envelope = _envelope(
        [record],
        [_attr("session.id", "resource-session"), _attr("user.email", "private@example.com")],
    )
    directory = home / "otel"
    directory.mkdir(parents=True)
    (directory / "resource.json").write_text(json.dumps(envelope) + "\n")
    archiver.run(source)
    conn = ledger.connect()
    ingest.run(conn)
    event = conn.execute("SELECT * FROM otel_event WHERE request_id='req-resource'").fetchone()
    assert event["session_id"] == "resource-session"
    assert "private@example.com" not in event["raw_json"]
    conn.close()


def test_otel_event_without_dedup_identity_is_quarantined(env):
    home, source = env
    record = _record("api_error", 1_784_250_000.0, None, session_id="")
    record["attributes"] = [
        item
        for item in record["attributes"]
        if item["key"] not in {"session.id", "event.sequence"}
    ]
    _write_otel(home, "missing-identity.json", [record])
    archiver.run(source)
    conn = ledger.connect()
    ingest.run(conn)
    assert conn.execute("SELECT COUNT(*) FROM otel_event").fetchone()[0] == 0
    reason = conn.execute("SELECT reason FROM quarantine").fetchone()[0]
    assert "missing request_id or session/sequence identity" in reason
    conn.close()


def _ordered_result(base, monkeypatch, order):
    home = base / "home"
    source = base / "source"
    source.mkdir(parents=True)
    monkeypatch.setenv("METSUKE_HOME", str(home))
    monkeypatch.setenv("METSUKE_SOURCE", str(source))
    now = 1_784_250_000.0
    if order == "transcript_first":
        _write_transcript(source, now)
        archiver.run(source)
        conn = ledger.connect()
        ingest.run(conn)
        _write_otel(home, "events.json", [_record("api_request", now + 2, "req_same")])
        archiver.run(source)
        ingest.run(conn)
    else:
        _write_otel(home, "events.json", [_record("api_request", now + 2, "req_same")])
        archiver.run(source)
        conn = ledger.connect()
        ingest.run(conn)
        _write_transcript(source, now)
        archiver.run(source)
        ingest.run(conn)
    row = conn.execute("SELECT * FROM request WHERE request_id='req_same'").fetchone()
    result = tuple(row)
    assert row["source"] == "transcript"
    assert (row["input_tok"], row["output_tok"], row["cache_read_tok"]) == (11, 13, 17)
    assert (row["cache_w5m_tok"], row["cache_w1h_tok"]) == (19, 23)
    assert row["cache_wunknown_tok"] == 0
    assert row["query_source"] == "away_summary" and row["effort"] == "high"
    assert row["cost_usd_sdk"] == 0.123
    assert row["api_duration_ms"] == 42.5 and row["end_ts"] == now
    cost = conn.execute("SELECT SUM(cost_usd) FROM v_daily").fetchone()[0]
    one = conn.execute(
        """SELECT cost_usd,cost_lo_usd,cost_hi_usd
           FROM v_request_cost WHERE request_id='req_same'"""
    ).fetchone()
    assert cost == pytest.approx(one["cost_usd"])
    assert one["cost_lo_usd"] == pytest.approx(one["cost_usd"])
    assert one["cost_hi_usd"] == pytest.approx(one["cost_usd"])
    expected = tuple(row)
    conn.close()
    ingest.rebuild()
    rebuilt = ledger.connect_readonly()
    rebuilt_row = rebuilt.execute(
        "SELECT * FROM request WHERE request_id='req_same'"
    ).fetchone()
    assert tuple(rebuilt_row) == expected and rebuilt_row["api_duration_ms"] == 42.5
    rebuilt.close()
    return result


def test_rule7_order_independent_convergence(tmp_path, monkeypatch):
    first = _ordered_result(tmp_path / "a", monkeypatch, "transcript_first")
    second = _ordered_result(tmp_path / "b", monkeypatch, "otel_first")
    assert first == second


def test_otel_only_billing_background_and_health(env):
    home, source = env
    conn = ledger.connect()
    assert conn.execute("SELECT status FROM v_health WHERE check_name='otel_freshness'").fetchone()[0] == "skip"
    conn.close()
    now = time.time()
    _write_otel(home, "events.json", [_record("api_request", now, "req_background")])
    archiver.run(source)
    conn = ledger.connect()
    ingest.run(conn)
    request = conn.execute("SELECT * FROM request WHERE request_id='req_background'").fetchone()
    assert request["source"] == "otel" and request["cache_w5m_tok"] == 0
    assert request["end_ts"] == now and request["api_duration_ms"] == 42.5
    assert request["cache_w1h_tok"] == 0
    assert request["cache_wunknown_tok"] == 400
    cost = conn.execute(
        """SELECT token_cost_usd,cache_write_usd,unknown_ttl_lo_usd,
                  unknown_ttl_hi_usd,cost_usd,cost_lo_usd,cost_hi_usd
           FROM v_request_cost WHERE request_id='req_background'"""
    ).fetchone()
    confirmed = (100 * 2 + 300 * 2 * 0.1 + 200 * 10) / 1_000_000
    unknown_lo = 400 * 2 * 1.25 / 1_000_000
    unknown_hi = 400 * 2 * 2.0 / 1_000_000
    assert cost["token_cost_usd"] == pytest.approx(confirmed)
    assert cost["cache_write_usd"] == 0
    assert cost["unknown_ttl_lo_usd"] == pytest.approx(unknown_lo)
    assert cost["unknown_ttl_hi_usd"] == pytest.approx(unknown_hi)
    assert cost["cost_usd"] == pytest.approx(confirmed)
    assert cost["cost_lo_usd"] == pytest.approx(confirmed + unknown_lo)
    assert cost["cost_hi_usd"] == pytest.approx(confirmed + unknown_hi)
    daily = conn.execute(
        """SELECT cost_usd,cost_lo_usd,cost_hi_usd,cache_creation_tok,
                  cache_creation_unknown_ttl_tok FROM v_daily"""
    ).fetchone()
    assert tuple(daily) == pytest.approx(
        (confirmed, confirmed + unknown_lo, confirmed + unknown_hi, 0, 400)
    )
    background = conn.execute("SELECT * FROM v_background").fetchone()
    assert background["query_source"] == "away_summary" and background["n"] == 1
    assert conn.execute("SELECT status FROM v_health WHERE check_name='otel_freshness'").fetchone()[0] == "ok"
    ttl_health = conn.execute(
        """SELECT status,value,detail FROM v_health
           WHERE check_name='otel_unknown_cache_ttl'"""
    ).fetchone()
    assert ttl_health["status"] == "warn" and ttl_health["value"] == "1"
    assert "400 tokens" in ttl_health["detail"]
    # Existing ledgers converge without waiting for a full rebuild.
    conn.execute(
        """UPDATE request SET cache_w1h_tok=400,cache_wunknown_tok=0
           WHERE request_id='req_background'"""
    )
    ingest.run(conn)
    assert tuple(conn.execute(
        """SELECT cache_w5m_tok,cache_w1h_tok,cache_wunknown_tok
           FROM request WHERE request_id='req_background'"""
    ).fetchone()) == (0, 0, 400)
    conn.close()


def test_otel_only_web_search_adds_one_direct_search_charge(env):
    home, source = env
    now = time.time()
    record = _record("api_request", now, "req-search")
    for attribute in record["attributes"]:
        if attribute["key"] == "query_source":
            attribute["value"]["stringValue"] = "web_search_tool"
    _write_otel(home, "web-search.json", [record])
    archiver.run(source)
    conn = ledger.connect()
    ingest.run(conn)
    request = conn.execute(
        "SELECT server_tool_use FROM request WHERE request_id='req-search'"
    ).fetchone()
    assert json.loads(request["server_tool_use"]) == {"web_search_requests": 1}
    cost = conn.execute(
        """SELECT token_cost_usd,server_tool_usd,cost_usd
           FROM v_request_cost WHERE request_id='req-search'"""
    ).fetchone()
    assert cost["server_tool_usd"] == pytest.approx(0.01)
    assert cost["cost_usd"] == pytest.approx(cost["token_cost_usd"] + 0.01)
    conn.close()


def test_otel_web_search_fills_missing_transcript_server_usage(env):
    home, source = env
    now = time.time()
    _write_transcript(source, now)
    record = _record("api_request", now + 1, "req_same")
    for attribute in record["attributes"]:
        if attribute["key"] == "query_source":
            attribute["value"]["stringValue"] = "web_search_tool"
    _write_otel(home, "matched-web-search.json", [record])
    archiver.run(source)
    conn = ledger.connect()
    ingest.run(conn)
    request = conn.execute(
        "SELECT source,server_tool_use FROM request WHERE request_id='req_same'"
    ).fetchone()
    assert request["source"] == "transcript"
    assert json.loads(request["server_tool_use"]) == {"web_search_requests": 1}
    assert conn.execute(
        "SELECT server_tool_usd FROM v_request_cost WHERE request_id='req_same'"
    ).fetchone()[0] == pytest.approx(0.01)
    conn.close()


def test_otel_request_migration_idempotent(tmp_path, monkeypatch):
    monkeypatch.setenv("METSUKE_HOME", str(tmp_path))
    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    old.execute(
        """CREATE TABLE request (
        request_id TEXT PRIMARY KEY,message_id TEXT,session_id TEXT,agent_id TEXT,lineage_id TEXT,
        prompt_id TEXT,ts REAL,model TEXT,input_tok INTEGER,output_tok INTEGER,cache_read_tok INTEGER,
        cache_w5m_tok INTEGER,cache_w1h_tok INTEGER,server_tool_use TEXT,service_tier TEXT,speed TEXT,
        geo TEXT,stop_reason TEXT,is_synthetic INTEGER,is_interrupted INTEGER,on_main_path INTEGER,
        source TEXT,parser_version INTEGER,raw_path TEXT)"""
    )
    old.commit()
    old.close()
    conn = ledger.connect(path)
    columns = {row[1] for row in conn.execute("PRAGMA table_info(request)")}
    assert {"query_source", "effort", "cost_usd_sdk", "cache_wunknown_tok"} <= columns
    conn.close()
    again = ledger.connect(path)
    assert {row[1] for row in again.execute("PRAGMA table_info(request)")} == columns
    again.close()


def test_permission_mode_event_migration_idempotent(tmp_path, monkeypatch):
    monkeypatch.setenv("METSUKE_HOME", str(tmp_path))
    path = tmp_path / "old-permission.db"
    old = sqlite3.connect(path)
    old.execute(
        """CREATE TABLE permission_mode_event (
        session_id TEXT NOT NULL,ts REAL NOT NULL,mode TEXT NOT NULL,raw_path TEXT,
        ts_source TEXT NOT NULL DEFAULT 'observed',
        PRIMARY KEY(session_id,ts,mode))"""
    )
    old.execute(
        """INSERT INTO permission_mode_event
           (session_id,ts,mode,raw_path,ts_source)
           VALUES ('session-old',1,'default','old.jsonl','adjacent')"""
    )
    old.commit()
    old.close()

    conn = ledger.connect(path)
    columns = {
        row[1] for row in conn.execute("PRAGMA table_info(permission_mode_event)")
    }
    assert {"src", "from_mode", "change_trigger"} <= columns
    migrated = conn.execute(
        """SELECT src,from_mode,change_trigger
           FROM permission_mode_event WHERE session_id='session-old'"""
    ).fetchone()
    assert tuple(migrated) == ("transcript", None, None)
    conn.close()

    again = ledger.connect(path)
    assert {
        row[1] for row in again.execute("PRAGMA table_info(permission_mode_event)")
    } == columns
    again.close()


def test_collector_config_is_logs_only_and_privacy_filtered():
    source = (ROOT / "otel/otelcol.yaml").read_text()
    assert 'attributes["event.name"]' in source
    for event_name in (
        "api_request",
        "api_error",
        "tool_decision",
        "permission_mode_changed",
    ):
        assert event_name in source
    assert "user_prompt" not in source and "tool_result" not in source
    assert "metrics:" not in source.split("pipelines:", 1)[1]
    assert "127.0.0.1:__OTEL_PORT__" in source and "max_megabytes: 64" in source
    assert "attributes/metsuke_privacy" in source and "resource/metsuke_privacy" in source
    assert "user.email" in source and "user.account_uuid" in source
    for private_attribute in ("tool_parameters", "tool_input", "prompt", "response"):
        assert private_attribute in source


def test_otel_installer_enables_required_log_export_settings():
    source = (ROOT / "scripts/install-otel-env.sh").read_text()
    for expected in (
        '"CLAUDE_CODE_ENABLE_TELEMETRY": "1"',
        '"OTEL_LOGS_EXPORTER": "otlp"',
        '"OTEL_EXPORTER_OTLP_PROTOCOL": "grpc"',
        '"OTEL_METRICS_EXPORTER": "none"',
    ):
        assert expected in source
    assert 'f"http://localhost:{port}"' in source


def test_malformed_otel_quarantine_redacts_secret(env):
    home, source = env
    secret = "sk-proj-" + "o" * 32
    record = {"attributes": [_attr("event.name", "api_request"), _attr("error", secret)]}
    _write_otel(home, "bad.json", [record])
    archiver.run(source)
    conn = ledger.connect()
    ingest.run(conn)
    raw = conn.execute("SELECT raw FROM quarantine").fetchone()[0]
    assert secret not in raw and "[REDACTED" in raw
    conn.close()
