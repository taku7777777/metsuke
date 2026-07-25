import json
import urllib.parse
from pathlib import Path

import pytest

from metsuke import archiver, ingest, ledger, official_cost


class _Response:
    def __init__(self, payload):
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self):
        return json.dumps(self.payload).encode()


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("METSUKE_HOME", str(tmp_path))
    monkeypatch.setenv("ANTHROPIC_ADMIN_KEY", "test-admin-key")
    return tmp_path


def _payload():
    return {
        "data": [
            {
                "starting_at": "2026-07-20T00:00:00Z",
                "ending_at": "2026-07-21T00:00:00Z",
                "results": [
                    {
                        "amount": "123.45",
                        "currency": "USD",
                        "cost_type": "tokens",
                        "description": "Claude Sonnet input",
                        "workspace_id": "wrkspc_test",
                        "model": "claude-sonnet-5-20260701",
                        "token_type": "uncached_input_tokens",
                        "context_window": "0-200k",
                        "inference_geo": "global",
                        "service_tier": "standard",
                    },
                    {
                        "amount": "2.00",
                        "currency": "USD",
                        "cost_type": "web_search",
                        "description": "Web Search Usage",
                        "workspace_id": "wrkspc_test",
                        "model": None,
                        "token_type": None,
                        "inference_geo": None,
                        "service_tier": None,
                    },
                    {
                        "amount": "9.00",
                        "currency": "USD",
                        "cost_type": "code_execution",
                        "description": "Code Execution Usage",
                        "workspace_id": "wrkspc_test",
                        "model": None,
                        "token_type": None,
                        "inference_geo": None,
                        "service_tier": None,
                    },
                ],
            }
        ],
        "has_more": False,
        "next_page": None,
    }


def _write_snapshot(payload, observed_at=1.0):
    return official_cost._write_snapshot(payload, observed_at, {})


def _poisoned_payload(**changes):
    payload = _payload()
    normal = payload["data"][0]["results"][0]
    poisoned = dict(normal)
    poisoned.update(changes)
    payload["data"][0]["results"] = [normal, poisoned]
    return payload


def _assistant_record(index):
    return {
        "uuid": f"u{index}",
        "sessionId": "sess-cost-regression",
        "timestamp": f"2026-07-20T00:00:0{index}.000Z",
        "version": "2.0.14",
        "type": "assistant",
        "requestId": f"req-{index}",
        "message": {
            "id": f"msg-{index}",
            "model": "claude-sonnet-4-20250514",
            "usage": {
                "input_tokens": 10,
                "output_tokens": 2,
                "cache_read_input_tokens": 0,
                "cache_creation_input_tokens": 0,
            },
            "stop_reason": "end_turn",
            "content": [],
        },
    }


def test_sync_persists_rebuildable_snapshot_and_ingests_cents(env):
    seen = {}

    def opener(request, timeout):
        seen["url"] = request.full_url
        assert timeout == 30
        assert request.headers["X-api-key"] == "test-admin-key"
        return _Response(_payload())

    result = official_cost.sync(
        "2026-07-20", "2026-07-21", "wrkspc_test", opener=opener
    )
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(seen["url"]).query)
    assert query["workspace_ids[]"] == ["wrkspc_test"]
    assert query["group_by[]"] == ["workspace_id", "description"]
    assert result["rows"] == 3

    conn = ledger.connect()
    assert official_cost.ingest(conn) == 3
    conn.commit()
    costs = {
        row["cost_type"]: row["amount_usd"]
        for row in conn.execute("SELECT * FROM v_official_cost_daily")
    }
    assert costs == {
        "tokens": pytest.approx(1.2345),
        "web_search": pytest.approx(0.02),
        "code_execution": pytest.approx(0.09),
    }
    reconciliation = conn.execute("SELECT * FROM v_cost_reconciliation_daily").fetchone()
    assert reconciliation["unexplained_residual_usd"] == pytest.approx(1.2545)
    assert reconciliation["official_code_execution_usd"] == pytest.approx(0.09)
    conn.close()


def test_sync_requires_admin_key_and_workspace(tmp_path, monkeypatch):
    monkeypatch.setenv("METSUKE_HOME", str(tmp_path))
    monkeypatch.delenv("ANTHROPIC_ADMIN_KEY", raising=False)
    with pytest.raises(ValueError, match="workspace"):
        official_cost.sync("2026-07-20", "2026-07-21")
    with pytest.raises(ValueError, match="ANTHROPIC_ADMIN_KEY"):
        official_cost.sync("2026-07-20", "2026-07-21", "wrkspc_test")


def test_ingest_quarantines_unknown_cost_type_and_keeps_valid_row(env):
    _write_snapshot(_poisoned_payload(cost_type="future_cost"))

    conn = ledger.connect()
    assert official_cost.ingest(conn) == 1
    assert conn.execute("SELECT COUNT(*) FROM official_cost_daily").fetchone()[0] == 1
    quarantined = conn.execute("SELECT * FROM quarantine").fetchone()
    assert quarantined["src"].endswith(".json")
    assert "unknown Cost API cost_type" in quarantined["reason"]
    assert '"cost_type":"future_cost"' in quarantined["raw"]
    conn.close()


def test_ingest_quarantines_non_usd_currency_and_keeps_valid_row(env):
    _write_snapshot(_poisoned_payload(currency="EUR"))

    conn = ledger.connect()
    assert official_cost.ingest(conn) == 1
    assert conn.execute("SELECT COUNT(*) FROM official_cost_daily").fetchone()[0] == 1
    quarantined = conn.execute("SELECT * FROM quarantine").fetchone()
    assert "unsupported Cost API currency" in quarantined["reason"]
    assert '"currency":"EUR"' in quarantined["raw"]
    conn.close()


