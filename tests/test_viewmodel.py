import ast
import datetime as dt
import hashlib
import json
import re
from dataclasses import FrozenInstanceError
from importlib import resources
from pathlib import Path

import pytest

from metsuke.viewmodel import Page, Window, count_cost_bearing_prompts, to_jsonable
from metsuke.viewmodel import cache, dist, overview, period, prompt, session, trend
from metsuke.viewmodel.common import query_window_totals, scoped_requests_cte
from metsuke.project import display_name
from test_views import (  # noqa: F401
    FIXTURE_DAY,
    FIXTURE_WINDOW,
    PROJECT_B,
    view_env as shared_view_env,
)


MODEL_GOLDEN_SHA256 = {
    "period": "b559f05bb1031100092fa285c61a3377fc3646ac4f2acfdc9a41fd4f350ae7d4",
    "trend": "11f8781efd68bd4900428147a9f290f1fba76397bc47182035dc3eee2b4aed9b",
    "cache": "739c1122cae32d914ef917533cc162e54fc6faa075cf0c1107f50c6bd17a9b39",
    "dist": "01d5bdf35ed36e5013cf4b91c7fb55230cae6e4f37ac0dac414f4aeaa70e3b12",
}


@pytest.fixture
def model_env(request):
    return request.getfixturevalue("shared_view_env")


