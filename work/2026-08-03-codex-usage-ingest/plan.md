# Codex 利用量計測 — 実装計画（確定版）

前提: [source-survey.md](source-survey.md) の実測。
確定した判断（2026-08-03・ユーザー選択）:

- **予算ゲージは provider 合算の総額1本**。`⛽$91.4/$260` のように両者を足して見る。
- **実装範囲は表示まで**（取込 → ビュー → state.json/statusline → dashboard → 週次レポート）。

## 方針

**新しいパイプラインを作らない。** archive → ingest → ledger → views → state.json という
既存の一本道に Codex を**第2のソースとして合流**させる。理由:

- `metsuke rebuild` の決定性・archive原本主義・single-writer という既存の保証を
  Codex 側にも無償で効かせられる。
- 「Claude Code で減った分が Codex へ移っただけ」を**同じ台帳の中で**見られる。
  別パイプラインだと合算が後付けになり、委譲による総コスト増を見逃す
  （`docs/claude-code-cost-optimization.md:683` の穴。実測で19日 $1,121.68 の規模）。

---

## PR1 — 取込（正確さのゲート）

### A. config（`config.py`）

- `CONFIG_KEYS` に `METSUKE_CODEX_SOURCE`（既定 `~/.codex/sessions`）と
  `METSUKE_CODEX_ENABLED`（既定 `1`）を追加。
- `codex_source_dir()` / `codex_enabled()` を追加。ディレクトリ不在なら黙って skip。

### B. archiver（`archiver.py`）

- `_iter_codex_source_files()`: codexルート下の `**/rollout-*.jsonl`。
- rel path は `__codex__/<YYYY/MM/DD/rollout-….jsonl>`
  （`__otel__/` の既存前例に倣う。`_path_context` の Claude 用パス解釈と衝突しない）。
- manifest の `kind` は `"codex"`（新種別）。`_archive_jsonl` をそのまま使う
  （増分バイト退避・generation bump・torn line 処理を再利用）。

### C. ingest（新規 `codex_ingest.py` ＋ `ingest.py` の分岐1箇所）

`ingest.run()` に `if entry["kind"] == "codex": codex_ingest.ingest_segment(...)` を足すだけ。
パーサ本体は別モジュールへ隔離し、`ingest.py`（1721行）をこれ以上太らせない。

#### C-1. 識別子は**必ずレコード内容から導出する**（最重要）

セグメントは `_archive_jsonl` の generation bump で**先頭から再取込されうる**。
連番カウンタを状態表に持つと、再取込のたびに別IDの行が増えて**黙って二重計上**する。
Claude Code 側は自然キー `requestId` があるためこの事故が原理的に起きない。
Codex にも自然キーがあるので、それを使う:

| ID | 導出式 | 実測での検証 |
|---|---|---|
| `request_id` | `codex:<thread_id>:<total_tokens_after>`<br>（採用イベント後の `total_token_usage.total_tokens`） | スレッド内衝突 **0件** / `total_tokens` 単調非減少 **違反0件** |
| `prompt_id` | `codex:<thread_id>:<user_message の timestamp>` | スレッド内 timestamp 衝突 **0件**（1802件中） |

`thread_id` = `session_meta.payload.id`（＝ファイル名の uuid）。

**この設計だとデデュープが自動的に成立する。** 重複発火した `token_count` は
`total_token_usage` が同一 → 同一 `request_id` → upsert が畳み込む。
`last_token_usage` も同値なので値も変わらない。**状態表に「前回の total」を持つ必要がない**
（持つと、先頭からの再取込時に全イベントが「前進していない」と誤判定されて全部落ちる）。

#### C-2. セグメント跨ぎの状態（値の持ち越しだけ）

`token_count` は model を持たないので直前の `turn_context` から引き継ぐが、
セグメント境界がその間に来る。**プロセス内メモリではなく DB に持つ**
（`lineage_state` の前例。増分と rebuild で結果が変わってはいけない）:

```sql
CREATE TABLE codex_thread_state (
    thread_id TEXT PRIMARY KEY,
    model TEXT, effort TEXT, approval_policy TEXT, cwd TEXT, prompt_id TEXT
);
```

**カウンタ類は一切置かない**（C-1 の理由）。

#### C-3. レコード写像

