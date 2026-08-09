"""Codex rollout golden-fixture and determinism gates."""

import hashlib
import json
import os
import shutil
from pathlib import Path

import pytest

from metsuke import archiver, codex_ingest, ingest, ledger


FIXTURES = Path(__file__).with_name("fixtures") / "codex"
MAIN_ID = "11111111-1111-4111-8111-111111111111"
SUB_ID = "22222222-2222-4222-8222-222222222222"
FORK_ID = "33333333-3333-4333-8333-333333333333"


@pytest.fixture()
def codex_env(tmp_path, monkeypatch):
    home = tmp_path / "metsuke-home"
    claude = tmp_path / "claude-projects"
    codex = tmp_path / "codex-sessions"
    claude.mkdir()
    codex.mkdir()
    monkeypatch.setenv("METSUKE_HOME", str(home))
    monkeypatch.setenv("METSUKE_SOURCE", str(claude))
    monkeypatch.setenv("METSUKE_CODEX_SOURCE", str(codex))
    monkeypatch.setenv("METSUKE_CODEX_ENABLED", "1")
    return codex


def _rollout_path(root: Path, thread_id: str) -> Path:
    return root / "2026" / "08" / "03" / f"rollout-2026-08-03T00-00-00-{thread_id}.jsonl"


def _install_fixtures(root: Path) -> tuple[Path, Path]:
    main = _rollout_path(root, MAIN_ID)
    subagent = _rollout_path(root, SUB_ID)
    main.parent.mkdir(parents=True)
    shutil.copyfile(FIXTURES / "rollout-main.jsonl", main)
    shutil.copyfile(FIXTURES / "rollout-subagent.jsonl", subagent)
    return main, subagent


def _request_rows(conn):
    return [tuple(row) for row in conn.execute("SELECT * FROM request ORDER BY request_id")]


def _facts_hash(conn) -> str:
    """Hash every deterministic ledger table; ingest_log alone contains wall time."""
    digest = hashlib.sha256()
    tables = [
        row[0]
        for row in conn.execute(
            """SELECT name FROM sqlite_schema
               WHERE type='table' AND name NOT LIKE 'sqlite_%' AND name!='ingest_log'
               ORDER BY name"""
        )
    ]
    for table in tables:
        digest.update(table.encode())
        rows = sorted(repr(tuple(row)) for row in conn.execute(f'SELECT * FROM "{table}"'))
        for row in rows:
            digest.update(row.encode())
    return digest.hexdigest()


