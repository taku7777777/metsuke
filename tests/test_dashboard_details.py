from __future__ import annotations

import datetime as dt
import json
import sqlite3
import stat
import threading
from contextlib import contextmanager

import pytest

from conftest import assert_csp_safe
from metsuke.dashboard import pages, routes, server
from metsuke.viewmodel import prompt, session
from metsuke.viewmodel.common import to_jsonable
from test_dashboard_auth import _bootstrap, _headers, _request, _wait_until_healthy
from test_views import FIXTURE_DAY, view_env as shared_view_env  # noqa: F401

SESSION_ID = "11111111-1111-4111-8111-111111111111"
PROMPT_ID = "22222222-2222-4222-8222-222222222222"
REQUEST_ID = "33333333-3333-4333-8333-333333333333"
UNKNOWN_REQUEST_ID = "44444444-4444-4444-8444-444444444444"
STAMP = dt.datetime(2026, 7, 20, 14, tzinfo=dt.UTC).timestamp()


@pytest.fixture
def detail_env(request):
    home, conn, _ = request.getfixturevalue("shared_view_env")
    conn.execute(
        "INSERT INTO session(session_id,project,first_ts,last_ts) VALUES (?,?,?,?)",
        (SESSION_ID, "detail-project", STAMP, STAMP + 1),
    )
    conn.execute(
        "INSERT INTO prompt(prompt_id,session_id,ts,text) VALUES (?,?,?,?)",
        (PROMPT_ID, SESSION_ID, STAMP, "detail <script>alert(1)</script>"),
    )
    conn.execute(
        """INSERT INTO request
           (request_id,session_id,lineage_id,prompt_id,ts,model,input_tok,output_tok,
            cache_read_tok,cache_w5m_tok,cache_w1h_tok,is_synthetic,is_interrupted,source)
           VALUES (?,?,?,?,?,'claude-sonnet-5',1200,34,500,20,10,0,0,'transcript')""",
        (REQUEST_ID, SESSION_ID, SESSION_ID, PROMPT_ID, STAMP),
    )
    conn.execute(
        """INSERT INTO request
           (request_id,session_id,lineage_id,prompt_id,ts,model,input_tok,output_tok,
            cache_read_tok,cache_w5m_tok,cache_w1h_tok,is_synthetic,is_interrupted,source)
           VALUES (?,?,?,?,?,'not-yet-priced',10,2,0,0,0,0,0,'transcript')""",
        (UNKNOWN_REQUEST_ID, SESSION_ID, SESSION_ID, PROMPT_ID, STAMP + 1),
    )
    conn.execute(
        "INSERT INTO ingest_log(ts,manifest_pos,segments,records,quarantined,parser_version) VALUES (?,?,?,?,?,?)",
        (STAMP, 1, 1, 1, 0, 1),
    )
    conn.commit()
    return home / "ledger.db", conn


@contextmanager
def _running_dashboard(database_path, tmp_path, *, now=STAMP + 10):
    dashboard = server.create_server(
        port=0,
        state_path=tmp_path / "state" / "dashboard-state.json",
        secret_path=tmp_path / "state" / "dashboard-secret",
        database_path=database_path,
        today=lambda: FIXTURE_DAY,
        clock=lambda: now,
    )
    thread = threading.Thread(target=dashboard.serve_forever)
    thread.start()
    try:
        _wait_until_healthy(dashboard.port)
        yield dashboard
    finally:
        dashboard.shutdown()
        thread.join(timeout=3)
        dashboard.close_lifecycle()
        assert not thread.is_alive()


@pytest.fixture
def detail_server(detail_env, tmp_path):
    database_path, conn = detail_env
    with _running_dashboard(database_path, tmp_path) as dashboard:
        _, cookie, _ = _bootstrap(dashboard)
        yield dashboard, cookie, conn