| record | 落とす先 |
|---|---|
| `session_meta` | `session`（`session_id=payload.session_id`, `project=basename(cwd)`, `git_branch=payload.git.branch`, `cc_version="codex/"+cli_version`, `provider='openai'`）。`payload.id != payload.session_id` なら加えて `agent`（`agent_id=payload.id`, `parent_tool_use_id=NULL`, `agent_type` は `source` の種別名, `resolved_model`） |
| `turn_context` | `codex_thread_state` を更新。加えて `permission_mode_event`（`mode=approval_policy`, `src='codex'`） |
| `event_msg/user_message` | `prompt`（`prompt_id` は C-1、text は `redact()` 経由） |
| `event_msg/token_count` | **`request` 1行**（C-1・C-4） |
| `response_item/custom_tool_call`・`function_call` | `tool_call`（`tool_use_id=call_id`, `name`, `ts`） |
| 同 `_output` | `tool_call.result_ts` / `is_error` / `result_bytes` |
| `event_msg/patch_apply_end` | `tool_call.lines_changed` / `file_path` |
| `event_msg/web_search_end` | `tool_call`（`name='web_search'`）。**`server_tool_use` には入れない** — `price_server_tool.web_search_requests` は Anthropic の $0.01 で、OpenAI の単価ではない |
| `event_msg/turn_aborted` | 直近 request の `is_interrupted=1` |
| `event_msg/context_compacted`・`compacted` | `hook_event(kind='PostCompact', session_id=thread_id)` |
| `reasoning` / `message` / `agent_message` / `world_state` / `task_started` / `task_complete` / `thread_settings_applied` / `sub_agent_activity` / `inter_agent_communication_metadata` | 既知だが非課金 → 明示的な無視リスト |
| 上記以外 | `quarantine`（既存規律。落とさない） |

#### C-4. トークン写像（**包含関係が Anthropic と逆**）

```
input_tok      = last.input_tokens - last.cached_input_tokens   # ← 引き算。間違えると21倍に膨らむ
cache_read_tok = last.cached_input_tokens
cache_w5m_tok  = last.cache_write_input_tokens                  # 実測では常に0
output_tok     = last.output_tokens                             # reasoning を含む
reasoning_tok  = last.reasoning_output_tokens                   # 新列
model / effort = codex_thread_state から
source         = 'codex'
provider       = 'openai'
```

### D. スキーマ（`schema.sql` ＋ `ledger.py` の ALTER 追記）

- `request`: `provider TEXT DEFAULT 'anthropic'`, `reasoning_tok INTEGER` を追加。
- `session`: `provider TEXT DEFAULT 'anthropic'` を追加。
- `codex_thread_state` 新設（取込内部状態。`transcript_file_state` と同格）。
- `PARSER_VERSION` を上げる。

### E. 単価（`prices.json`）