def _digest(model) -> str:
    payload = json.dumps(
        to_jsonable(model), ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(payload.encode()).hexdigest()


def _serialized_nodes(model, kind: str):
    payload = to_jsonable(model)

    def visit(value):
        if isinstance(value, dict):
            if value.get("kind") == kind:
                yield value
            for item in value.values():
                yield from visit(item)
        elif isinstance(value, list):
            for item in value:
                yield from visit(item)

    return list(visit(payload))


def _table_with_headers(model, expected: list[str]):
    for table in _serialized_nodes(model, "table"):
        headers = [column["label"] for column in table["args"][0]]
        if headers == expected:
            return table
    raise AssertionError(f"table not found: {expected}")


def _table_text_rows(table):
    return [[cell["text"] for cell in row["cells"]] for row in table["args"][1]]


@pytest.mark.parametrize(
    ("name", "query"),
    [
        ("period", period.query),
        ("trend", trend.query),
        ("cache", cache.query),
        ("dist", dist.query),
    ],
)
def test_legacy_viewmodel_golden_is_renderer_independent(model_env, name, query):
    _, conn, _ = model_env
    model = query(conn, FIXTURE_WINDOW)
    json.dumps(to_jsonable(model), ensure_ascii=False)
    assert _digest(model) == MODEL_GOLDEN_SHA256[name]


def _assert_viewmodel_source_is_pure(source: str, name: str) -> None:
    """Catch accidental boundary violations, not deliberately obfuscated Python code."""
    tag = re.compile(r"<\s*/?\s*[a-zA-Z][a-zA-Z0-9-]*[\s/>]")
    forbidden_import_roots = {"os", "pathlib", "webbrowser", "subprocess"}
    forbidden_import_prefixes = ("metsuke.viewgen",)
    forbidden_calls = {
        "open",
        "mkdir",
        "open_browser",
        "unlink",
        "write_bytes",
        "write_text",
    }
    tree = ast.parse(source)
    assert not tag.search(source), f"viewmodel must not contain markup: {name}"

    def forbidden_import(module: str) -> bool:
        root = module.split(".")[0]
        return root in forbidden_import_roots or any(
            module == prefix or module.startswith(prefix + ".")
            for prefix in forbidden_import_prefixes
        )

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            assert all(not forbidden_import(item.name) for item in node.names), (
                f"viewmodel forbidden import: {name}"
            )
        elif isinstance(node, ast.ImportFrom):
            assert not forbidden_import(node.module or ""), f"viewmodel forbidden import: {name}"
        elif isinstance(node, ast.Call):
            call_name = (
                node.func.id
                if isinstance(node.func, ast.Name)
                else node.func.attr
                if isinstance(node.func, ast.Attribute)
                else ""
            )
            assert call_name not in forbidden_calls, f"viewmodel I/O call {call_name}: {name}"


def test_viewmodel_package_has_no_io_html_or_renderer_dependencies():
    root = resources.files("metsuke").joinpath("viewmodel")
    for path in root.iterdir():
        if not path.name.endswith(".py"):
            continue
        _assert_viewmodel_source_is_pure(path.read_text(), path.name)
    for source in (
        "import os.path",
        "from os.path import join",
        "import metsuke.viewgen.render",
        "from metsuke.viewgen import render",
    ):
        with pytest.raises(AssertionError, match="forbidden import"):
            _assert_viewmodel_source_is_pure(source, "injected.py")


def test_v1_to_v4_viewgen_modules_are_query_free_renderer_adapters():
    root = resources.files("metsuke").joinpath("viewgen")
    for name in ("v1_period.py", "v2_trend.py", "v3_cache.py", "v4_dist.py"):
        source = root.joinpath(name).read_text()
        assert ".execute(" not in source
        assert not re.search(r"\b(?:select|insert|update|delete)\b", source, re.IGNORECASE)
        assert "render_model(query(conn, window))" in source


def test_common_dtos_are_frozen_validated_and_json_serializable():
    window = Window(FIXTURE_DAY, FIXTURE_DAY, PROJECT_B, str(FIXTURE_DAY))
    page = Page(limit=40, page=2, sort="cost", order="desc")
    assert page.offset == 40
    assert to_jsonable(window)["start"] == str(FIXTURE_DAY)
    with pytest.raises(FrozenInstanceError):
        window.project = None
    for kwargs in (
        {"limit": 0},
        {"limit": 201},
        {"page": 0},
        {"order": "sideways"},
        {"sort": "cost; DROP TABLE request"},
    ):
        with pytest.raises(ValueError):
            Page(**kwargs)
    encoded_home = Path.home().as_posix().replace("/", "-")
    assert display_name(f"{encoded_home}-github-example") == "~github-example"
    assert display_name("-Users-someone-else-example") == "-Users-someone-else-example"
    assert display_name(None) == "—"


def test_to_jsonable_serializes_sqlite_row_as_a_column_value_object():
    """trend's volume_chart embeds raw sqlite3.Row markers/regimes; to_jsonable must render
    them as JSON objects (else json.dumps would break). Purely additive — every value passes
    through to_jsonable unchanged, so no number is altered."""
    import sqlite3

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        "select 1784203200.0 as ts_start, null as ts_end, '施策A' as category, 'pending' as verdict"
    ).fetchone()
    assert to_jsonable(row) == {
        "ts_start": 1784203200.0,
        "ts_end": None,
        "category": "施策A",
        "verdict": "pending",
    }
    # A list of Rows (how markers/regimes actually arrive) round-trips through json.dumps.
    assert json.loads(json.dumps(to_jsonable((row,)))) == [
        {"ts_start": 1784203200.0, "ts_end": None, "category": "施策A", "verdict": "pending"}
    ]
    conn.close()


def test_prompt_kpi_single_definition_supports_window_and_project(model_env):
    _, conn, _ = model_env
    assert count_cost_bearing_prompts(conn) == 2
    assert count_cost_bearing_prompts(conn, FIXTURE_WINDOW) == 2
    selected = Window(FIXTURE_DAY, FIXTURE_DAY, PROJECT_B, str(FIXTURE_DAY))
    missing = Window(FIXTURE_DAY, FIXTURE_DAY, "missing-project", str(FIXTURE_DAY))
    outside = Window(FIXTURE_DAY.replace(day=19), FIXTURE_DAY.replace(day=19), None, "outside")
    assert count_cost_bearing_prompts(conn, selected) == 1
    assert count_cost_bearing_prompts(conn, missing) == 0
    assert count_cost_bearing_prompts(conn, outside) == 0


