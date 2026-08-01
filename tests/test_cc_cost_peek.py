import datetime as dt
import importlib.util
import json
import re
from pathlib import Path

import pytest


SCRIPT = Path(__file__).parents[1] / "scripts" / "cc-cost-peek.py"
SPEC = importlib.util.spec_from_file_location("cc_cost_peek", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
cc_cost_peek = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(cc_cost_peek)

NOW = dt.datetime(2026, 7, 25, 12, 0, tzinfo=dt.timezone.utc)


def _record(
    request_id,
    usage,
    *,
    stop_reason="end_turn",
    model="claude-sonnet-5",
    prompt_id=None,
    timestamp="2026-07-25T11:00:00Z",
):
    record = {
        "type": "assistant",
        "requestId": request_id,
        "sessionId": "session-1",
        "timestamp": timestamp,
        "message": {
            "id": "message-" + request_id,
            "model": model,
            "stop_reason": stop_reason,
            "usage": usage,
        },
    }
    if prompt_id is not None:
        record["promptId"] = prompt_id
    return record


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


def _share_card(scan):
    local_now = dt.datetime(
        2026, 7, 26, 12, 0, tzinfo=dt.timezone(dt.timedelta(hours=9))
    )
    return cc_cost_peek.build_share_card(
        scan, cc_cost_peek.PRICE_DATA, now=local_now
    )


def test_share_card_structurally_excludes_private_strings(tmp_path):
    secret = "sk-ant-XXXX"
    private_path = "/Users/someone/secret-project/"
    user = {
        "type": "user",
        "sessionId": "session-1",
        "promptId": "prompt-private",
        "timestamp": "2026-07-25T10:59:00Z",
        "message": {"role": "user", "content": secret + " " + private_path},
    }
    card = _share_card(_scan(tmp_path, [user, _record("req-1", _usage())]))
    serialized = json.dumps(card, ensure_ascii=False)

    assert secret not in serialized
    assert private_path not in serialized

    allowed = {
        "share-card/1",
        "<50",
        "50-199",
        "200-499",
        "500+",
        "cache_read",
        "cache_creation",
        "output",
        "input",
        "server_tool",
        "other",
        "rally",
        "tail",
        "schema_version",
        "window",
        "start_date",
        "end_date",
        "days",
        "tz_offset_minutes",
        "counts_band",
        "prompts",
        "requests",
        "sessions",
        "dominant",
        "term",
        "share_pct",
        "cost_share_pct",
        "model_cost_share_pct",
        "gap",
        "under_5m",
        "5_to_60m",
        "over_60m",
        "rewrite_rate_pct",
        "over_60_effective_share_pct",
        "context",
        "over_200k_prefix_share_pct",
        "subagent",
        "request_share_pct",
        "rally",
        "p50",
        "p90",
        "top5_cost_share_pct",
        "data_quality",
        "prompt_id_missing_request_share_pct",
        "subagent_requests_detected",
        "unknown_model_share_pct",
        "json_parse_failures",
        "degraded",
    }
    for row in cc_cost_peek.PRICE_DATA["models"]:
        model = row["model"]
        allowed.add(
            model[len("claude-"):] if model.startswith("claude-") else model
        )

    def assert_allowed_strings(value):
        if isinstance(value, str):
            assert value in allowed or re.fullmatch(r"\d{4}-\d{2}-\d{2}", value)
        elif isinstance(value, dict):
            for key, item in value.items():
                assert_allowed_strings(key)
                assert_allowed_strings(item)
        elif isinstance(value, list):
            for item in value:
                assert_allowed_strings(item)

    assert_allowed_strings(card)


def test_share_card_window_is_completed_seven_local_calendar_days(tmp_path):
    card = _share_card(_scan(tmp_path, []))

    assert card["window"] == {
        "start_date": "2026-07-19",
        "end_date": "2026-07-25",
        "days": 7,
        "tz_offset_minutes": 540,
    }


def test_cache_creation_is_combined_for_five_component_dominance(tmp_path):
    usage = _usage(
        output_tokens=10_000,
        cache_creation={
            "ephemeral_5m_input_tokens": 24_000,
            "ephemeral_1h_input_tokens": 15_000,
        },
    )
    scan = _scan(tmp_path, [_record("req-1", usage, prompt_id="prompt-1")])

    report = _analyze(scan)
    card = _share_card(scan)

    assert report["B"]["dominant"] == "cache_creation"
    assert card["dominant"]["term"] == "cache_creation"


def test_known_fable_model_cost_does_not_fall_into_other(tmp_path):
    scan = _scan(
        tmp_path,
        [
            _record(
                "req-fable",
                _usage(input_tokens=1_000_000),
                model="claude-fable-5",
                prompt_id="prompt-1",
            )
        ],
    )

    shares = _share_card(scan)["model_cost_share_pct"]

    assert shares["fable-5"] > 0
    assert shares["other"] == 0.0


def test_share_card_degrades_rally_when_prompt_id_missing_exceeds_threshold(
    tmp_path,
):
    scan = _scan(
        tmp_path,
        [
            _record("req-1", _usage(), prompt_id="prompt-1"),
            _record("req-2", _usage(), timestamp="2026-07-25T11:01:00Z"),
        ],
    )
    card = _share_card(scan)

    assert card["data_quality"]["prompt_id_missing_request_share_pct"] == 50.0
    assert card["rally"] == {"p50": None, "p90": None}
    assert "rally" in card["data_quality"]["degraded"]


def test_share_card_degrades_tail_when_prompt_sample_is_too_small(tmp_path):
    scan = _scan(
        tmp_path,
        [_record("req-1", _usage(), prompt_id="prompt-1")],
    )

    card = _share_card(scan)

    assert card["tail"]["top5_cost_share_pct"] is None
    assert "tail" in card["data_quality"]["degraded"]


@pytest.mark.parametrize(
    "arguments",
    [
        ["--share-card", "--days", "7"],
        ["--share-card", "--json"],
    ],
)
def test_share_card_rejects_conflicting_cli_options(arguments):
    with pytest.raises(SystemExit) as error:
        cc_cost_peek.main(arguments)

    assert error.value.code == 2