`gpt-5.6-sol` の実単価（[OpenAI pricing](https://developers.openai.com/api/docs/pricing)、
確認日 2026-08-03）は metsuke の price スキーマに**そのまま乗る**:

| 項目 | 実単価 | metsuke 表現 |
|---|---|---|
| input | $5.00 /1M | `in_usd: 5.0` |
| output | $30.00 /1M | `out_usd: 30.0` |
| cached input | $0.50 /1M | `cache_read_x: 0.1` |
| cache write | $6.25 /1M | `cache_w5m_x: 1.25` |
| batch / flex | 0.5x | `batch_x: 0.5` |
| fast | 2x | `fast_x: 2.0` |

`source_url` は上記、`checked_at: 2026-08-03`。

**`codex-auto-review` の行は作らない。** 単価が公開されていないため、
`docs/01-architecture.md` の「未知モデルはコストNULL＋statusline赤ドット
（暗黙のデフォルト単価で誤魔化さない）」に従う。結果として
`v_health.unknown_models` が fail し、`state.json.today.unknown_cost_requests` が立つ。
**予算ゲージを合算にした以上、この赤ドットが「ゲージが実態より低い」ことの唯一の告知になる**
ので、statusline 側でこの表示が生きていることを PR2 で確認する。

### F. 既存ビューへの影響（実地確認済み）

- `v_cache_identity` は `WHERE source='transcript'` を持つ → Codex（`source='codex'`）は
  **自動的に除外**される。OpenAI のprefix自動キャッシュは Anthropic の恒等式に乗らないので、
  この除外が正しい。**追加の変更は不要**（ただし回帰テストで固定する）。
- `_derive_prompt_attribution` の agent 伝播 UPDATE は `parent_tool_use_id` 経由の
  `tool_call` join を要求する。Codex の `agent` 行は `parent_tool_use_id=NULL` なので
  **no-op**。C-3 で入れた `prompt_id` を消さない（コード確認済み）。
- サブエージェント（guardian）スレッドは **134本すべてが自前の `user_message` を持つ**
  （計1088件）ので `prompt_id` が NULL になる行は出ず、`v_prompt_cost`
  （`WHERE prompt_id IS NOT NULL`）から 1104 request が落ちる事故は起きない。

### テスト（受け入れ基準）

`docs/04-roadmap.md` の「fixture 一致＝決定的ゲート」に倣う:

1. golden fixture: 実データから匿名化した Codex rollout を凍結。
   **重複 `token_count`・subagent（`parent_thread_id` 付き）・`turn_aborted`・
   compaction・`web_search_end` を含める**。
2. `Σ request.input_tok + Σ request.cache_read_tok == 最終 total_token_usage.input_tokens`
   かつ `Σ output_tok == total.output_tokens` を fixture で固定。
3. **generation bump の冪等性**: 同じスレッドを (a) 2セグメントに分割して取込 →
   (b) generation を上げて先頭から再取込 したとき、`request` の行数・内容が
   **(a) と完全一致**すること。※連番IDだとここで落ちる。
4. セグメント境界を `turn_context` と `token_count` の間に置いても、
   全 request に model が付くこと。
5. `metsuke rebuild` 後に全テーブル内容ハッシュが一致（既存 1-7 と同じゲート）。
6. Claude Code 側の既存 fixture の期待値が**1件も動かない**こと（回帰）。
7. `v_cache_identity` に Codex 行が1件も現れないこと。

---

## PR2 — ビューと常時視界（合算）

- `v_daily` / `v_rollup_*` に `provider` 別の内訳を足す（合算値は変えない）。
- `state.json` に provider 別内訳を追加。`today.cost_usd` などの既存キーは
  **合算値**（ユーザー選択）。契約は `docs/03-interfaces.md` を更新する。
- statusline: 合算ゲージ＋Codex内訳。`unknown_cost_requests` による赤ドットが
  `codex-auto-review` で正しく点くことをスモークで確認（PR1 §E）。
- 予算値 `METSUKE_BUDGET_*` の意味が「両プロバイダ合計の上限」に変わるので
  README と `docs/03-interfaces.md` に明記する。

## PR3 — 深掘りと定期

- dashboard: provider フィルタ／内訳列。
- 週次レポート・`metsuke today` / `week` に provider 内訳。
- README の対応状況テーブルを「Codex: 実装済み」へ更新。

---

## 確定した追加判断（2026-08-03・ユーザー選択）

- **予算は合算で $600/日**（`METSUKE_BUDGET_DAY=600`）。
  `METSUKE_BUDGET_WEEK=600` / `METSUKE_BUDGET_MONTH=2000` は据え置きのため未整合
  （実測は週 $2,624.76・月初来3日で $1,664.88）。
- **`codex-auto-review` は安価モデルとして仮定する。**
  実在する最安の GPT-5.6 変種 `gpt-5.6-luna`（in $0.20 / out $1.20 / cache_read 0.1x）を
  **実額推定ではなく下限値**として適用。19日分で約 $4.05（`gpt-5.6-sol` 単価なら約 $101.22 で25倍の幅）。
  `docs/01-architecture.md` の「暗黙のデフォルト単価で誤魔化さない」と衝突するため、
  price 行に `is_assumed` を持たせて request 費へ伝播し、
  `v_health.assumed_price_usage`（常時 warn）・state.json・CLI・dashboard・週次レポートで
  **仮定由来額とモデル名を明示**する。単価が埋まっても仮定が確定値に化けない構造にした。
- **cache write は「疑い」ではなく「確定した既知の欠損」**（下記の限界1を格上げ）。

## 計測の限界（ドキュメントに残すもの）

1. **cache write は観測できず、過小計上が起きている**（精査の結果、条件付きの疑いから格上げ）。
   根拠3点:
   - `cache_write_input_tokens` は **CLI 0.145.0 で新設**。0.144.5（2,538イベント）・
     0.144.6（4,561イベント）ではフィールド自体が無く、0.145.0 では
     **8,345イベント全件で存在するのに全件0**。
   - [OpenAI prompt caching guide](https://developers.openai.com/api/docs/guides/prompt-caching):
     GPT-5.6以降は cache write を uncached input の1.25倍で課金し `cache_write_tokens` で返す
     （GPT-5.6より前は無課金）。
   - Codex 同梱の OpenAI 公式資料
     `~/.codex/skills/.system/openai-docs/references/upgrading-to-gpt-5p6-sol.md`:
     implicit caching は最新 user/tool message 付近に managed breakpoint を置く
     ＝**毎ターン write が発生する**。監査項目に
     「token accounting that assumes reads only and ignores writes」を名指しで挙げている。

   露出額（gpt-5.6-sol・uncached input 50,516,655 tok）: 排他的解釈で**追加最大 $63.15**
   （総額の5.6%）。implicit caching の性質上**上限側に寄る**。加算解釈なら最大 $315.73 だが、
   価格表が Input と Cache writes を別項目で並べるため排他的解釈を採る。**この解釈差は未解決**。
   生APIレスポンスはローカルに残っていない（`~/.codex/log/` はログイン記録のみ）。
   `v_health.openai_cache_write_missing`（warn）で告知し、非ゼロ write が観測されたら自動で消える。
2. **272K超の割増（input 2x / output 1.5x）は price スキーマで表現できない。**
   ただし `model_context_window` が 258,400 で、観測された最大 input は **253,271**
   （272,000超は0件）なので、現行構成では発動しえない。モデル/窓が変わったら再検討する。
3. **`codex-auto-review` は単価不明**（全 request の 7.3%・uncached input の 20.5%）。
   金額は NULL のまま量だけ計上する。
4. **MCP経由の Codex を Claude Code のプロンプトへ帰属させていない。**
   `session_meta.source=="mcp"` かつ `cwd`・時刻で親プロンプトへ寄せれば
   「この指示の総コスト」がプロバイダ横断で出せるが、多対多の正規化に設計判断が要るため
   本件では対象外。`parent_thread_id` は保存済みなので後から遡って解決できる。