def test_overview_model_has_kpis_parts_rankings_and_previous_comparison(model_env):
    _, conn, _ = model_env
    model = overview.query(conn, FIXTURE_WINDOW)
    assert [item.name for item in model.kpis] == [
        "API換算コスト",
        "コスト発生prompt",
        "request",
        "session",
        "project",
    ]
    assert model.kpis[0].value == pytest.approx(0.946755)
    assert model.kpis[0].display == "$0.95"
    assert model.kpis[0].subdisplay is None
    assert model.kpis[0].comparison.display == "比較不能"
    assert [part.name for part in model.cost_parts] == [
        "input",
        "output",
        "cache_read",
        "cache_w5m",
        "cache_w1h",
        "server_tool",
    ]
    assert [item.prompt_id for item in model.top_prompts] == ["p2", "p<!--canary"]
    assert model.top_prompt_count == 2
    assert model.prompt_total_amount.raw == pytest.approx(
        sum(item.amount.raw for item in model.top_prompts)
    )
    assert [item.session_id for item in model.top_sessions] == ["s2", "s1"]
    assert model.top_session_count == 2
    assert model.session_total_amount.raw == pytest.approx(
        sum(item.amount.raw for item in model.top_sessions)
    )
    assert [item.label for item in model.next_checks[:2]] == [
        "最大コストprompt",
        "最大コストsession",
    ]
    # daily_costs is now a fixed 31-day context window with the selected range
    # flagged; the selected days are exactly the queried window and, being the same
    # rows under the same filter, conserve the total-cost KPI exactly.
    assert len(model.daily_costs) == 31
    selected = [item for item in model.daily_costs if item.selected]
    assert selected[0].day == FIXTURE_WINDOW.start
    assert selected[-1].day == FIXTURE_DAY
    assert sum(item.amount.raw for item in selected) == pytest.approx(model.kpis[0].value)
    assert model.unknown_cost_request_count == 0
    json.dumps(to_jsonable(model), ensure_ascii=False)

    # Overview rankings are deliberately focused independently of the shared page size.
    focused = overview.query(conn, FIXTURE_WINDOW, Page(limit=1))
    assert len(focused.top_prompts) == 2
    assert len(focused.top_sessions) == 2


def test_dist_interactive_redundancy_thresholds():
    prompts = [{"cost": 100.0} for _ in range(200)]
    assert dist._interactive_is_redundant(prompts, prompts[:-1])
    assert not dist._interactive_is_redundant(prompts, prompts[:-10])
    shifted = [{"cost": prompt["cost"] * 0.98} for prompt in prompts]
    assert not dist._interactive_is_redundant(prompts, shifted)


def test_dist_redundancy_ignores_population_share_denominators():
    band = [{"cost": 12.0} for _ in range(39)]
    all_population = [*band, *({"cost": 1.0} for _ in range(454))]
    interactive_population = [*band, *({"cost": 1.0} for _ in range(442))]
    all_share = len(band) / len(all_population)
    interactive_share = len(band) / len(interactive_population)
    assert abs(all_share - interactive_share) / interactive_share > 0.01
    # The paired band's raw n/cost/quantiles are identical; differing population
    # denominators and their derived shares must not keep the duplicate row alive.
    assert dist._interactive_is_redundant(band, band)


def test_dist_request_quantiles_omit_empty_sub_row(model_env):
    _, conn, _ = model_env
    model = dist.query(conn, FIXTURE_WINDOW)
    request_table = _table_with_headers(model, ["対象", "n prompts", "p50", "p90", "p95", "p99"])
    context_table = _table_with_headers(model, ["レーン", "n requests", "p50", "p90", "p95", "p99"])
    assert _table_text_rows(request_table) == [["全体", "2", "1.0", "1.0", "1.0", "1.0"]]
    assert [row[0] for row in _table_text_rows(context_table)] == ["main"]
    assert "subエージェントrequestは0件のためsub行を省略" in json.dumps(
        to_jsonable(model), ensure_ascii=False
    )


