# 02 — データモデル: 捕捉・永続化・導出

## 1. 捕捉ソースと実地検証済みの事実（2026-07-27〜2026-08-04 実機調査）

| ソース | 検証済みの事実 | 役割 |
|---|---|---|
| **トランスクリプト** `~/.claude/projects/<proj>/<sid>.jsonl` | assistantレコードに `requestId`・`message.usage`（4種トークン＋ `cache_creation` の**5m/1h TTL別内訳**＋ `server_tool_use`・`service_tier`・`inference_geo`・`speed`）・`message.model` が存在。`parentUuid` ツリーは複数分岐を持つ。`version`・`gitBranch`・`cwd`・`promptId`・`slug` | **一次ソース** |
| **Codex rollout** `~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl` | `session_meta`・`turn_context`・`event_msg`を持ち、`token_count`の累積値と直近API呼出量、model/effort/approval policy、親threadを取得できる。台帳の識別子は先頭`session_meta.payload.id`基準で導出し、パス由来thread IDはアーカイブとファイル状態(`codex_thread_state`)のキーに限る。subagent(thread_spawn)のrolloutは「自分のsubagent meta+親セッションのecho」の**2枚のsession_meta**を持ち、親プレフィックスの`token_count`を再記録する(2026-08-09実測: 3/491ファイル)。echoは親sessionのupsertとして吸収する(旧実装はここでquarantineしていた)。再記録プレフィックスは現行識別子では畳み込まれず**約$2.14(OpenAI総額の0.2%)の既知の二重計上**として残る — 対象形状が増えなければ許容し、増えたら畳み込みを設計する。Claude Codeの`cleanupPeriodDays`相当の自動削除設定・実装はconfig・バイナリ文字列とも見当たらず、手動の`codex delete`だけが確認できた。導入日の2026-07-16から20日分の日付ディレクトリは欠けなく残るが、長期保持は未確認。上流で削除されてもarchiverの退避分はmetsukeに残る | **Codexの一次ソース** |
| **Codex OTel**（未採用） | 既定は無効で、`[otel] exporter = {otlp-http={endpoint=..., protocol=...}}`で有効化できる。`codex.sse_event`はmodel属性とトークン数を持ち、modelを持たないrolloutの`token_count`で必要な直前`turn_context`からの引き継ぎを省ける。`codex.api_request` / `codex.turn_ttft`はrolloutにないレイテンシを持つ。一方、`user.email` / `user.account_id`も乗るため、取り込むならcollector入口での属性除去が必須 | cache writeの解決にはならないため今回は未採用 |
| 同 `<sid>/subagents/agent-<17hex>.jsonl` + `agent-*.meta.json` | 全レコード `isSidechain:true`＋`agentId`。meta.json の `toolUseId` が親の Task tool_use ブロック `id` と一致（**個体識別＋親子リンクが確定的**）。親側 user レコードの `toolUseResult` に子の合計 usage | サブエージェント系譜 |
| 同 tool_use / tool_result | `tool_use.id` ↔ `tool_result.tool_use_id` の一致率100%＋`sourceToolAssistantUUID` で二重リンク | ツール往復の正確な連結 |
| 同 中断・エラー | user レコード `interruptedMessageId`。中断時はusageを保持する群とassistant行自体が無い群があり、`stop_reason=null`のoutput_tokensはプレースホルダ → 入力側は部分捕捉・出力側は欠損。APIエラーは `<synthetic>` model＋`isApiErrorMessage`（usage全ゼロ） | 未計上の部分回収 |
| 同 保持 | cleanup期間に上限があり、ローカル原本は恒久保存されない | **アーカイブ必須の根拠** |
| **hooks stdin JSON** | session_id / prompt_id / transcript_path / cwd 等。UserPromptSubmit は block・systemMessage・additionalContext 可（公式） | 時刻計測（待機・compaction）＋介入 |
| **statusline stdin JSON** | `cost.total_cost_usd`（クライアント推計）・`context_window.used_percentage` / `total_input_tokens` 等（公式）・`version` | context水位の時系列＋**第2コスト推定器**。version併記で context_window フィールドのバージョン間安定性を追跡 |
| **OTelタップ** | `api_request` / `api_error`に加え、`tool_decision`からtool_use単位の承認結果・sourceを取得し、`permission_mode_changed`からモード遷移を補完する。collector入口でprompt/tool入力・応答属性を削除 | 背景機能コスト・effort・リモートagent、および判定回数。判定2イベントにはトークン列がなく金額は得られない |
| **git** | post-commit hook → spool（コミット・変更行数を時刻とcwdで記録）。revert検出は「revertコミット＋同一ファイルの再修正」ヒューリスティック | 成果（outcome）と counter-metrics の分子 |
| **Anthropic Cost API**（**オプション。既定では未使用**） | 日次のtokens / web_search / code_execution実額（USD cents）を取得。Admin keyは環境変数だけから読み、全workspaceを含むレスポンスをimmutable snapshotとして無加工保存し、workspaceは取込時に絞る | tokens＋web_searchのUTC日次突合。code_executionは保存するが現行の残差対象外。**Admin APIは個人アカウント非対応、サブスクリプション利用では実額アンカーが原理的に存在しないため、既定の運用では同期しない。未同期時は`official_cost_daily`が空で`v_cost_reconciliation_daily`は0行になる（既定状態であり故障ではない）** |
| **手入力** | console.anthropic.com の月次実請求（`metsuke invoice`） | Cost APIを利用しない既定運用における月次アンカー |
| **単価表** | 公式pricing文書を出典URL・確認日つきSCD2で同梱。モデル/期間別のFast係数と `server_tool_use` 単価を別行管理し、UTCの日付で解決。`metsuke prices` で適用値を表示（更新手順は[PRICES.md](PRICES.md)） | API単価換算の利用量導出（定額購読の請求/上限ではない） |