def test_codex_golden_fixture_mapping_and_token_totals(codex_env):
    _install_fixtures(codex_env)

    archived = archiver.run()
    assert archived.files_seen == 2
    entries = archiver.manifest_entries()
    assert {entry["kind"] for entry in entries} == {"codex"}
    assert {entry["path"] for entry in entries} == {
        f"__codex__/2026/08/03/rollout-2026-08-03T00-00-00-{MAIN_ID}.jsonl",
        f"__codex__/2026/08/03/rollout-2026-08-03T00-00-00-{SUB_ID}.jsonl",
    }

    conn = ledger.connect()
    stats = ingest.run(conn)
    assert stats.quarantined == 0
    requests = {row["request_id"]: row for row in conn.execute("SELECT * FROM request")}
    assert set(requests) == {
        f"codex:{MAIN_ID}:110",
        f"codex:{MAIN_ID}:165",
        f"codex:{MAIN_ID}:200",
        f"codex:{SUB_ID}:33",
    }
    first = requests[f"codex:{MAIN_ID}:110"]
    assert (first["input_tok"], first["cache_read_tok"], first["output_tok"]) == (20, 80, 10)
    assert first["reasoning_tok"] == 4
    assert first["provider"] == "openai" and first["source"] == "codex"
    assert first["model"] == "gpt-5.6-sol" and first["effort"] == "medium"
    assert requests[f"codex:{MAIN_ID}:165"]["is_interrupted"] == 1
    assert requests[f"codex:{MAIN_ID}:200"]["is_interrupted"] == 0
    assert requests[f"codex:{SUB_ID}:33"]["prompt_id"] == (
        f"codex:{SUB_ID}:2026-08-03T00:01:02Z"
    )
    assert requests[f"codex:{SUB_ID}:33"]["agent_id"] == SUB_ID

    for thread_id, final_input, final_output in ((MAIN_ID, 180, 20), (SUB_ID, 30, 3)):
        row = conn.execute(
            """SELECT SUM(input_tok + cache_read_tok),SUM(output_tok)
               FROM request WHERE request_id LIKE ?""",
            (f"codex:{thread_id}:%",),
        ).fetchone()
        assert tuple(row) == (final_input, final_output)

    session = conn.execute("SELECT * FROM session WHERE session_id=?", (MAIN_ID,)).fetchone()
    assert session["project"] == "example-project"
    assert session["cc_version"] == "codex/0.145.0"
    assert session["provider"] == "openai"
    agent = conn.execute("SELECT * FROM agent WHERE agent_id=?", (SUB_ID,)).fetchone()
    assert agent["session_id"] == MAIN_ID and agent["parent_tool_use_id"] is None
    assert agent["agent_type"] == "guardian"
    assert agent["resolved_model"] == "codex-auto-review"

    state_columns = [row[1] for row in conn.execute("PRAGMA table_info(codex_thread_state)")]
    assert state_columns == [
        "thread_id",
        "model",
        "effort",
        "approval_policy",
        "cwd",
        "prompt_id",
        "meta_thread_id",
    ]
    state = conn.execute(
        """SELECT model,effort,approval_policy,cwd,prompt_id,meta_thread_id
           FROM codex_thread_state WHERE thread_id=?""",
        (MAIN_ID,),
    ).fetchone()
    assert tuple(state) == (
        "gpt-5.6-sol",
        "medium",
        "on-request",
        "/workspace/example-project",
        f"codex:{MAIN_ID}:2026-08-03T00:00:12Z",
        MAIN_ID,
    )

    patch = conn.execute("SELECT * FROM tool_call WHERE tool_use_id='call-main-1'").fetchone()
    assert patch["name"] == "exec_command" and patch["lines_changed"] == 2
    assert patch["file_path"] == "/workspace/example-project/src/example.py"
    assert patch["is_error"] == 0 and patch["result_bytes"] > 0
    web = conn.execute("SELECT * FROM tool_call WHERE tool_use_id='search-main-1'").fetchone()
    assert web["name"] == "web_search"
    assert conn.execute("SELECT COUNT(*) FROM price_server_tool").fetchone()[0] == 2
    failed = conn.execute("SELECT * FROM tool_call WHERE tool_use_id='call-sub-1'").fetchone()
    assert failed["is_error"] == 1
    assert conn.execute(
        "SELECT COUNT(*) FROM permission_mode_event WHERE src='codex'"
    ).fetchone()[0] == 1
    assert conn.execute(
        "SELECT DISTINCT mode FROM permission_mode_event WHERE src='codex'"
    ).fetchone()[0] == "on-request"
    assert conn.execute(
        "SELECT permission_mode FROM v_request_permission_mode WHERE request_id=?",
        (f"codex:{SUB_ID}:33",),
    ).fetchone()[0] == "on-request"
    compact = conn.execute(
        "SELECT kind,session_id FROM hook_event WHERE kind='PostCompact'"
    ).fetchone()
    assert tuple(compact) == ("PostCompact", MAIN_ID)

    assert conn.execute(
        "SELECT COUNT(*) FROM v_cache_identity WHERE request_id LIKE 'codex:%'"
    ).fetchone()[0] == 0
    assert conn.execute(
        "SELECT is_assumed FROM price WHERE model='codex-auto-review'"
    ).fetchone()[0] == 1
    conn.close()


def test_codex_generation_bump_is_idempotent_and_state_crosses_segments(codex_env):
    main = _rollout_path(codex_env, MAIN_ID)
    main.parent.mkdir(parents=True)
    lines = (FIXTURES / "rollout-main.jsonl").read_text().splitlines(keepends=True)
    main.write_text("".join(lines[:2]))

    archiver.run()
    conn = ledger.connect()
    ingest.run(conn)
    assert conn.execute(
        "SELECT model FROM codex_thread_state WHERE thread_id=?", (MAIN_ID,)
    ).fetchone()[0] == "gpt-5.6-sol"

    with main.open("a") as handle:
        handle.write("".join(lines[2:]))
    archiver.run()
    ingest.run(conn)
    before = _request_rows(conn)
    assert before and all(row is not None for row in before)
    assert conn.execute(
        "SELECT COUNT(*) FROM request WHERE model IS NULL"
    ).fetchone()[0] == 0

    replacement = main.with_suffix(".replacement")
    replacement.write_text("".join(lines))
    os.replace(replacement, main)
    archived = archiver.run()
    assert archived.generations_bumped == 1
    ingest.run(conn)
    assert _request_rows(conn) == before
    conn.close()


