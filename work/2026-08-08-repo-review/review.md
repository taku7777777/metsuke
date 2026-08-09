# リポジトリ精査 — 課題設定・構成・解決方法の妥当性評価

日付: 2026-08-08
対象: 作業ツリー(feat/cc-cost-peek-share-card ブランチ・未コミット差分49ファイルを含む)
方法: docs 全体(00〜09・ADR・open-questions)の精読と、src/scripts/tests/frontend の構造精査

## 1. 課題設定の妥当性 — 妥当。定義の鋭さが最大の資産

解決したい課題は「コーディングエージェントのLLMコストが行動(セッション運用・委任・
モデル選択・依頼の仕方)にフィードバックされない」こと。以下の点で課題設定は堅い。

- 目的関数を「行動変容」と明示し、**「見たが行動が変わらない」を失敗と定義**(00-vision)。
  可視化ツールが自己目的化する典型的失敗モードを、counter-metrics(手戻り率・差し戻し率)と
  ROI撤退基準(2四半期赤字で Stage 2 へ縮退)で構造的に防いでいる。
- 一次ソース選定(トランスクリプト > OTel)が実地検証に基づき、「30日で消える」制約から
  Stage 0 = アーカイブ最優先という順序を正しく導いている。
- 非目標(Grafana系・既製LLM可観測性・厳密統計・自動介入)の棄却理由が明文。

## 2. 構成の妥当性 — 設計原則と実装が一致している

確認できた強み:

1. **事実のみ永続化+読み出し時導出(SCD2)**: PARSER_VERSION=17 まで遡及再計算を
   実際に繰り返しており(Q5/Q13/Q14 の規則改訂が全履歴へ反映)、設計が「回っている」。
2. **ホットパス契約のテスト強制**: statusline/hook は subprocess 実測+jq fork数シム
   (tests/test_hotpath.py:289)で退行検知。fail-open 側スクリプト(statusline.sh 等)だけが
   意図的に set +e、インストーラ側は set -euo pipefail という使い分けも一貫。
3. **沈黙故障対策の多重化**: quarantine・ソース別鮮度・第2推定器・golden fixture・
   CI(ruff/pytest/shell構文/plist検証/frontendバンドル drift 検査)。
4. **dashboard 三層は重複ではなく層分離**: dashboard/(HTTP基盤・auth・reader)+
   dashboard2/(JSON API+シェル, 156行)+viewmodel/ 共有。frontend はビルド成果物を
   事前コミットし利用側 node 不要(ADR 0012 どおり)。
5. **判断の記録運用**: ADR 12本・open-questions の決着履歴に誤診の訂正まで残る
   (Q16「誤診と判明」、Codex cache write の推論撤回)。一人保守の前提で最も効く資産。

## 3. 改善・洗練すべき箇所(優先順)

### P1: 中核仮説の検証がツール整備に遅行している(戦略)
Stage 6 で trace HTML に FB 6ラウンド、Stage 8→9 で dashboard を作り直した一方、
J8(nudge conversion)・ROI の実測判定は 2026-08-17 以降に未着手のまま。
vision の定義に照らすと、**次に投資すべきは新機能ではなく Stage 7 の4週間実運用
プロトコルの完走**(task outcome 付与率80%・nudges unknown率・ttl-review)。
提示層の磨き込みは「見たが行動が変わらない」リスクをむしろ高める段階にある。

### P2: 未コミット差分のテーマ混在(進行中作業)
ブランチ名は feat/cc-cost-peek-share-card だが、作業ツリーの実体は Codex プロバイダ
一般化(request/session への provider 列・reasoning_tok・price.is_assumed・
codex_thread_state・codex_ingest.py 未追跡)。テスト・文書は同時更新されており作法は
良いが、**テーマ別にコミットを分割**しないとレビュー可能性と revert 可能性が落ちる。

### P3: スコープ境界の明文化(戦略)
share-card・workshop メンバー別指標・Codex 対応と、「個人向け」から共有・チーム文脈への
浸潤が始まっている。保守者一人の原則(00-vision 原則5)と衝突する前に、
どこまでやるかを ADR で確定すべき(例: 「共有は静的出力の生成まで。受信・集約はしない」)。

### P4: views.sql の provider 方針のばらつき芽生え
v_daily_provider(横断)と WHERE provider='anthropic' 固定(views.sql:255,282)が混在し
始めた。**各ビューが provider 横断か固定かの規約**を 07-views.md か SCHEMA.md に
1節で明文化しないと、3プロバイダ目でビュー単位の不整合が出る。

### P5: ingest.py の derive 段切り出し(機械的リファクタ)
1726行のうち _derive_nudges/_derive_judgments/_derive_commits/_derive_otel/
_derive_prompt_attribution 等の derive 群(約700行)は取込と責務が別。derive.py へ
移すだけで見通しが改善し、rebuild ハッシュ一致テストがあるため低リスクで実施できる。
cli.py(1467行)は argparse 定義主体でまだ許容内 — 分割は成長を見てからでよい。

### P6: 細部
- schema.sql:232 `hook_event(payload_json)` への UNIQUE INDEX は本文全文がキー。
  dedup 目的なら sha256 列+UNIQUE の方が index サイズと比較コストを抑えられる。
- codex_ingest.py と ingest.py の _quarantine_text 等の小さな重複は、2プロバイダ時点では
  共通抽象を切らない現状が正しい(fit-for-purpose)。3プロバイダ目で抽出。
- roadmap の完了 Stage(特に6)は受け入れ基準が変更履歴を兼ねて肥大。完了分は要約へ
  畳み、詳細は ADR/records 側へ寄せると文書の保守コストが下がる。

## 4. 正直な限界の扱い — 適切
定額購読に実請求アンカーが無い(Q1 ブロック)ため校正プロトコル§5は事実上不稼働で、
二点照合は同方向系統誤差を検出できない — この限界は 05-risks に明記済み。
「暫定」ラベル運用の維持と、README の金額が下限値である旨の表示(赤●)で整合している。

## 5. テスト実行結果
作業ツリー(未コミット差分込み)で `uv run pytest -q`: **509 passed, 80.79s**。
未コミット状態でも全緑 — 差分はテスト同期済みで、分割コミットの支障はない。
