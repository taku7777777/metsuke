# Codex 取込の実データ検証（PR1）

日付: 2026-08-03
対象: `~/.codex/sessions` のスナップショット 418ファイル（rollout-*.jsonl のみ、253MB）を
`METSUKE_CODEX_SOURCE` に指定し、隔離した `METSUKE_HOME` へ archiver→ingest を通した結果。

## 検証方法

「metsuke の取込結果」と「同じスナップショットに対する独立実装の集計」を突き合わせる。
独立側は metsuke のコードを一切使わず、JSONL を直接読んで
`total_token_usage` の5項目タプルで重複を除き、`last_token_usage` を合算する。

冪等性は `archiver_cursors.json` を削除して**全ファイルをオフセット0から再退避・再取込**し、
主要7テーブルの内容ハッシュが一致するかで見る（generation bump と同じ経路）。

## 初回実装で見つかった欠陥（5件）

| # | 欠陥 | 実データでの現れ方 |
|---|---|---|
| 1 | 全ゼロ `last_token_usage` が実測値を上書き | uncached input **876,851 tok** / output **46,861 tok** 消失（約0.7%・$6相当） |
| 2 | `turn_aborted` が再取込のたび別 request を汚す | 再取込で `is_interrupted` が **7 → 10** に増加 |
| 3 | 親の `session_meta` を quarantine | **3件** → `v_health.quarantine_7d` が fail（誤検知） |
| 4 | サブエージェントの `approval_policy` が親の履歴を汚染 | 親セッション1本で `never` 65件 / `on-request` 37件が混在 |
| 5 | 実請求突合が OpenAI 分を減算 | `v_cost_reconciliation_daily` が provider 無条件 |

**欠陥1は初回のデータ調査で見落としたレコード形状が原因。**
重複発火には2種類あり、(a) `last` も `total` も直前と同一、
(b) `total` は同一だが `last` が全ゼロ。`total_tokens` を request_id にする設計では
(b) が後勝ちで実測値を潰す。`last_token_usage` の5項目が全ゼロなら捨てる、という
**状態を持たない局所判定**で衝突46件→0件になることを事前に確認してから修正を依頼した。

欠陥2は「連番カウンタを使わない」という設計判断だけでは防げなかった箇所。
`turn_aborted` が「そのスレッドの最新 request」を参照しており、再取込時には
中断時点より後の request が既に存在するため別の行が選ばれていた。
中断イベントの timestamp 以前に限定して解決。

## 修正後の結果

```
archive : files=418 segments=418 errors=0
ingest  : segments=418 records=82408 quarantined=0
replay  : records=82408 quarantined=0

  OK  request                (15165, '502ce962a9931f83') -> 同一
  OK  session                (280,   '9fc19c0cdf5d3e89') -> 同一
  OK  agent                  (138,   '1a83d29ed17e8730') -> 同一
  OK  prompt                 (1815,  'cbe00d6c29ae22e0') -> 同一
  OK  tool_call              (16125, '5837346d1eb56e15') -> 同一
  OK  permission_mode_event  (751,   '521826c3faf85ddc') -> 同一
  OK  hook_event             (92,    'baa4da09a2cdd92e') -> 同一
REPLAY IDEMPOTENT: True
```

トークン突合（独立計算 vs metsuke、全項目一致）:

| model | n | input_tok | cache_read_tok | output_tok | reasoning_tok |
|---|---|---|---|---|---|
| `gpt-5.6-sol` | 14,053 | 50,516,655 | 1,273,995,008 | 7,979,581 | 2,349,278 |
| `codex-auto-review` | 1,112 | 12,996,703 | 65,663,616 | 113,624 | 44,672 |

その他:

- `v_cache_identity` の Codex 行 **0件**（`WHERE source='transcript'` で自動除外。Anthropic の
  キャッシュ恒等式に OpenAI の prefix 自動キャッシュが混入しない）
- `prompt_id` が NULL の request **0件** / `model` が NULL の request **0件**
- `v_prompt_cost` 1,803行（プロンプト1,815件のうち request を持つもの）
- `v_health.unknown_models` = fail（`codex-auto-review`）← 単価不明の告知が機能
- コスト: `gpt-5.6-sol` **$1,128.97** / 19日（2026-07-16〜08-03）

## 混在検証（PR2/PR3）

Claude Code 実データ 3,545ファイル ＋ Codex 418ファイルを同一 ledger へ取込:

```
ingest: records=320191 quarantined=1
        （唯一の quarantine は 'fork-context-ref' = Claude Code側の未知型。本件と無関係）
provider別: anthropic n=43,551 $8,976.29 / openai n=15,165 $1,128.97 unpriced=1,112
state.json today.cost_usd = 532.29195825
          = anthropic 431.65207225 + openai 100.639886   → MATCH（week/month も一致）
          unknown_cost_requests 159 も provider別内訳と一致
```

## provider別鮮度の盲点（発見と修正）

`v_health.ledger_freshness` は `MAX(ts) FROM request` で provider を区別しないため、
**Claude Code が動いていれば Codex の取込が完全に死んでいても ok のまま**だった。
`metsuke doctor` も `METSUKE_CODEX_SOURCE` に一切触れていなかった。
Claude Code 側には効いている故障検知が Codex 側だけ効かない＝「同じ方法で計測する」を
満たしていない状態だったので修正した。

修正後、Codex の request だけ3日古くした場合:

```
[ok]   ledger_freshness             507      ← 全体は ok のまま（これが盲点）
[ok]   ledger_freshness_anthropic   508
[fail] ledger_freshness_openai      261477   ← provider別だけが検知する
```

`metsuke doctor` も `codex_source: 418 rollout files` を報告するようになった
（無効時は `skip / disabled` と明示。黙って何も出さない状態を作らない）。

## この検証から得た再利用可能な知見

- **`pytest` の緑は取込の正しさを意味しない。** 500件のテストが通った状態で
  上記5件が全て残っていた。fixture に無い形状は検出されない。
  実データ全量に対する独立実装との突合が、取込の正しさを担保する唯一の手段だった。
- **冪等性は「カウンタを使わない」だけでは足りない。**
  「現時点の最新行を参照して更新する」処理は、再取込時に参照先が変わるため
  同じ事故を起こす。時刻で範囲を閉じる必要がある。
- 隔離した `METSUKE_HOME` と入力スナップショットがあれば、実データでの取込検証は
  ユーザーの本番 ledger に一切触れずに繰り返し実行できる。
- **provider を跨いだ瞬間、「全体で集計する」既存チェックは故障検知として機能しなくなる。**
  鮮度・残差・恒等式のように「全requestを一括で見る」処理は、片方のproviderが生きていれば
  もう片方の死を隠す。新しいソースを足すときは、集計軸に provider を入れるだけでなく
  **既存の健全性チェックが provider 無差別になっていないか**を個別に点検する必要がある。
