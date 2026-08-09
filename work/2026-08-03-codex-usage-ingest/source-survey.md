# Codex 利用量の計測 — データソース実地調査

調査日: 2026-08-03 / 対象: `~/.codex/sessions/**/rollout-*.jsonl`（415ファイル、Codex CLI 0.145.0）

## 1. ファイル配置と識別

```
~/.codex/sessions/YYYY/MM/DD/rollout-<ISO8601>-<thread_uuid>.jsonl
```

Claude Code の `~/.claude/projects/<proj>/<sid>.jsonl` と同じく **append-only JSONL**。
1行 = `{timestamp, type, payload}`。archiver の増分バイト退避がそのまま使える。

## 2. レコード型の分布（全415ファイル）

| type / payload.type | 件数 | metsuke での役割 |
|---|---|---|
| `event_msg` / `token_count` | 15143 | **一次: 利用量（request）** |
| `response_item` / `reasoning` | 14899 | 非課金メタ（usage は token_count 側に含まれる） |
| `response_item` / `custom_tool_call`(+`_output`) | 10988 各 | tool_call |
| `response_item` / `message` | 7938 | 会話本文 |
| `event_msg` / `agent_message` | 4635 | 応答本文（表示用） |
| `event_msg` / `patch_apply_end` | 3322 | ファイル変更（outcome の分子候補） |
| `response_item` / `function_call`(+`_output`) | 2246 各 | tool_call（MCP系） |
| `turn_context` | 1837 | **model / effort / approval_policy / sandbox / cwd** |
| `event_msg` / `user_message` | 1798 | prompt |
| `event_msg` / `task_started` / `task_complete` | 1795 / 1783 | ターン境界 |
| `event_msg` / `thread_settings_applied` | 1011 | 設定変更 |
| `world_state` | 487 | 非課金メタ |
| `session_meta` | 418 | **session / agent 登録** |
| `event_msg` / `web_search_end` | 75 | server_tool_use 相当 |
| `event_msg` / `context_compacted` + `compacted` | 46 各 | compaction 時刻 |
| `event_msg` / `turn_aborted` | 8 | 中断 |
| `event_msg` / `sub_agent_activity` | 8 | サブエージェント |
| `inter_agent_communication_metadata` | 8 | `{"trigger_turn":true}` のみ。情報量なし |

## 3. 利用量: `event_msg/token_count`（最重要）

```json
{"timestamp":"...","type":"event_msg","payload":{"type":"token_count",
 "info":{
   "total_token_usage":{"input_tokens":920025,"cached_input_tokens":815616,
                        "cache_write_input_tokens":0,"output_tokens":11153,
                        "reasoning_output_tokens":1811,"total_tokens":931178},
   "last_token_usage":{...同形。直近1リクエスト分...},
   "model_context_window":258400},
 "rate_limits":{"primary":{"used_percent":47.0,"window_minutes":10080,"resets_at":...},
                "plan_type":"prolite","credits":{...}}}}
```

### 実測で確定した不変条件

- `total_tokens == input_tokens + output_tokens`（全件成立）。
  `reasoning_output_tokens ⊆ output_tokens`、`cached_input_tokens ⊆ input_tokens`
  （OpenAI 慣習。Anthropic 系の「input と cache_read が排他」とは**逆**）。
- **`Σ last_token_usage == 最終 total_token_usage`**（415ファイル中345で厳密一致）。
- 不一致の64ファイルは全て **`last_token_usage` の重複発火**が原因。
  `task_complete` 直前などで、直前と**完全に同一の** `last`/`total` を持つ
  `token_count` がもう1回出る。
- **重複発火には2つの形がある**（後者は初回調査で見落とし、取込実装の突合で発覚）:
  - (a) `last` も `total` も直前と**完全同一**
  - (b) `total` は直前と同一だが `last` が**全フィールド0**（全15268イベント中 **46件**）

  (b) は `total_tokens` をキーにすると直前の実測値と同じIDに落ちるため、
  **後勝ちの upsert だと実測値がゼロで潰される**。実際に uncached input 876,851 tok /
  output 46,861 tok（約0.7%・$6相当）が消えた。
  **`last_token_usage` の5項目が全て0のレコードを捨てる**という状態を持たない局所判定で
  完全に解消する（衝突 46件 → 0件、ゼロ以外で衝突するケースは0件）。
- **デデュープ規則**: `total_token_usage` が前イベントから**増えていない**
  `token_count` を捨てる。この規則を適用すると:
  - 一致 15045件 / **不一致 0件** / 重複破棄 102件 / **負のデルタ 0件**
  - すなわち「total のデルタ」と「last_token_usage」が**完全に一致**する。
  - compaction による total リセットは**観測されず**（負デルタ0件）。