def test_dist_request_context_includes_unknown_ttl_and_sub_lane(model_env):
    _, conn, _ = model_env
    stamp = dt.datetime(2026, 7, 20, 13, tzinfo=dt.UTC).timestamp()
    conn.execute(
        """INSERT INTO request(
               request_id,session_id,lineage_id,prompt_id,ts,model,agent_id,input_tok,
               output_tok,cache_read_tok,cache_w5m_tok,cache_w1h_tok,cache_wunknown_tok,
               is_synthetic,source)
           VALUES ('sub-context','s2','s2','p2',?,'claude-sonnet-5','agent-1',10,
                   1,20,30,40,50,0,'transcript')""",
        (stamp,),
    )
    table = _table_with_headers(
        dist.query(conn, FIXTURE_WINDOW),
        ["レーン", "n requests", "p50", "p90", "p95", "p99"],
    )
    rows = _table_text_rows(table)
    assert [row[0] for row in rows] == ["main", "subエージェント"]
    assert rows[1] == ["subエージェント", "1", "150", "150", "150", "150"]


def test_trend_sub_axis_is_model_stacked_and_zero_filled(model_env):
    _, conn, _ = model_env
    stamp = dt.datetime(2026, 7, 20, 13, tzinfo=dt.UTC).timestamp()
    conn.execute(
        """INSERT INTO request(
               request_id,session_id,lineage_id,prompt_id,ts,model,agent_id,input_tok,
               output_tok,cache_read_tok,cache_w5m_tok,cache_w1h_tok,is_synthetic,source)
           VALUES ('sub-trend','s2','s2','p2',?,'claude-sonnet-5','agent-1',1000,
                   1,0,0,0,0,'transcript')""",
        (stamp,),
    )
    model = trend.query(conn, FIXTURE_WINDOW)
    sub_panel = next(
        panel for panel in _serialized_nodes(model, "panel") if panel["args"][1] == "sub"
    )
    charts = []

    def visit(value):
        if isinstance(value, dict):
            if value.get("kind") == "volume_chart":
                charts.append(value)
            for item in value.values():
                visit(item)
        elif isinstance(value, list):
            for item in value:
                visit(item)

    visit(sub_panel)
    daily = charts[0]
    series = daily["args"][1]
    assert len(series["sonnet"]) == 14
    assert sum(value > 0 for value in series["sonnet"]) == 1
    assert all(value == 0 for key, values in series.items() if key != "sonnet" for value in values)


def test_period_tool_frequency_is_limited_to_top15(model_env):
    _, conn, _ = model_env
    stamp = dt.datetime(2026, 7, 20, 13, tzinfo=dt.UTC).timestamp()
    rows = []
    for index in range(16):
        for call in range(16 - index):
            rows.append(
                (
                    f"tool-{index:02d}-{call:02d}",
                    "r1",
                    "s1",
                    f"tool-{index:02d}",
                    stamp,
                    index % 2,
                    index + 1,
                    index + 2,
                )
            )
    conn.executemany(
        """INSERT INTO tool_call(
               tool_use_id,request_id,session_id,name,ts,is_error,lines_changed,result_bytes)
           VALUES (?,?,?,?,?,?,?,?)""",
        rows,
    )
    table = _table_with_headers(
        period.query(conn, FIXTURE_WINDOW),
        ["name", "呼出数", "エラー数", "変更行数計", "result_bytes 合計"],
    )
    result = _table_text_rows(table)
    assert len(result) == 15
    assert result[0][:3] == ["tool-00", "16", "0"]
    assert result[-1][0] == "tool-14"
    assert all(row[0] != "tool-15" for row in result)


def test_cache_idle_daily_normalization_uses_inclusive_window_days(model_env):
    _, conn, _ = model_env
    first = dt.datetime(2026, 7, 20, 10, tzinfo=dt.UTC).timestamp()
    conn.execute(
        "INSERT INTO session(session_id,project,first_ts,last_ts) VALUES ('idle-s','idle',?,?)",
        (first, first + 600),
    )
    conn.executemany(
        """INSERT INTO request(
               request_id,session_id,lineage_id,ts,model,input_tok,output_tok,
               cache_read_tok,cache_w5m_tok,cache_w1h_tok,is_synthetic,source)
           VALUES (?,?,?,?,?,?,?,?,?,?,0,'transcript')""",
        [
            ("idle-before", "idle-s", "idle-s", first, "claude-sonnet-5", 1, 1, 10_000, 0, 0),
            (
                "idle-after",
                "idle-s",
                "idle-s",
                first + 600,
                "claude-sonnet-5",
                1,
                1,
                0,
                1_000_000,
                0,
            ),
        ],
    )
    payload = json.dumps(to_jsonable(cache.query(conn, FIXTURE_WINDOW)), ensure_ascii=False)
    assert "放置起因(gap≥5分) 0.1回/日・$0.3/日" in payload


