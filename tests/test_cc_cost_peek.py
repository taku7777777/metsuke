import datetime as dt
import importlib.util
import json
from pathlib import Path

import pytest


SCRIPT = Path(__file__).parents[1] / "scripts" / "cc-cost-peek.py"
SPEC = importlib.util.spec_from_file_location("cc_cost_peek", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
cc_cost_peek = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(cc_cost_peek)

NOW = dt.datetime(2026, 7, 25, 12, 0, tzinfo=dt.timezone.utc)


def _record(request_id, usage, *, stop_reason="end_turn", model="claude-sonnet-5"):
    return {
        "type": "assistant",
        "requestId": request_id,
        "sessionId": "session-1",
        "timestamp": "2026-07-25T11:00:00Z",
        "message": {
            "id": "message-" + request_id,
            "model": model,
            "stop_reason": stop_reason,
            "usage": usage,
        },
    }


def _usage(**changes):
    usage = {
        "input_tokens": 10,
        "output_tokens": 2,
        "cache_read_input_tokens": 0,
        "cache_creation_input_tokens": 0,
        "cache_creation": {
            "ephemeral_5m_input_tokens": 0,
            "ephemeral_1h_input_tokens": 0,
        },
    }
    usage.update(changes)
    return usage


def _scan(tmp_path, records):
    project = tmp_path / "project"
    project.mkdir()
    transcript = project / "session-1.jsonl"
    transcript.write_text(
        "\n".join(json.dumps(record) for record in records) + "\n",
        encoding="utf-8",
    )
    return cc_cost_peek.scan_transcripts(tmp_path)


def _analyze(scan):
    return cc_cost_peek.analyze(
        scan, cc_cost_peek.PRICE_DATA, days=1, top=5, redact=False, now=NOW
    )


def test_request_id_dedup_uses_final_stop_reason_record_without_summing(tmp_path):
    scan = _scan(
        tmp_path,
        [
            _record("req-1", _usage(input_tokens=11), stop_reason=None),
            _record("req-1", _usage(input_tokens=23), stop_reason="end_turn"),
        ],
    )

    report = _analyze(scan)

    assert report["A"]["requests"] == 1
    assert report["A"]["stop_fallbacks"] == 0
    assert report["B"]["components"][0]["tokens"] == 23


def test_ttl_breakdown_fallback_treats_creation_as_one_hour(tmp_path):
    usage = _usage(cache_creation_input_tokens=100)
    usage.pop("cache_creation")
    report = _analyze(_scan(tmp_path, [_record("req-1", usage)]))
    components = {row["key"]: row for row in report["B"]["components"]}

    assert components["cache_w5m"]["tokens"] == 0
    assert components["cache_w1h"]["tokens"] == 100
    assert components["cache_w1h"]["effective_input"] == 200
    assert report["A"]["ttl_fallbacks"] == 1


def test_advisor_and_fallback_iterations_are_priced_separately(tmp_path):
    usage = _usage(input_tokens=10)
    usage["iterations"] = [
        {
            "type": "message",
            "model": "claude-sonnet-5",
            **_usage(input_tokens=10),
        },
        {
            "type": "advisor_message",
            "model": "claude-haiku-4-5-20251001",
            **_usage(input_tokens=1_000_000, output_tokens=0),
        },
        {
            "type": "fallback_message",
            "model": "claude-opus-4-8",
            **_usage(input_tokens=1_000_000, output_tokens=0),
        },
    ]
    report = _analyze(_scan(tmp_path, [_record("req-1", usage)]))

    assert report["A"]["requests"] == 1
    assert report["B"]["total_cost_usd"] == pytest.approx(6.00004)


def test_unknown_model_cost_is_null_and_health_count_is_visible(tmp_path):
    report = _analyze(
        _scan(tmp_path, [_record("req-1", _usage(), model="claude-future-9")])
    )

    assert report["A"]["unknown_models"] == 1
    assert report["B"]["total_cost_usd"] is None
    assert report["C"][0]["cost_usd"] is None
    assert report["E"]["dominant"] == "判定不能（未知モデル）"


def test_prompt_body_masks_home_paths_and_shell_host_by_default(tmp_path):
    user = {
        "type": "user",
        "sessionId": "session-1",
        "promptId": "prompt-1",
        "timestamp": "2026-07-25T10:59:00Z",
        "message": {
            "role": "user",
            "content": "/Users/alice/a /home/bob/b carol@workstation",
        },
    }
    report = _analyze(_scan(tmp_path, [user, _record("req-1", _usage())]))
    body = report["C"][0]["body"]

    assert body == "~/a ~/b <user>@<host>"
    assert "/Users/alice/" not in body
    assert "/home/bob/" not in body
    assert "carol@workstation" not in body