- `cache_write_input_tokens` は 0 または欠落のみ（**非0は1件も無い**）。
  OpenAI のプロンプトキャッシュは書き込み無課金という前提と整合。

### 全期間の実測合計（重複除去後）

| 項目 | トークン |
|---|---|
| input_tokens（cached込み） | 1,389,550,721 |
| cached_input_tokens | 1,326,388,608 |
| **uncached input**（= 差分） | **63,162,113** |
| output_tokens（reasoning込み） | 8,043,261 |
| reasoning_output_tokens | 2,377,920 |

モデル別:

| model | requests | input | cached | output |
|---|---|---|---|---|
| `gpt-5.6-sol` | 14042 | 1,315,966,764 | 1,265,581,056 | 7,967,844 |
| `codex-auto-review` | 1104 | 78,197,907 | 65,258,624 | 112,547 |

`codex-auto-review` は guardian サブエージェント（承認レビュー）専用モデル。
**リクエスト数の7%・input の5.6% を占める**ため無視できない。

## 4. セッションとサブエージェントの同定

`session_meta.payload`:

**1つの rollout ファイルに `session_meta` が2つ入ることがある**（実測3ファイル）。
`thread_spawn` サブエージェントのファイルは、自分の `session_meta` のあとに
**親スレッドの `session_meta`**（`payload.id` = 親のID）も持つ。
「ファイル名の uuid == `payload.id`」を不変条件として例外にすると誤検知で quarantine が出る。

| フィールド | main | subagent |
|---|---|---|
| `id` | スレッド自身のID（**ファイル名の uuid と一致**） | 同左（親とは別値） |
| `session_id` | `id` と同値 | **親（ルート）のID** |
| `parent_thread_id` | 無し | 親のID |
| `thread_source` | 無し | `"subagent"` |
| `source` | `"mcp"` / `"cli"` / `"exec"` | `{"subagent":{"other":"guardian"}}` または `{"subagent":{"thread_spawn":{...}}}` |

→ **`agent_id = payload.id`（`id != session_id` のとき）、`session_id = payload.session_id`**
で metsuke の `lineage_id = session × agent` にそのまま乗る。

その他: `cwd`・`cli_version`・`originator`・`model_provider`・`git.{commit_hash,branch}`。

`source` の分布: `mcp` 266 / `{subagent:guardian}` 133 / `cli` 11 / `exec` 5 /
`{subagent:thread_spawn}` 3。
**mcp が最多** = Claude Code から MCP 経由で委譲した分。
これは `docs/claude-code-cost-optimization.md:683` が
「委譲先の費用はledgerに現れない」と書いた**まさにその穴**にあたる。

## 5. `turn_context`（リクエスト属性の供給元）

`model`・`effort`（low/medium/high/xhigh/max/ultra）・`approval_policy`
（on-request/never/…）・`sandbox_policy`・`cwd`・`workspace_roots`・`personality`。
`token_count` 自体は model を持たないので、**直前の `turn_context` から引き継ぐ**必要がある。

## 6. 単価

`~/.codex/models_cache.json` に価格情報は**無い**（slug・説明・effort一覧・service_tier のみ）。
`gpt-5.6-sol` / `codex-auto-review` の USD 単価は外部から入れるしかない。

`rate_limits.plan_type: "prolite"` = 定額購読。Claude Max と同じく
**実請求のアンカーが原理的に存在しない**ので、metsuke 既定の
「API単価換算の利用量導出」（`docs/02-data-model.md` 単価表の行）と同じ扱いになる。

## 7. 既存スキーマへの写像（要点）

| Codex | metsuke `request` 列 | 注意 |
|---|---|---|
| `input_tokens - cached_input_tokens` | `input_tok` | **引き算が必要**（包含関係が逆） |
| `cached_input_tokens` | `cache_read_tok` | |
| `cache_write_input_tokens` | `cache_w5m_tok` | 常に0。OpenAIはキャッシュ書込無課金 |
| `output_tokens` | `output_tok` | reasoning を含む |
| `reasoning_output_tokens` | **列が無い** | 新列 `reasoning_tok` が要る |
| `turn_context.model` | `model` | |
| `turn_context.effort` | `effort` | 既存列がそのまま使える |
| — | `request_id` | 合成: `codex:<thread_id>:<seq>` |
| — | `source` | `'codex'`（既存は transcript / otel） |
| — | `provider` | **新列**。既存行は `'anthropic'`、Codexは `'openai'` |