def test_overview_provider_breakdown_and_filter(model_env):
    _, conn, _ = model_env
    stamp = dt.datetime(2026, 7, 20, 13, tzinfo=dt.UTC).timestamp()
    conn.execute(
        """INSERT INTO request(
               request_id,session_id,lineage_id,prompt_id,ts,provider,model,input_tok,
               output_tok,cache_read_tok,cache_w5m_tok,cache_w1h_tok,is_synthetic,source
           ) VALUES ('openai-row','s2','s2','p2',?,'openai','codex-auto-review',
                     100000,10,0,0,0,0,'codex')""",
        (stamp,),
    )
    combined = overview.query(conn, FIXTURE_WINDOW)
    assert [part.name for part in combined.provider_costs] == ["anthropic", "openai"]

    selected = overview.query(
        conn,
        Window(
            FIXTURE_WINDOW.start,
            FIXTURE_WINDOW.end,
            None,
            FIXTURE_WINDOW.label,
            "openai",
        ),
    )
    assert selected.kpis[2].value == 1
    assert [part.name for part in selected.provider_costs] == ["openai"]
    assert selected.assumed_price_cost.raw == pytest.approx(0.020012)
    assert selected.assumed_price_models == ("codex-auto-review",)


def test_dashboard_totals_show_unknown_ttl_range(model_env):
    _, conn, _ = model_env
    conn.execute("UPDATE request SET cache_wunknown_tok=400 WHERE request_id='r1'")
    previous_stamp = dt.datetime(2026, 7, 1, 12, tzinfo=dt.UTC).timestamp()
    conn.execute(
        """INSERT INTO request(
               request_id,session_id,lineage_id,prompt_id,ts,model,input_tok,output_tok,
               cache_read_tok,cache_w5m_tok,cache_w1h_tok,cache_wunknown_tok,
               is_synthetic,source
           ) VALUES ('previous-ttl','s1','s1','p<!--canary',?,'claude-sonnet-5',
                     1000,10,0,0,0,400,0,'transcript')""",
        (previous_stamp,),
    )
    overview_model = overview.query(conn, FIXTURE_WINDOW)
    cost = next(item for item in overview_model.kpis if item.name == "API換算コスト")
    totals = query_window_totals(conn, FIXTURE_WINDOW)
    previous_totals = query_window_totals(conn, FIXTURE_WINDOW.previous())
    assert cost.value == pytest.approx(totals.cost_lo_usd)
    assert cost.comparison.previous == pytest.approx(previous_totals.cost_lo_usd)
    assert cost.display == f"${totals.cost_lo_usd:,.2f}+"
    assert cost.subdisplay == (
        f"（TTL不明の上限 ${totals.cost_hi_usd:,.2f} · TTL既知分 ${totals.cost_usd:,.2f}）"
    )
    period_total = json.dumps(
        to_jsonable(period.query(conn, FIXTURE_WINDOW).total),
        ensure_ascii=False,
    )
    assert "TTL不明の上限" in period_total
    assert "TTL既知分" in period_total


def _insert_project_request(conn, session_id, project, request_id, prompt_id, provider, stamp):
    conn.execute(
        "INSERT INTO session(session_id,project,first_ts,last_ts) VALUES (?,?,?,?)",
        (session_id, project, stamp, stamp),
    )
    conn.execute(
        "INSERT INTO prompt(prompt_id,session_id,ts,text) VALUES (?,?,?,'project normalization')",
        (prompt_id, session_id, stamp),
    )
    conn.execute(
        """INSERT INTO request(
               request_id,session_id,lineage_id,prompt_id,ts,provider,model,input_tok,
               output_tok,cache_read_tok,cache_w5m_tok,cache_w1h_tok,is_synthetic,source
           ) VALUES (?,?,?,?,?,?,'claude-sonnet-5',1000,10,0,0,0,0,?)""",
        (
            request_id,
            session_id,
            session_id,
            prompt_id,
            stamp,
            provider,
            "codex" if provider == "openai" else "transcript",
        ),
    )