def _api(dashboard, cookie, path):
    status, body, headers = _request(
        dashboard.port,
        path,
        headers={"Cookie": cookie},
    )
    return status, json.loads(body), _headers(headers)


def test_prompt_detail_v2_reports_shared_model_values(detail_server):
    dashboard, cookie, conn = detail_server
    model = prompt.query(conn, PROMPT_ID)
    assert model is not None
    status, payload, _ = _api(
        dashboard,
        cookie,
        (
            f"/v2/api/prompt?view=prompt&id={PROMPT_ID}"
            f"&from={FIXTURE_DAY}&to={FIXTURE_DAY}"
        ),
    )
    assert status == 200
    assert payload["model"] == to_jsonable(model)
    assert payload["model"]["amount"]["raw"] == model.amount.raw
    assert len(payload["model"]["requests"]) == len(model.requests)
    assert payload["model"]["dominant"]["term"] == model.dominant.term


def test_session_detail_v2_reports_shared_model_values(detail_server):
    dashboard, cookie, conn = detail_server
    model = session.query(conn, SESSION_ID)
    assert model is not None
    status, payload, _ = _api(
        dashboard,
        cookie,
        (
            f"/v2/api/session?view=session&id={SESSION_ID}"
            f"&from={FIXTURE_DAY}&to={FIXTURE_DAY}"
        ),
    )
    assert status == 200
    assert payload["model"] == to_jsonable(model)
    assert payload["model"]["amount"]["raw"] == model.amount.raw
    assert payload["model"]["request_count"] == model.request_count
    assert payload["model"]["prompts"][0]["prompt_id"] == PROMPT_ID


def test_period_prefix_link_canonicalizes_to_full_v2_detail_url(detail_server):
    dashboard, cookie, _ = detail_server
    status, _, headers = _request(
        dashboard.port,
        f"/prompts/{PROMPT_ID[:8]}",
        headers={"Cookie": cookie},
    )
    assert status == 303
    assert _headers(headers)["Location"] == f"/dashboard?view=prompt&id={PROMPT_ID}"


def test_legacy_detail_redirect_keeps_window_out_of_bookmark_url(detail_server):
    dashboard, cookie, _ = detail_server
    for kind, identifier in (("prompt", PROMPT_ID), ("session", SESSION_ID)):
        status, _, headers = _request(
            dashboard.port,
            f"/{kind}s/{identifier}",
            headers={"Cookie": cookie},
        )
        assert status == 303
        location = _headers(headers)["Location"]
        assert location == f"/dashboard?view={kind}&id={identifier}"
        assert "from=" not in location
        assert "to=" not in location
        assert "project=" not in location


@pytest.mark.parametrize(
    "target",
    [
        "/prompts/../../etc/passwd",
        "/prompts/%2e%2e%2fetc%2fpasswd",
        "/prompts/short",
        "/prompts/contains.dot",
        "/sessions/%ZZ",
        f"/prompts/{PROMPT_ID}?from=2026-07-20",
    ],
)
def test_invalid_ids_and_path_traversal_are_rejected_before_filesystem_access(
    tmp_path, monkeypatch, target
):
    def unexpected_connect(_path):
        raise AssertionError("invalid URL reached the database/filesystem boundary")

    monkeypatch.setattr(routes, "connect_dashboard", unexpected_connect)
    response = routes.detail_redirect_response(target, tmp_path / "must-not-be-opened.db")
    assert response.status == 404
    assert "dashboardへ戻る" in response.body.decode()


def test_missing_and_ambiguous_ids_have_safe_404_with_return_link(detail_env):
    database_path, _ = detail_env
    response = routes.detail_redirect_response(
        "/prompts/aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
        database_path,
    )
    assert response.status == 404
    assert 'href="/dashboard"' in response.body.decode()