def test_codex_fork_uses_meta_identity_and_deduplicates_shared_prefix(codex_env):
    main = _rollout_path(codex_env, MAIN_ID)
    fork = _rollout_path(codex_env, FORK_ID)
    main.parent.mkdir(parents=True)
    shutil.copyfile(FIXTURES / "rollout-main.jsonl", main)
    shutil.copyfile(FIXTURES / "rollout-fork.jsonl", fork)

    archiver.run()
    conn = ledger.connect()
    stats = ingest.run(conn)

    assert stats.quarantined == 0
    request_ids = {
        row[0]
        for row in conn.execute(
            "SELECT request_id FROM request WHERE source='codex' ORDER BY request_id"
        )
    }
    assert request_ids == {
        f"codex:{MAIN_ID}:110",
        f"codex:{MAIN_ID}:165",
        f"codex:{MAIN_ID}:200",
        f"codex:{MAIN_ID}:210",
    }
    assert conn.execute(
        "SELECT COUNT(*) FROM session WHERE provider='openai'"
    ).fetchone()[0] == 1
    assert conn.execute(
        "SELECT COUNT(*) FROM request WHERE session_id=?", (MAIN_ID,)
    ).fetchone()[0] == 4
    fork_state = conn.execute(
        "SELECT meta_thread_id FROM codex_thread_state WHERE thread_id=?", (FORK_ID,)
    ).fetchone()
    assert fork_state[0] == MAIN_ID

    before_requests = _request_rows(conn)
    before_sessions = [
        tuple(row) for row in conn.execute("SELECT * FROM session ORDER BY session_id")
    ]
    replacement = fork.with_suffix(".replacement")
    shutil.copyfile(FIXTURES / "rollout-fork.jsonl", replacement)
    os.replace(replacement, fork)
    assert archiver.run().generations_bumped == 1
    ingest.run(conn)
    assert _request_rows(conn) == before_requests
    assert [
        tuple(row) for row in conn.execute("SELECT * FROM session ORDER BY session_id")
    ] == before_sessions
    conn.close()


def test_codex_meta_identity_crosses_segment_boundary(codex_env):
    path = _rollout_path(codex_env, FORK_ID)
    path.parent.mkdir(parents=True)
    lines = (FIXTURES / "rollout-fork.jsonl").read_text().splitlines(keepends=True)
    path.write_text(lines[0])

    archiver.run()
    conn = ledger.connect()
    ingest.run(conn)
    with path.open("a") as handle:
        handle.write("".join(lines[1:4]))
    archiver.run()
    stats = ingest.run(conn)

    assert stats.quarantined == 0
    request = conn.execute("SELECT * FROM request").fetchone()
    assert request["request_id"] == f"codex:{MAIN_ID}:110"
    assert request["session_id"] == MAIN_ID
    assert conn.execute(
        "SELECT meta_thread_id FROM codex_thread_state WHERE thread_id=?", (FORK_ID,)
    ).fetchone()[0] == MAIN_ID
    conn.close()


def test_codex_same_segment_replay_keeps_request_hash(codex_env):
    _install_fixtures(codex_env)
    archiver.run()
    conn = ledger.connect()
    ingest.run(conn)
    before = _request_rows(conn)
    main_entry = next(
        entry
        for entry in archiver.manifest_entries()
        if entry["path"].endswith(f"{MAIN_ID}.jsonl")
    )

    codex_ingest.ingest_segment(
        conn,
        main_entry,
        ingest.IngestStats(),
        ledger.known_models(conn),
        parser_version=ingest.PARSER_VERSION,
    )

    assert _request_rows(conn) == before
    interrupted = [
        row["request_id"]
        for row in conn.execute(
            "SELECT request_id FROM request WHERE is_interrupted=1 ORDER BY request_id"
        )
    ]
    assert interrupted == [f"codex:{MAIN_ID}:165"]
    conn.close()


def test_codex_rebuild_reproduces_all_deterministic_tables(codex_env):
    _install_fixtures(codex_env)
    archiver.run()
    conn = ledger.connect()
    ingest.run(conn)
    expected = _facts_hash(conn)
    conn.close()

    ingest.rebuild()
    rebuilt = ledger.connect_readonly()
    assert _facts_hash(rebuilt) == expected
    rebuilt.close()


def test_unknown_codex_record_is_redacted_and_quarantined(codex_env):
    path = _rollout_path(codex_env, MAIN_ID)
    path.parent.mkdir(parents=True)
    session = {
        "timestamp": "2026-08-03T00:00:00Z",
        "type": "session_meta",
        "payload": {
            "id": MAIN_ID,
            "session_id": MAIN_ID,
            "cwd": "/workspace/example-project",
            "cli_version": "0.145.0",
            "source": "cli",
        },
    }
    unknown = {
        "timestamp": "2026-08-03T00:00:01Z",
        "type": "future_record",
        "payload": {"secret": "sk-proj-" + "q" * 32},
    }
    path.write_text(json.dumps(session) + "\n" + json.dumps(unknown) + "\n")
    archiver.run()
    conn = ledger.connect()
    stats = ingest.run(conn)
    assert stats.quarantined == 1
    row = conn.execute("SELECT reason,raw FROM quarantine").fetchone()
    assert "unknown Codex record type" in row["reason"]
    assert "sk-proj-" not in row["raw"] and "[REDACTED" in row["raw"]
    conn.close()


def test_codex_config_disable_and_missing_directory_are_quiet(codex_env, monkeypatch):
    _install_fixtures(codex_env)
    monkeypatch.setenv("METSUKE_CODEX_ENABLED", "0")
    assert archiver.run().files_seen == 0

    monkeypatch.setenv("METSUKE_CODEX_ENABLED", "1")
    monkeypatch.setenv("METSUKE_CODEX_SOURCE", str(codex_env / "missing"))
    assert archiver.run().files_seen == 0