## 2. 取込規則（正確さの生命線 — golden fixtureでテスト固定）

1. **デデュープ**: 1つのAPI応答が content block ごとに複数 assistant レコードへ分割され、
   **同一 `message.id`/`requestId` が同一 usage を複製保持**する（実運用サンプルでは大半が複数レコード）。
   `requestId`（無ければ `message.id`）単位で1行に正規化する。
2. **分岐（リトライ/rewind）**: parentUuid ツリーは分岐する。課金実績としては**全枝を保持**し、
   `ai-title` / `last-prompt` / `mode` / `attachment` / file-history系、および
   `started` / `result`は非課金メタデータとして台帳化せず、archive原本だけに保持する。
   `agent-name` / `custom-title` / `frame-link`も意図的に未取り込みとし、ラベリングへの
   活用は将来検討する。`pr-link`（`sessionId`×`prNumber`×`prRepository`）も同様に未取り込み。
   PR単位のコスト帰属に使える余地はあるが、既存の`work_task` / `task_prompt`との関係・
   1 PR対複数セッションの多対多・同一セッション内の重複出現の正規化を決める設計判断が要る。
   transcriptには残るため、設計後のrebuildで遡及して取り込める。
   `permission-mode`だけはAuto有効区間の分析に必要なため
   `permission_mode_event`へ保存する。未知の新形式は隔離する。
3. **サブエージェント連結**: `subagents/agent-*.jsonl` を `agentId` で個体登録し、
   `meta.json.toolUseId` → 親 Task tool_use で親子リンク。親側 `toolUseResult.usage` は照合用に保持。
4. **除外・隔離**: `<synthetic>`/usage全ゼロ行は除外フラグ付き保持。未知レコード型は quarantine 表へ
   生JSONごと退避（落とさない）。パーサは未知フィールドを素通し、`parser_version` を全行に刻む。
5. **系譜（lineage）**: `lineage_id = session_id × coalesce(agent_id,'main')`。
   キャッシュ恒等式・トレース木の単位。
