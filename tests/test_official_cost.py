import json
import urllib.parse
from pathlib import Path

import pytest

from metsuke import archiver, cli, ingest, ledger, official_cost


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


def _write_snapshot(payload, observed_at=1.0, workspace_id="wrkspc_test"):
    return official_cost._write_snapshot(
        payload,
        observed_at,
        {
            "starting_at": "2026-07-20T00:00:00Z",
            "ending_at": "2026-07-21T00:00:00Z",
            "workspace_id": workspace_id,
        },
    )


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
    assert "workspace_ids[]" not in query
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


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("wrkspc_test", "wrkspc_test"),
        ("default", ""),
    ],
)
def test_workspace_accepts_workspace_ids_and_default(env, value, expected):
    assert official_cost._workspace(value) == expected


@pytest.mark.parametrize("value", ["workspace_test", "Default", ""])
def test_workspace_rejects_other_values(env, monkeypatch, value):
    monkeypatch.delenv("METSUKE_ANTHROPIC_WORKSPACE_ID", raising=False)
    with pytest.raises(ValueError, match=r"wrkspc_.*default|workspace is required"):
        official_cost._workspace(value)


def test_ingest_filters_to_snapshot_scope_but_keeps_full_snapshot(env):
    payload = _payload()
    other = dict(
        payload["data"][0]["results"][0],
        workspace_id="wrkspc_other",
        description="Other workspace",
        amount="999.00",
    )
    payload["data"][0]["results"].append(other)
    snapshot = _write_snapshot(payload)

    envelope = json.loads(snapshot.read_text())
    assert len(envelope["payload"]["data"][0]["results"]) == 4
    assert any(
        row["workspace_id"] == "wrkspc_other"
        for row in envelope["payload"]["data"][0]["results"]
    )

    conn = ledger.connect()
    assert official_cost.ingest(conn) == 3
    assert {
        row["workspace_id"]
        for row in conn.execute("SELECT workspace_id FROM official_cost_daily")
    } == {"wrkspc_test"}
    assert conn.execute(
        "SELECT value FROM meta WHERE key='official_cost_workspace_id'"
    ).fetchone()[0] == "wrkspc_test"
    conn.close()


def test_default_workspace_null_rows_scope_delete_and_replay_are_idempotent(env):
    payload = _payload()
    for row in payload["data"][0]["results"]:
        row["workspace_id"] = None
    _write_snapshot(payload, observed_at=1.0, workspace_id="")
    newer = json.loads(json.dumps(payload))
    newer["data"][0]["results"][0]["amount"] = "200.00"
    _write_snapshot(newer, observed_at=2.0, workspace_id="")

    conn = ledger.connect()
    assert official_cost.ingest(conn) == 6
    assert official_cost.ingest(conn) == 6
    rows = conn.execute(
        "SELECT workspace_id,cost_type,amount_usd FROM official_cost_daily"
    ).fetchall()
    assert len(rows) == 3
    assert {row["workspace_id"] for row in rows} == {""}
    assert conn.execute(
        "SELECT value FROM meta WHERE key='official_cost_workspace_id'"
    ).fetchone()[0] == ""
    assert conn.execute(
        "SELECT value FROM meta WHERE key='official_cost_snapshot_result_rows'"
    ).fetchone()[0] == "3"
    assert next(row for row in rows if row["cost_type"] == "tokens")[
        "amount_usd"
    ] == pytest.approx(2.0)
    conn.close()