def test_ingest_does_not_duplicate_quarantine_on_snapshot_replay(env):
    _write_snapshot(_poisoned_payload(cost_type="future_cost"))

    conn = ledger.connect()
    for _ in range(3):
        assert official_cost.ingest(conn) == 1
    assert conn.execute("SELECT COUNT(*) FROM quarantine").fetchone()[0] == 1
    conn.close()


def test_ingest_keeps_distinct_poisoned_rows_in_quarantine(env):
    payload = _payload()
    normal = payload["data"][0]["results"][0]
    unknown_type = dict(normal, cost_type="future_cost")
    non_usd = dict(normal, currency="EUR")
    payload["data"][0]["results"] = [unknown_type, non_usd]
    _write_snapshot(payload)

    conn = ledger.connect()
    assert official_cost.ingest(conn) == 0
    assert conn.execute("SELECT COUNT(*) FROM quarantine").fetchone()[0] == 2
    reasons = {
        row["reason"] for row in conn.execute("SELECT reason FROM quarantine")
    }
    assert any("unknown Cost API cost_type" in reason for reason in reasons)
    assert any("unsupported Cost API currency" in reason for reason in reasons)
    conn.close()


def test_ingest_quarantines_broken_snapshot_and_continues_other_files(env):
    good = _write_snapshot(_payload())
    broken = good.parent / "broken.json"
    broken.write_text('{"schema":1,"payload":')

    conn = ledger.connect()
    assert official_cost.ingest(conn) == 3
    assert conn.execute("SELECT COUNT(*) FROM official_cost_daily").fetchone()[0] == 3
    quarantined = conn.execute("SELECT * FROM quarantine").fetchone()
    assert quarantined["src"] == "broken.json"
    assert "JSONDecodeError" in quarantined["reason"]
    assert json.loads(quarantined["raw"]) == '{"schema":1,"payload":'
    conn.close()


def test_ingest_quarantines_unreadable_snapshot_and_continues_other_files(
    env, monkeypatch
):
    good = _write_snapshot(_payload())
    unreadable = good.parent / "unreadable.json"
    unreadable.write_text("{}")
    original_read_text = Path.read_text

    def read_text(path, *args, **kwargs):
        if path == unreadable:
            raise OSError("snapshot read failed")
        return original_read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_text)
    conn = ledger.connect()
    assert official_cost.ingest(conn) == 3
    assert conn.execute("SELECT COUNT(*) FROM official_cost_daily").fetchone()[0] == 3
    quarantined = conn.execute("SELECT * FROM quarantine").fetchone()
    assert quarantined["src"] == "unreadable.json"
    assert "snapshot read failed" in quarantined["reason"]
    assert json.loads(quarantined["raw"]) == ""
    conn.close()


def test_ingest_quarantines_invalid_utf8_snapshot_and_continues_other_files(env):
    good = _write_snapshot(_payload())
    invalid_utf8 = good.parent / "invalid-utf8.json"
    invalid_utf8.write_bytes(b"\xff\xfe not json")

    conn = ledger.connect()
    assert official_cost.ingest(conn) == 3
    assert conn.execute("SELECT COUNT(*) FROM official_cost_daily").fetchone()[0] == 3
    quarantined = conn.execute("SELECT * FROM quarantine").fetchone()
    assert quarantined["src"] == "invalid-utf8.json"
    assert "UnicodeDecodeError" in quarantined["reason"]
    assert json.loads(quarantined["raw"]) == ""
    conn.close()


@pytest.mark.parametrize(
    ("results", "reason"),
    [
        ("not-a-list", "bucket results must be a list"),
        ([42], "result must be an object"),
        ([{"cost_type": "tokens", "currency": "USD", "amount": "not-a-number"}],
         "could not convert string to float"),
    ],
)
def test_ingest_quarantines_malformed_cost_results(env, results, reason):
    payload = _payload()
    payload["data"][0]["results"] = results
    _write_snapshot(payload)

    conn = ledger.connect()
    assert official_cost.ingest(conn) == 0
    quarantined = conn.execute("SELECT * FROM quarantine").fetchone()
    assert reason in quarantined["reason"]
    assert quarantined["raw"]
    conn.close()


def test_ingest_run_poisoned_cost_snapshot_does_not_block_transcript_cursor(env):
    source = env / "projects"
    transcript = source / "project" / "session.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_text(json.dumps(_assistant_record(1)) + "\n")
    archiver.run(source)

    conn = ledger.connect()
    ingest.run(conn)
    assert conn.execute("SELECT COUNT(*) FROM request").fetchone()[0] == 1
    first_cursor = int(
        conn.execute("SELECT value FROM meta WHERE key='manifest_pos'").fetchone()[0]
    )
    conn.close()

    with transcript.open("a") as stream:
        stream.write(json.dumps(_assistant_record(2)) + "\n")
    archiver.run(source)
    _write_snapshot(_poisoned_payload(cost_type="future_cost"))

    conn = ledger.connect()
    ingest.run(conn)
    assert conn.execute("SELECT COUNT(*) FROM request").fetchone()[0] == 2
    second_cursor = int(
        conn.execute("SELECT value FROM meta WHERE key='manifest_pos'").fetchone()[0]
    )
    assert second_cursor > first_cursor
    conn.close()


def test_official_cost_quarantine_surfaces_in_health(env):
    _write_snapshot(_poisoned_payload(currency="EUR"))

    conn = ledger.connect()
    official_cost.ingest(conn)
    health = conn.execute(
        "SELECT status,value FROM v_health WHERE check_name='quarantine_7d'"
    ).fetchone()
    assert health["status"] == "fail"
    assert int(health["value"]) >= 1
    conn.close()