6. **真のストリーム途中切断のみ output を信用しない**: `stop_reason` が null の中断行は
   output_tokens がストリーム開始時のプレースホルダ値のため **NULL化**する（原値は raw_ptr で
   遡れる）。`stop_reason` が立つ中断（ツール実行前後に着地）は課金確定済みの実数として温存する。
   `is_interrupted=1` はどちらも中断イベントの事実として記録する。`v_unaccounted` は参照先 request
   が丸ごと不在の集合のみを対象とするため、温存した output との二重計上は起きない。
7. **OTel行との重複計上禁止**: OTelタップ由来の行は、ローカル既知の session_id に一致すれば
   **enrichment のみ**（query_source/effort/cost_usd_sdk の付与）でコスト計上しない。
   計上するのは remote フラグ付き・トランスクリプト不在のもののみ。
8. **agentリクエストは因果帰属**（[ADR 0009](adr/0009-causal-prompt-attribution.md)）:
   `agent_id` 付き request の `prompt_id` は、agentレーン観測値（＝記録時点のmain
   アクティブプロンプト。走行中agentでは後続プロンプトへスライスされる）ではなく、
   **spawn 連鎖**（`agent.parent_tool_use_id → tool_call → 親request.prompt_id`）で確定する。
   プロンプト集計の意味は「この指示が引き起こした総コスト」。ネストagentは親から順に
   固定点まで解決。連鎖が辿れない場合のみ観測値を温存。`tool_call.prompt_id` は
   所属 request と常時同期。
9. **task-notification 擬似プロンプトは起点へ畳み込む**（[ADR 0010](adr/0010-notification-prompt-folding.md)）:
   本文が `<task-notification>` で始まるプロンプト（ハーネス注入・人間の入力ではない）に
   帰属した request は、通知本文の `<tool-use-id>` → tool_call 直接参照（第一経路）または
   `<task-id>` → agent → spawn 連鎖（フォールバック）でタスクの起点プロンプトへ再帰属する。
   両経路とも不能なら温存。prompt 行自体（text・ts）は残る（request 0件になるため
   集計・trace 表示からは消える）。

## 3. 永続化スキーマ（ledger.db — 事実のみ・全て永久保持）

**この節は概念モデル**（テーブルの全体像と役割）である。列レベルの正典は
[SCHEMA.md](SCHEMA.md) — 個々の列の意味・不変条件・NULL条件はそちらを参照する。

**導出金額は保存しない**。ただし「観測された金額の事実」（SDK推計 `cost_usd_sdk`・実請求
`billed_usd`）は事実として保存する — 保存しないのは自前計算の解釈だけ。