def test_cost_sync_cli_accepts_default_workspace(env, monkeypatch, capsys):
    payload = _payload()
    for row in payload["data"][0]["results"]:
        row["workspace_id"] = None
    monkeypatch.setattr(official_cost, "_fetch_page", lambda *_args, **_kwargs: payload)

    assert cli.main(
        [
            "cost",
            "sync",
            "--from",
            "2026-07-20",
            "--to",
            "2026-07-21",
            "--workspace",
            "default",
            "--json",
        ]
    ) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["workspace_id"] == ""
    conn = ledger.connect()
    assert conn.execute(
        "SELECT DISTINCT workspace_id FROM official_cost_daily"
    ).fetchone()[0] == ""
    conn.close()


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
        ([{
            "workspace_id": "wrkspc_test",
            "cost_type": "tokens",
            "currency": "USD",
            "amount": "not-a-number",
        }],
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


def test_official_cost_wrong_configured_workspace_fails_health(env):
    payload = _payload()
    payload["data"][0]["results"].extend(
        [
            dict(
                payload["data"][0]["results"][0],
                workspace_id="wrkspc_other",
                description="Other workspace",
            ),
            dict(
                payload["data"][0]["results"][0],
                workspace_id=None,
                description="Default workspace",
            ),
        ]
    )
    _write_snapshot(payload, workspace_id="wrkspc_typo")

    conn = ledger.connect()
    assert official_cost.ingest(conn) == 0
    assert conn.execute("SELECT COUNT(*) FROM official_cost_daily").fetchone()[0] == 0

    health = conn.execute(
        """SELECT status,value,detail FROM v_health
           WHERE check_name='official_cost_workspace'"""
    ).fetchone()
    assert health["status"] == "fail"
    assert health["value"] == "0/5"
    assert "configured workspace: wrkspc_typo" in health["detail"]
    assert "wrkspc_test" in health["detail"]
    assert "wrkspc_other" in health["detail"]
    assert "default" in health["detail"]
    conn.close()


def test_official_cost_empty_snapshot_skips_workspace_health(env):
    payload = _payload()
    payload["data"][0]["results"] = []
    _write_snapshot(payload)

    conn = ledger.connect()
    assert official_cost.ingest(conn) == 0
    health = conn.execute(
        """SELECT status,value,detail FROM v_health
           WHERE check_name='official_cost_workspace'"""
    ).fetchone()
    assert health["status"] == "skip"
    assert health["value"] == "0/0"
    assert health["detail"] == (
        "configured workspace: wrkspc_test; snapshot workspaces: none"
    )
    conn.close()


def test_official_cost_matching_snapshot_is_healthy_and_meta_is_not_additive(env):
    _write_snapshot(_payload())

    conn = ledger.connect()
    assert official_cost.ingest(conn) == 3
    assert official_cost.ingest(conn) == 3
    assert conn.execute(
        "SELECT value FROM meta WHERE key='official_cost_snapshot_result_rows'"
    ).fetchone()[0] == "3"
    health = conn.execute(
        """SELECT status,value,detail FROM v_health
           WHERE check_name='official_cost_workspace'"""
    ).fetchone()
    assert health["status"] == "ok"
    assert health["value"] == "3/3"
    assert health["detail"] == (
        "configured workspace: wrkspc_test; snapshot workspaces: wrkspc_test"
    )
    conn.close()


def test_reconciliation_uses_configured_workspace_and_subtracts_ledger_once(env):
    _write_snapshot(_payload())

    conn = ledger.connect()
    official_cost.ingest(conn)
    conn.execute(
        """INSERT INTO official_cost_daily(
               starting_at,ending_at,workspace_id,cost_type,description,
               amount_usd,observed_at
           ) VALUES (
               '2026-07-20T00:00:00Z','2026-07-21T00:00:00Z',
               'wrkspc_old','tokens','Old workspace',9.99,0
           )"""
    )
    stamp = 1784505600.0
    conn.execute(
        """INSERT INTO request(
               request_id,session_id,lineage_id,ts,model,input_tok,output_tok,
               cache_read_tok,cache_w5m_tok,cache_w1h_tok,is_synthetic,source
           ) VALUES (
               'reconcile','s','s',?,'claude-sonnet-5',
               1000000,0,0,0,0,0,'transcript'
           )""",
        (stamp,),
    )
    conn.execute(
        """INSERT INTO request(
               request_id,session_id,lineage_id,ts,model,input_tok,output_tok,
               cache_read_tok,cache_w5m_tok,cache_w1h_tok,is_synthetic,source,provider
           ) VALUES (
               'codex-reconcile','codex-session','codex-session',?,'gpt-5.6-sol',
               1000000,0,0,0,0,0,'codex','openai'
           )""",
        (stamp,),
    )

    ledger_token_usd = conn.execute(
        "SELECT token_cost_usd FROM v_request_cost WHERE request_id='reconcile'"
    ).fetchone()[0]
    openai_token_usd = conn.execute(
        "SELECT token_cost_usd FROM v_request_cost WHERE request_id='codex-reconcile'"
    ).fetchone()[0]
    assert conn.execute(
        "SELECT SUM(visible_cost_usd) FROM v_permission_mode_daily"
    ).fetchone()[0] == pytest.approx(ledger_token_usd + openai_token_usd)
    rows = conn.execute("SELECT * FROM v_cost_reconciliation_daily").fetchall()
    assert len(rows) == 1
    assert rows[0]["workspace_id"] == "wrkspc_test"
    assert rows[0]["ledger_token_usd"] == pytest.approx(ledger_token_usd)
    assert rows[0]["unexplained_residual_usd"] == pytest.approx(
        1.2545 - ledger_token_usd
    )
    assert rows[0]["total_visible_usd"] == pytest.approx(ledger_token_usd)
    assert rows[0]["unknown_mode_visible_usd"] == pytest.approx(ledger_token_usd)
    conn.close()
