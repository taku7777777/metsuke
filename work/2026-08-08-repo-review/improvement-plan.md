# 改善・洗練の実行計画

日付: 2026-08-09
上位: [review.md](review.md)(精査結果 P1〜P6)。本計画は各項目の実行方針と結果を記録する。

## 実行方針の要約

| # | 項目 | 方針 | 状態 |
|---|---|---|---|
| 1 | 未コミット差分のテーマ分割 | 当初 PR1/PR2/PR3 の3コミット化を試行 →(→ 下記1 で撤回)feature 1コミット+work 記録コミットへ squash | **完了**(`d152f38`・`a291998`) |
| 2 | views.sql の provider 規約明文化 | 適所は 07-views.md でなく 02-data-model.md §4 と判断し「provider の扱い(ビュー規約)」節を追加 | **完了**(`330a593`) |
| 3 | ingest.py derive 段切り出し | Codex(MCP)へ委譲。src/metsuke/derive.py へ機械的移動・挙動不変。ruff クリーン・全509テスト緑を独立検証 | **完了**(`c41dffa`) |
| 4 | スコープ境界 ADR | docs/adr/0013 を「状態: 提案」で起草(採否はユーザー判断) | **起草済み・承認待ち**(`8cfe9d4`) |
| 5 | Stage 7 実運用判定 | 実時間(〜2026-08-17)とユーザーの記録作業を要するため代行不能。準備状況を読み取り専用で点検し §5 へ記録 | **点検済み**(ブロッカー2件) |
| 6a | hook_event 全文 UNIQUE の hash 化 | **見送り**。現行で実害なし・既存DBのマイグレーション/rebuild検証コスト > 便益。次にこの表を触る変更へ相乗りする | 見送り |
| 6b | roadmap 完了 Stage の要約化 | **見送り**。受け入れ基準は当時の判断記録を兼ねており、圧縮先の容器選定(ADR/CHANGELOG)自体が文書方針の判断。単独の管理変更PRとして別途提案する | 見送り |

撤回の記録(1): PR1/PR2/PR3 の3コミット化は worktree 検証で**各中間時点が緑にならず撤回**した。
tests/fixtures/dashboard/ の golden が最終 viewmodel 出力を凍結しており、views.sql(PR1相当)を
先に入れると旧 fixture と5件不一致になる。取込→導出→表示が golden で契約結合している以上、
この feature は原子的に入れるのが正しい(テーマ分離の目的だった share-card との混在解消は達成)。
教訓: **golden fixture は「分割コミットの各時点も緑」という粒度要求と両立しない**。
分割PRにするなら fixture を各PR時点で再生成する運用が要る。

補足(3): PARSER_VERSION と normalize_model は derive 側(_derive_otel の行刻印)でも必要で、
ingest⇄derive の循環を避けるため config.py へ移した(ingest からの再インポートで外部参照は不変)。
配置の意味的純度より循環回避を優先した判断。cli.py が独自の TASK_LABELS タプルを持つ重複は
以前からの状態で、今回は触っていない(語彙の一元化は将来の候補)。

## 1. コミット分割の設計

分割線は codex 実装計画(plan.md)の PR 境界。views.sql は PR1/PR2 のハンクが混在する
ためハンク分割せず、導出の土台としてコミットAへ置く(分割の誤爆リスク > 粒度の便益)。

- **コミットA — codex: rollout 取込と単価仮定の土台**
  config.py / archiver.py / ingest.py / codex_ingest.py(新規) / ledger.py / schema.sql /
  views.sql / prices.json / cli.py(prices の is_assumed 表示) / doctor.py(codex_source 診断) /
  conftest.py / test_codex_ingest.py(新規) / fixtures/codex/(新規) / test_ingest.py /
  test_pricing.py / test_official_cost.py / test_config.py /
  docs: 02-data-model.md, SCHEMA.md, PRICES.md, 01-architecture.md
- **コミットB — codex: state.json と statusline へ provider 合算を通す**
  state.py / test_state.py / test_hotpath.py / docs/03-interfaces.md / README.md