def test_provider_project_names_are_canonicalized_across_dashboard_views(model_env):
    _, conn, _ = model_env
    conn.execute("DELETE FROM request")
    conn.execute("DELETE FROM prompt")
    conn.execute("DELETE FROM session")
    stamp = dt.datetime(2026, 7, 20, 12, tzinfo=dt.UTC).timestamp()
    slug = "-Users-takuto-github-sekisho"
    _insert_project_request(
        conn, "claude-session", slug, "claude-request", "claude-prompt", "anthropic", stamp
    )
    _insert_project_request(
        conn, "codex-session", "sekisho", "codex-request", "codex-prompt", "openai", stamp
    )
    window = Window(FIXTURE_DAY, FIXTURE_DAY, None, str(FIXTURE_DAY))

    overview_model = overview.query(conn, window)
    assert next(kpi for kpi in overview_model.kpis if kpi.name == "project").value == 1

    cte, params = scoped_requests_cte(conn, window)
    grouped = conn.execute(
        f"WITH {cte} SELECT scoped_project,COUNT(*) requests FROM scoped GROUP BY scoped_project",
        params,
    ).fetchall()
    assert [(row["scoped_project"], row["requests"]) for row in grouped] == [(slug, 2)]

    period_payload = json.dumps(to_jsonable(period.query(conn, window)), ensure_ascii=False)
    dist_payload = json.dumps(to_jsonable(dist.query(conn, window)), ensure_ascii=False)
    assert f"--project {slug}" in period_payload
    assert "--project sekisho" not in period_payload
    assert '"sekisho"' not in dist_payload

    selected = overview.query(conn, Window(FIXTURE_DAY, FIXTURE_DAY, slug, str(FIXTURE_DAY)))
    assert next(kpi for kpi in selected.kpis if kpi.name == "request").value == 2
    basename_selected = overview.query(
        conn, Window(FIXTURE_DAY, FIXTURE_DAY, "sekisho", str(FIXTURE_DAY))
    )
    assert next(kpi for kpi in basename_selected.kpis if kpi.name == "request").value == 2
    assert (
        count_cost_bearing_prompts(conn, Window(FIXTURE_DAY, FIXTURE_DAY, slug, str(FIXTURE_DAY)))
        == 2
    )
    for query in (period.query, dist.query, cache.query, trend.query):
        query(conn, Window(FIXTURE_DAY, FIXTURE_DAY, slug, str(FIXTURE_DAY)))


def test_ambiguous_project_suffixes_are_not_canonicalized(model_env):
    _, conn, _ = model_env
    conn.execute("DELETE FROM request")
    conn.execute("DELETE FROM prompt")
    conn.execute("DELETE FROM session")
    stamp = dt.datetime(2026, 7, 20, 12, tzinfo=dt.UTC).timestamp()
    for index, project in enumerate(
        ("sekisho", "-Users-takuto-github-sekisho", "-tmp-sekisho"), start=1
    ):
        _insert_project_request(
            conn,
            f"ambiguous-session-{index}",
            project,
            f"ambiguous-request-{index}",
            f"ambiguous-prompt-{index}",
            "openai" if index == 1 else "anthropic",
            stamp,
        )
    model = overview.query(conn, Window(FIXTURE_DAY, FIXTURE_DAY, None, str(FIXTURE_DAY)))
    assert next(kpi for kpi in model.kpis if kpi.name == "project").value == 3