```sql
request(request_id PK, message_id, session_id, agent_id, lineage_id, prompt_id, ts,
        provider, model, input_tok, output_tok, reasoning_tok, cache_read_tok,
        cache_w5m_tok, cache_w1h_tok, cache_wunknown_tok, -- TTL別内訳＋TTL不明分（実在を確認済み）
        server_tool_use, service_tier, speed, geo,
        stop_reason, on_main_path, is_synthetic, is_interrupted,
        source,           -- transcript | otel（remoteはロードマップ未実装）
        parser_version, raw_path, query_source, effort, cost_usd_sdk, end_ts, api_duration_ms)
request_iteration(request_id, seq, kind /*message|advisor_message|fallback_message*/, model,
                   input_tok, output_tok, cache_read_tok, cache_w5m_tok, cache_w1h_tok,
                   PK(request_id,seq))     -- advisor/fallback利用量。top-level usageに含まれない
prompt(prompt_id PK, session_id, ts, text /*リダクション済み全文*/, interrupted_message_id, task_label)
tool_call(tool_use_id PK, request_id, session_id, agent_id, prompt_id, name, ts,
          is_error, result_bytes, file_path, lines_changed, result_ts, workflow_run_id)
          -- 本文は保存しない
tool_decision(tool_use_id PK, ts, session_id, prompt_id, tool_name, decision, source, tool_source)
          -- OTel一次。transcript一次のtool_callとはprovenanceを分離
agent(agent_id PK, session_id, agent_type, parent_tool_use_id, spawn_depth, resolved_model,
      workflow_run_id)
session(session_id PK, project, slug, git_branch, cc_version, first_ts, last_ts)
codex_thread_state(thread_id PK, model, effort, approval_policy, cwd, prompt_id)
          -- Codex取込時の値の持ち越しだけ。累積tokenや連番は持たない
permission_mode_event(session_id, ts, mode, raw_path, ts_source, src, from_mode, change_trigger,
                      PK(session_id,ts,mode))
hook_event(ts, kind, session_id, prompt_id, payload_json)  -- 待機時間・compaction時刻・context水位
otel_event(ts, kind, session_id, request_id, prompt_id, model, effort, query_source, speed,
           input_tok, output_tok, cache_read_tok, cache_creation_tok,
           cost_usd_sdk, duration_ms, error, status_code, dedup_key UNIQUE, raw_json)  -- タップ由来
-- 人間とAIの判断（spool経由・rebuildを生き残る）
marker(marker_id PK, ts_start, ts_end, category, hypothesis, expected_effect,
       verdict, verdict_ts, decided_by, saving_usd, saving_low_usd, saving_high_usd,
       saving_basis, verdict_note)
outcome(prompt_id, ts, label, lines_added, lines_removed, commits, source /*auto|manual*/,
        UNIQUE(prompt_id, ts, source))
nudge(rule, fired_ts, session_id, detail_json, followed, decided_ts,
      outcome /*followed|not_followed|unknown*/, outcome_reason, observed_json, experiment_group)
work_task(task_id PK, title, goal, category, project, ts_start, ts_end, status,
          outcome, quality_score, rework_minutes, note, created_by)
task_prompt(task_id, prompt_id UNIQUE, attached_ts, source, confidence)
roi_cost(cost_id PK, ts, kind, minutes, usd, note, source)
commit_event(sha PK, ts, repo, repo_path, branch, subject, insertions, deletions,
             files_json, prompt_id)        -- git post-commitセンサー由来
regime_event(ts, kind /*cc_version|model_new|price_change|config_change*/, detail)  -- 外生ショック台帳
-- 参照
price(model, valid_from, valid_to, in_usd, out_usd, cache_read_x, cache_w5m_x, cache_w1h_x,
      batch_x, fast_x, geo_us_x, source_url)     -- SCD2。gitのprices.jsonが原本
price_server_tool(tool, valid_from, valid_to, usd_per_unit, source_url)
invoice(month PK, billed_usd, note, ts)
official_cost_daily(starting_at, ending_at, workspace_id, cost_type, description,
                    model, token_type, context_window, inference_geo, service_tier,
                    amount_usd, observed_at)
-- 運用
quarantine(ts, src, reason, raw)
ingest_log(ts, manifest_pos, segments, records, quarantined, parser_version)
lineage_state(lineage_id PK, prompt_id)                          -- 取込内部状態
transcript_file_state(raw_path, generation, last_ts, PK(raw_path,generation))  -- 取込内部状態
meta(key PK, value)                                              -- 取込内部状態
```

`official_cost_daily` のworkspace絞り込みはCost API側では行えないため、snapshotのscopeと一致する行だけを
取込時に保存する。既定workspaceはCLI/configで`default`と指定し、scopeとDBでは`''`を正準表現とする。
現在のgroupingはinference geoを含まないため、公式仕様どおり`inference_geo`は常に空である。
Priority TierはCost APIの対象外で、code_executionとともに現行のtokens＋web_search突合から除外される。
このためPriority Tier利用時はofficial側が過小となり、残差が負に振れうる。Cost APIデータは
「typically appears within 5 minutes… though delays may occasionally be longer」であり、当日分は未確定なので
突合は最低1日遅らせる。

## 4. 導出（SQLビュー — git管理・保存しない）

### provider の扱い（ビュー規約）

ビューを追加・変更するときは、provider 横断か provider 固有かを**選んで明示**する:

1. **既定は provider 横断**。金額・件数の集計は全 provider を合算し、内訳が要る場面には
   provider 列または内訳ビュー（`v_daily_provider` 型）を添える。合算値の定義は変えない。