- **コミットC — codex: dashboard・週次レポートへ provider 内訳を通す**
  report.py / viewmodel/* / dashboard/routes.py / dashboard2/* / frontend/* /
  scripts/gen_v2_fixture.py / fixtures/dashboard/* / test_report.py / test_viewmodel.py /
  test_dashboard2.py / test_stage5.py / claude/analyst-prompt.md
- 前置の work コミット: work/2026-08-03-codex-usage-ingest/(未追跡の検証記録)
- 後置の work コミット: 本ディレクトリ(review.md・本計画・点検結果)

検証: コミットA・Bの時点を `git worktree` で checkout し pytest 全実行。最終状態は
本ツリーで全実行(実施済み 509 passed を再確認)。失敗時は reset --soft で組み直す。

## 3. derive 切り出しの設計(Codex への依頼仕様)

- 新規 `src/metsuke/derive.py` へ次を**無改変で移動**: _derive_nudges / _derive_judgments /
  _derive_task_links / _derive_commits / _derive_otel / _derive_workflow_links /
  _derive_prompt_attribution と、これらだけが使う私的ヘルパ(_quarantine_judgment /
  _required / _commit_payload / _hook_prompt 等は使用箇所を確認して帰属)
- ingest.py 側は import と呼び出しのみ。PARSER_VERSION・取込本体は ingest.py に残す
- 公開シグネチャ・実行順・出力を変えない。受け入れ = 全テスト緑
  (rebuild 決定性・増分==rebuild ハッシュ一致を含む)

## 5. Stage 7 準備状況の点検結果(2026-08-09・読み取り専用)

判定プロトコル(04-roadmap「4週間の実運用判定プロトコル」)の前提を実台帳で点検した。

| 手順 | 前提 | 実測 | 判定 |
|---|---|---|---|
| 3 | nudge 観測率 | observability 49.4%(87件)。**ttl_prenotify は 30発中 観測0**(全件 rule_not_measured)。conversion 2.33%(43判定) | **観測率が先**(プロトコル明記どおり)。ttl_prenotify の観測述語が機能していない |
| 4 | task outcome 付与率 80%以上 | **label_coverage_cost 0.20%**(直近4週・コスト加重)。task active なし | **未達(実質未運用)**。`metsuke task start/finish` の習慣が無いままでは手順4は成立しない |
| 5 | ttl-review | continue_experiment(span 29d / active 29d)。expiry rebuild $377.32 = cache write の20.3%・$13.01/日 | 標本は充足。判定可能 |

**結論**: 2026-08-17 の判定は、(a) ttl_prenotify の観測述語を直す、(b) task 記録を
運用に載せる or 手順4を「task なしのマクロ比較」へ緩める判断をする、の2点を先に
片付けないと形式的に完走できない。(b) はユーザーの運用判断。

### 点検中の副次発見(2026-08-09 調査・修正実施)

1. **quarantine_7d = 3 → 原因確定・修正**: 3件はすべて同一セッション
   `019f8ecc-797d…` の **fork/resume 継続ファイル**(ファイル名 uuid は新規、
   `session_meta.payload.id` は元スレッド)。継続ファイルは共有プレフィックスの
   `token_count` を再記録しており(先頭イベントの累積 total が原本と完全一致)、
   現行のパス由来 ID では **98 requests が別スレッドとして計上済み**(session 行
   なしの孤児・プレフィックス分は二重計上)。修正: 識別子を `payload.id` 基準へ
   統一(プレフィックスは同一 request_id へ自動畳み込み)・PARSER_VERSION 18。
   **実台帳への反映には `metsuke rebuild` が必要**(ユーザー実行)。
   (→ 下記「訂正」で診断を大幅修正。ファイル種別・孤児・畳み込み効果の記述は誤り)

### 訂正(2026-08-09・rebuild 後の実測で判明)

rebuild 後も request 数が不変(41/21/36)だったため再調査した結果、**当初診断は誤り**:

- 3ファイルは fork/resume ではなく **subagent(thread_spawn)スレッド**。先頭に
  「自分の subagent meta(id=自分・parent=親)」、2枚目に「親セッションの echo」の
  **2枚の session_meta** を持つ。quarantine されていたのは無害な echo の方で、
  request の帰属は旧実装でも agent 行経由で最初から正しかった(「session 行なしの
  孤児」は agent 帰属の見誤り)。
- 親プレフィックスの再記録による二重計上は**実在する**が、識別子は新旧とも
  自スレッド基準のため今回の修正では畳み込まれない。実測規模:
  **40イベント・約$2.14(OpenAI 総額の0.2%)・対象 3/491 ファイル**(全491走査で
  同形状は他に無し)。識別子再設計(content-hash)で畳む価値はないと判断し、
  docs/02 に既知の限界として記載。対象形状が増えたら再設計する。
- 今回の修正の実効果: **quarantine 3件の解消**(echo を親 session upsert として
  吸収)・取込遅延検知の追加。meta_thread_id 機構は真の fork/resume 形状
  (1枚目が親 id の echo だけのファイル)が現れた場合への備えとして残す。
- コミット `589f357` のメッセージは当初の誤診(fork・孤児・畳み込み効果)を含む。
  履歴は書き換えず、本訂正と docs/02 を正とする。
- 教訓: rebuild 前後の**件数不変を確認して初めて**「修正が実データに効いた」と
  言える。fixture の緑は対象形状を再現できていない場合に無力(verification.md の
  知見の再確認)。診断はファイル実物の session_meta を全件見るまで確定しない。
2. **ledger_freshness_openai = fail(約15時間) → 誤警報と確定・修正**: 壁時計の
   provider 別鮮度は「利用が空いた」と「取込停止」を区別できない。provider 行は
   参考値(warn 止まり)へ緩め、代わりに本物の停止を検知する
   **取込遅延検知(rollout mtime が ledger 反映より30分先行で fail)** を
   doctor と state(statusline ⚠経路)へ追加。

## 6. 追記(2026-08-09・ユーザー指示による第2ラウンド)

- ADR 0013 は「受信・集約基盤は作らない」がユーザーの過去の選択の誤解と判明し、
  条件付き許容(必要性・価値・保守面積を個別 ADR で確定してから作ってよい)へ是正
  (`2a0bf16`)。
- 副次発見2件は調査の上で修正を実装(`589f357`・実装 Codex/レビュー Claude・513テスト緑)。
  **残タスク: 実台帳の fork 二重計上の遡及修正には `metsuke rebuild` の実行が必要**
  (writer lock と稼働中セッションの兼ね合いはユーザーが時機を選ぶ)。