def test_overview_daily_context_is_31_days_centered_on_a_single_day_selection(model_env):
    """Test 1: a single-day selection far from any data/today edge yields a 31-day
    context window with the selected day in the exact centre and marked once."""
    _, conn, _ = model_env
    day = dt.date(2026, 5, 15)
    window = Window(day, day, None, str(day))
    # today is far to the right so the ideal +/-15 span is never capped: symmetric.
    today = day + dt.timedelta(days=40)
    model = overview.query(conn, window, today=today)
    assert len(model.daily_costs) == 31
    assert model.daily_costs[0].day == day - dt.timedelta(days=15)
    assert model.daily_costs[-1].day == day + dt.timedelta(days=15)
    middle = model.daily_costs[15]
    assert middle.day == day and middle.selected
    selected = [item for item in model.daily_costs if item.selected]
    assert [item.day for item in selected] == [day]


def test_overview_selected_days_conserve_the_total_cost_kpi(model_env):
    """Test 4: the selected days are exactly the window range, and their cost sums
    to the selected-window total-cost KPI (same rows, same project filter)."""
    _, conn, _ = model_env
    model = overview.query(conn, FIXTURE_WINDOW)
    selected_days = [item.day for item in model.daily_costs if item.selected]
    assert selected_days[0] == FIXTURE_WINDOW.start
    assert selected_days[-1] == FIXTURE_WINDOW.end
    selected_total = sum(item.amount.raw for item in model.daily_costs if item.selected)
    assert selected_total == pytest.approx(model.kpis[0].value)


def test_overview_daily_context_shifts_left_to_end_at_today(model_env):
    """Test 2: when center+15 falls in the future the whole window shifts left to
    end at today, staying 31 days with no day after today."""
    _, conn, _ = model_env
    # FIXTURE_WINDOW centre is 2026-07-13, so ideal_end 2026-07-28 > today.
    today = FIXTURE_DAY
    model = overview.query(conn, FIXTURE_WINDOW, today=today)
    assert len(model.daily_costs) == 31
    assert model.daily_costs[-1].day == today
    assert model.daily_costs[0].day == today - dt.timedelta(days=30)
    assert all(item.day <= today for item in model.daily_costs)


def test_overview_daily_context_zero_fills_empty_days(model_env):
    """Test 3: a day inside the context window with no ledger rows is present with
    an amount of exactly $0 (not dropped, not unknown)."""
    _, conn, _ = model_env
    model = overview.query(conn, FIXTURE_WINDOW, today=FIXTURE_DAY)
    by_day = {item.day: item for item in model.daily_costs}
    empty = dt.date(2026, 7, 1)  # inside the 31-day window, no fixture activity
    assert empty in by_day
    assert by_day[empty].amount.raw == 0.0
    # All fixture activity is on FIXTURE_DAY, so it is the only populated day.
    populated = [item.day for item in model.daily_costs if item.amount.raw]
    assert populated == [FIXTURE_DAY]


def test_overview_daily_context_respects_project_filter(model_env):
    """Test 5: the context series honours the window's project filter, excluding
    other projects' costs from the per-day sums."""
    _, conn, _ = model_env
    window = Window(FIXTURE_DAY, FIXTURE_DAY, PROJECT_B, str(FIXTURE_DAY))
    model = overview.query(conn, window, today=FIXTURE_DAY)
    by_day = {item.day: item for item in model.daily_costs}
    # Only project-beta's request (0.61617) counts; the other project is excluded
    # (the unfiltered day total would be 0.946755).
    assert by_day[FIXTURE_DAY].amount.raw == pytest.approx(0.61617)
    assert sum(i.amount.raw for i in model.daily_costs if i.selected) == pytest.approx(
        model.kpis[0].value
    )


def test_prompt_and_session_models_match_numeric_detail_contract(model_env):
    _, conn, _ = model_env
    prompt_model = prompt.query(conn, "p2")
    assert prompt_model is not None
    assert prompt_model.amount.raw == pytest.approx(0.61617)
    assert prompt_model.amount.display == "$0.62"
    assert len(prompt_model.requests) == 1
    assert prompt_model.requests[0].amount.raw == pytest.approx(0.61617)
    assert prompt_model.dominant.term == "input"

    session_model = session.query(conn, "s2")
    assert session_model is not None
    assert session_model.amount.raw == pytest.approx(0.61617)
    assert session_model.request_count == 1
    assert [item.prompt_id for item in session_model.prompts] == ["p2"]
    assert json.loads(json.dumps(to_jsonable(session_model)))["amount"]["display"] == "$0.62"

    class IndexMissingRow:
        def __getitem__(self, key):
            raise IndexError(key)

    assert prompt.dominant_term([{}]).share_pct == 0
    assert prompt.dominant_term([IndexMissingRow()]).share_pct == 0