2. **provider 固有の機構に依存するビューは述語で明示的に絞る**。暗黙の全件走査で
   他 provider を混ぜない: `v_cache_identity` は `source='transcript'`（Anthropic の
   キャッシュ恒等式に OpenAI の prefix 自動キャッシュを乗せない）、
   `v_cost_reconciliation_daily` は `provider='anthropic'`（Cost API は Anthropic 実額のみ）。
3. **「全 request を一括で見る」健全性検知は片系の停止を隠す**。全体行に加えて
   provider 別の行（`ledger_freshness_<provider>` 等）を併設し、新ソースを足すときは
   既存チェックが provider 無差別になっていないかを個別に点検する
   （2026-08-03 の Codex 取込検証で確認した盲点。記録は
   `work/2026-08-03-codex-usage-ingest/verification.md`）。

### Codex計測の限界

- **cache writeは観測されていないが、記録漏れとは判定しない。** `cache_write_input_tokens`はCodex CLI 0.145.0で
  新設され、0.144.5の2,538イベントと0.144.6の4,561イベントにはフィールド自体がない。0.145.0では
  8,345イベント全件に存在するが全件0だった。さらに同一セッションのrolloutとCodex OTelを突合すると、
  input 18,249・cached 11,008・output 7・total 18,256が完全一致し、cache writeも両経路とも0だった。
  同じ応答で`cached_token_count=11008`とcache readは現に報告されているため報告経路自体は生きており、
  cache writeの0はCodex CLIの記録漏れではなく上流の値である。[OpenAI prompt caching guide](https://developers.openai.com/api/docs/guides/prompt-caching)は
  GPT-5.6以降のcache writeをuncached inputの1.25倍で課金し、implicit cachingがwriteを発生させるとするが、
  `auth_mode=Chatgpt`の購読利用で実際に課金されているかを確認する手段はない。このためAPI単価換算では
  write分を計上しない。仮に課金されていた場合の露出は、gpt-5.6-solのuncached input 50,516,655 tokenに
  対して最大$63.15（総額の5.6%）。当初は公式の一般論から「観測0＝記録漏れ」と推論したが観測経路を
  rolloutしか確かめておらず、2つ目のOTel経路でも0だったため「現行台帳は過小計上」との判断を訂正した。
- 272,000 token超の割増（input 2倍・output 1.5倍）は現行priceスキーマでは表現できない。ただし
  `model_context_window` は258,400、観測最大inputは253,271で、272,000超は0件だったため現行構成では発動しない。
- `codex-auto-review` の実モデルと単価は不明で、全requestの7.3%、uncached inputの20.5%を占める。
  最安の公開GPT-5.6変種`gpt-5.6-luna`（input $0.20/MTok、output $1.20/MTok、cache read 0.1倍）を
  **実額推定ではなく下限値**として仮定する。19日分はこの仮定で約$4.05だが、`gpt-5.6-sol`単価なら
  約$101.22で25倍の幅がある。price行の`is_assumed`をrequest費へ伝播し、health・state・CLI・dashboard・
  週次レポートでモデル名と仮定由来額を警告するため、価格が埋まっても仮定が確定値に見えることはない。
- MCP経由Codexは全415 session中266本あるが、Claude Codeのどのpromptが起点かは帰属していない。
  `parent_thread_id` は保存済みなので、将来の再導出で遡って解決できる。
- 識別子が `codex:<thread>:<累積total_tokens>` のため、同一スレッド識別子を共有する枝
  (真の fork/resume 形状が現れて `meta_thread_id` 機構が働いた場合)では、枝どうしが
  偶然同じ累積値を通過すると request_id が衝突し過小計上になりうる。発生は稀とみて許容する。
  subagent spawn の親プレフィックス再記録(約$2.14)は §1 のとおり畳み込まず既知の
  二重計上として扱う。

| ビュー | 定義の要点 |
|---|---|
| `v_request_cost` | トークン×price(SCD2をts解決)。5m/1h別書込単価・batch/fast/geo係数・server_tool_use を反映。未知モデルは**NULL**（ヘルスへ浮上）。仮定単価は`is_assumed_price`を保持し、確定値と区別する |
| `v_rollup_*` | prompt→request列→サブエージェント合算の全階層ロールアップ（trace/セッション/日次/週次） |
| `v_cache_identity` | 系譜内 lag() で `cache_read(n+1) − (cache_read(n)+cache_creation(n))` を検査。**許容誤差つき**（input端数1〜2tok・実測は≒）。破れの原因分類: `ttl_expiry / compaction / model_switch / config_change / clear_intentional / interruption / unknown`（compaction hook時刻・SessionStart設定ハッシュ・待機gap・中断ファクトと突合） |
| `v_pace` | 本日累積 vs 同曜日直近3週の同時刻中央値・着地予測。**ベースライン欠損時は「参考値なし」表示**（ゼロ除算やゴミ値を出さない）。日次境界は**ローカルタイム**（METRICS.md で確定・請求突合時のみUTC換算） |
| `v_task_efficiency` | work_task単位のprompt/request/agent費、経過、outcome、quality、rework。異なるcategoryを単純比較しない |
| `v_context_overhead` | **固定オーバーヘッド組成**: セッション初回リクエストの cache_creation からシステムプロンプト＋ツール定義＋CLAUDE.md/メモリ規模を推定し推移を追う（「使わないMCPを外す」=全セッションに効く最安レバーの計測） |
| `v_request_permission_mode` / `v_permission_mode_daily` | 各request時点の直近permission-modeをas-of join。Auto期間の**見えているrequest費**であり判定そのものの費用ではない。`unknown`は別モードではなく欠測（モードイベントを持たないsession）なので、Auto比率は「Autoのみ」を下限・「Auto＋unknown」を上限とする**帯**で読む。日次境界はUTCで、ローカル日の`v_daily`/statuslineとは直接突合しない。サブエージェントはjoinキーが`session_id`のため親のモードを継承する |
| `v_tool_decision_daily` | UTC日×permission_mode×decision×sourceの判定件数。`tool_decision.tool_use_id`→`tool_call.request_id`→`v_request_permission_mode`でモードを解決する。判定イベントにはトークン列がないため金額は算出しない |
| `v_cost_reconciliation_daily` | **オプション（既定では0行）。** 設定workspaceのCost API tokens＋web_search実額 − 同じUTC日のmetsuke同費目。正の値は未説明残差。code_execution、Cost API対象外のPriority Tier、外部MCP料金は除外。複数workspaceの過去行が残っても設定scopeだけを使い、ledger額を多重減算しない |
| `v_unaccounted` | 完全欠落中断の入力側下限に、同一モデルの出力p50/p90を別列で付ける。推定値は`v_daily`へ足さない |
| `v_api_error_exposure` | API errorを同一sessionの成功request費p50/p90でレンジ化。下限0で、請求されたとの断定ではない |
| `v_health` | 鮮度（ソース別）・取込ゼロ・quarantine件数・第2推定器乖離・未知モデル・**ラベルカバレッジ**（task_label未付与率・outcome欠落率）・orphan agent |
| `v_counter` | 過剰最適化の検知: 同一タスクの再試行率・revert率・上位モデル差し戻し率 |

## 5. 校正の二段分離プロトコル（月次）

実請求とのギャップ = 単価誤差 + 未計上（中断・背景・リモート欠落）+ TTL混在誤差 + server_tool_use。
これを混同して単価表を「校正」すると全履歴を誤った単価で汚染するため:

1. ギャップからまず `v_unaccounted` の推計を差し引く
2. 残差が閾値内（±5%目安。この閾値は**請求残差**用 — SDK推計との日常乖離監視±10%とは別物）の
   場合のみ price の SCD2 行として校正を追加（遡及再計算が自動で走る）
3. 超える場合は校正せず「説明不能残差」として v_health に計上し、原因調査タスクを起こす