def test_absent_ledger_is_initial_sync_not_zero_dashboard(tmp_path):
    with _running_dashboard(tmp_path / "missing.db", tmp_path) as dashboard:
        _, cookie, _ = _bootstrap(dashboard)
        status, payload, _ = _api(
            dashboard,
            cookie,
            f"/v2/api/overview?view=overview&from={FIXTURE_DAY}&to={FIXTURE_DAY}",
        )
    assert status == 503
    assert payload == {"error": "initial_sync"}
    assert "$0.00" not in json.dumps(payload)


def test_stale_warning_keeps_past_data_readable(detail_env, tmp_path):
    database_path, _ = detail_env
    with _running_dashboard(
        database_path,
        tmp_path,
        now=STAMP + routes.STALE_AFTER_SECONDS + 1,
    ) as dashboard:
        _, cookie, _ = _bootstrap(dashboard)
        status, payload, _ = _api(
            dashboard,
            cookie,
            f"/v2/api/overview?view=overview&from={FIXTURE_DAY}&to={FIXTURE_DAY}",
        )
    assert status == 200
    assert payload["freshness"]["stale"] is True
    assert payload["freshness"]["last_ingest"] == STAMP
    assert any(
        item["text"] == "detail <script>alert(1)</script>"
        for item in payload["model"]["top_prompts"]
    )


def test_unknown_cost_is_excluded_from_totals_and_explicit_in_v2_json(detail_server):
    dashboard, cookie, conn = detail_server
    direct = prompt.query(conn, PROMPT_ID)
    assert direct is not None
    status, prompt_payload, _ = _api(
        dashboard,
        cookie,
        (
            f"/v2/api/prompt?view=prompt&id={PROMPT_ID}"
            f"&from={FIXTURE_DAY}&to={FIXTURE_DAY}"
        ),
    )
    assert status == 200
    assert prompt_payload["model"]["unknown_cost_request_count"] == 1
    assert prompt_payload["model"]["amount"]["raw"] == direct.amount.raw

    status, overview_payload, _ = _api(
        dashboard,
        cookie,
        f"/v2/api/overview?view=overview&from={FIXTURE_DAY}&to={FIXTURE_DAY}",
    )
    assert status == 200
    assert overview_payload["model"]["unknown_cost_request_count"] == 1


def test_busy_is_safe_503_with_private_diagnostic(detail_env, tmp_path):
    database_path, fixture_connection = detail_env
    fixture_connection.close()
    writer = sqlite3.connect(database_path)
    assert writer.execute("PRAGMA locking_mode=EXCLUSIVE").fetchone()[0] == "exclusive"
    writer.execute("BEGIN EXCLUSIVE")
    writer.execute("UPDATE session SET project=project WHERE session_id=?", (SESSION_ID,))
    try:
        with _running_dashboard(database_path, tmp_path) as dashboard:
            _, cookie, _ = _bootstrap(dashboard)
            status, payload, _ = _api(
                dashboard,
                cookie,
                f"/v2/api/overview?view=overview&from={FIXTURE_DAY}&to={FIXTURE_DAY}",
            )
            diagnostic = dashboard.diagnostic_path
    finally:
        writer.rollback()
        writer.close()
    assert status == 503
    assert payload == {"error": "unavailable"}
    assert diagnostic.read_text().strip().endswith("ledger_busy")
    assert stat.S_IMODE(diagnostic.stat().st_mode) == 0o600
    assert str(database_path) not in diagnostic.read_text()


def test_port_conflict_state_copy_matches_doctor_guidance():
    text = pages.state_page("port_conflict").lower()
    assert "port" in text
    assert "別サービスへは接続していません" in text
    assert "metsuke doctor" in text


def test_remaining_server_pages_are_csp_safe_and_use_v2_stylesheet():
    pages_to_check = (
        pages.state_page("not_found"),
        pages.trace_job_page("queued", "z" * 32),
    )
    for text in pages_to_check:
        assert '<link rel="stylesheet" href="/v2/app.css">' in text
        assert "style=" not in text
        assert_csp_safe(text)