def test_dominant_term_definition_is_shared_by_prompt_and_period(model_env):
    split_cache_creation = {
        "cache_w5m_tok": 6,
        "cache_w5m_x": 1,
        "cache_w1h_tok": 6,
        "cache_w1h_x": 1,
        "output_tok": 10,
        "out_usd": 1,
        "in_usd": 1,
        "price_factor": 1,
        "cost_usd": 22 / 1e6,
    }
    server_tool = {
        "output_tok": 10,
        "out_usd": 1,
        "price_factor": 1,
        "server_tool_usd": 15 / 1e6,
        "cost_usd": 25 / 1e6,
    }
    assert prompt.dominant_term([split_cache_creation]).term == "cache_creation"
    assert prompt.dominant_term([server_tool]).term == "server_tool"

    _, conn, _ = model_env

    class RecordingConnection:
        def __init__(self, wrapped):
            self.wrapped = wrapped
            self.statements = []

        def execute(self, sql, parameters=()):
            self.statements.append(sql)
            return self.wrapped.execute(sql, parameters)

    recording = RecordingConnection(conn)
    period.query(recording, FIXTURE_WINDOW)
    assert recording.statements[0] == "SELECT DISTINCT project FROM session"
    assert len(recording.statements) == 3
    ranking_sql = recording.statements[1]
    for name in prompt.dominant_component_names():
        assert f"dominant_{name}" in ranking_sql
    assert "dominant_cache_w5m" not in ranking_sql
    assert "dominant_cache_w1h" not in ranking_sql
    assert "from tool_call" in recording.statements[2].lower()
    assert not any("where prompt_id=?" in sql.lower() for sql in recording.statements)


def test_dashboard_page_uses_bound_limit_offset_without_changing_legacy_defaults(model_env):
    _, conn, _ = model_env

    class RecordingConnection:
        def __init__(self, wrapped):
            self.wrapped = wrapped
            self.calls = []

        def execute(self, sql, parameters=()):
            self.calls.append((sql, tuple(parameters)))
            return self.wrapped.execute(sql, parameters)

    legacy = RecordingConnection(conn)
    period.query(legacy, FIXTURE_WINDOW)
    assert len(legacy.calls) == 3
    legacy_sql = "\n".join(sql.lower() for sql, _ in legacy.calls)
    assert legacy_sql.count("from v_request_cost") == 1
    assert "order by cost desc,prompt_id asc limit 40" in legacy_sql
    assert "order by cost desc,session_id desc limit 30" in legacy_sql

    dashboard = RecordingConnection(conn)
    page = Page(limit=1, page=2)
    period.query(dashboard, FIXTURE_WINDOW, page)
    ranking_calls = [
        (sql, parameters)
        for sql, parameters in dashboard.calls
        if "limit ? offset ?" in sql.lower()
    ]
    assert len(ranking_calls) == 1
    assert ranking_calls[0][1][-6:] == (1, 1, 1, 1, 1, 1)
    assert "limit 1" not in ranking_calls[0][0].lower()

    overview_calls = RecordingConnection(conn)
    overview.query(overview_calls, FIXTURE_WINDOW, page)
    assert len(overview_calls.calls) == 2
    # Two v_request_cost scans now: the selected+previous `scoped` evaluation, plus
    # the independent 31-day context-window scan (different date bounds) that feeds
    # the daily chart. Both live in the same single execute().
    assert overview_calls.calls[1][0].lower().count("from v_request_cost") == 2
    overview_sql = overview_calls.calls[1][0].lower()
    assert "select * from prompt_rank order by cost desc,prompt_id asc limit 5" in overview_sql
    assert "select * from session_rank order by cost desc,session_id desc limit 5" in overview_sql
    assert "limit ? offset ?" not in overview_sql
