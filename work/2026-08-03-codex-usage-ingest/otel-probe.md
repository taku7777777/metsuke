# Codex の OTel 経路 実地検証 ＋ rollout 保持期間の調査

日付: 2026-08-04
動機: cache write が rollout で全件0だった件について、「Codex CLI が拾えていないだけ」という
仮説を独立経路で検証する。あわせて rollout の保持期間を確定する。

## 1. rollout に自動削除の仕組みは無い

| 調べたこと | 結果 |
|---|---|
| `~/.codex/config.toml` | 保持期間・cleanup 系の設定は**無い** |
| バイナリ内の文字列（`retention` / `cleanup_period` / `prune` / `auto.?delete` / `max_age` / `expire`） | 該当**なし**（`TtlExpired` は SOCKS5 のエラー名、`retention` はドキュメント本文の1語） |
| 日付ディレクトリ | 2026-07-16〜08-04 の **20日分が欠けなく存在**（07-16 は `auth.json` の作成日＝導入日） |
| 削除手段 | `codex delete <SESSION>`（"Permanently delete a saved session by id or session name"）と `codex archive` のみ＝**手動** |

→ Claude Code の `cleanupPeriodDays` に相当する自動削除は**見当たらない**。
ただし導入から20日しか経っておらず「30日で消える」等の可能性を実地では否定できない。
いずれにせよ metsuke の archiver が rollout を `~/.metsuke/archive/segments/` へ
無加工退避しているので、**上流が消しても metsuke 側には残る**（Stage 0 の設計がそのまま効く）。

## 2. OTel は有効化でき、トークン利用量を送出する

`config.toml` を書き換えずに `-c` 上書きで検証:

```sh
codex exec \
  -c 'otel.environment="metsuke-probe"' \
  -c 'otel.exporter={otlp-http={endpoint="http://127.0.0.1:4318",protocol="json",headers={}}}' \
  -c 'otel.log_user_prompt=false' \
  --sandbox read-only "Reply with exactly: PROBE_OK"
```

ローカルの最小 OTLP シンクで **5ペイロード / JSON** を受信。既定は無効
（バイナリ内に `No OTEL exporter enabled in settings.`）。
`exporter` は `statsig` / `otlp-http` / `otlp-grpc` から選べ、`tls`（CA・クライアント証明書）も持つ。

**注意**: エンドポイントに指定した URL の**ルート `/` に POST**される
（`/v1/logs` を付けない）。otelcol へ向けるならパス込みで指定する必要がある。

### 受信したイベント

| event.name | 件数 |
|---|---|
| `codex.startup_phase` | 13 |
| `codex.websocket_request` | 3 |
| **`codex.sse_event`** | 3 |
| `codex.api_request` | 2 |
| `codex.conversation_starts` | 2 |
| `codex.websocket_connect` | 2 |
| `codex.user_prompt` | 1 |
| `codex.turn_ttft` | 1 |

`codex.sse_event`（`event.kind=response.completed`）の全属性:

```
model / slug                = gpt-5.6-sol（codex-auto-review も別イベントで出る）
input_token_count           = 18249
cached_token_count          = 11008
cache_write_token_count     = 0
output_token_count          = 7
reasoning_token_count       = 0
tool_token_count            = 18256   ← input+output と一致。新しい課金区分ではない
conversation.id / event.timestamp / event.kind
auth_mode = Chatgpt / originator / app.version / terminal.type
user.email / user.account_id          ← PII。取り込むなら collector 入口で除去が必須
```

resource 属性: `service.name=codex_exec` / `service.version` / `host.name` / `env`（設定値）。

## 3. 結論: cache write の0は Codex の記録漏れではない（**当初の推測を訂正**）

同一 probe セッションについて、**rollout と OTel が完全に一致**した:

```
rollout: {"input_tokens":18249,"cached_input_tokens":11008,
          "cache_write_input_tokens":0,"output_tokens":7,"total_tokens":18256}
OTel   :  input_token_count=18249  cached_token_count=11008
          cache_write_token_count=0  output_token_count=7  tool_token_count=18256
```

`cached_token_count=11008` ＝**キャッシュ読みは現に発生し、正しく報告されている**。
にもかかわらず write だけが両経路とも0。

→ **「Codex CLI が `cache_write_tokens` を拾えていない」という仮説は棄却**される。
独立した2つのコードパスが同じ0を報告しており、0は**上流（API応答）の値**である。

残る解釈は「ChatGPT購読バックエンド（`auth_mode=Chatgpt`）では cache write が
報告・課金されない」で、これは購読側からは確かめようがない。

### この訂正が意味すること

`docs/02-data-model.md` に一度書いた
「**したがってwriteは発生するのにrollout観測が0で、現行台帳は過小計上である**」は
**言い過ぎ**であり、訂正が必要。誤った理由は、公式ドキュメントの一般論
（GPT-5.6以降は write を1.25倍で課金・implicit caching は毎ターン write する）から
「観測0＝記録漏れ」と推論し、**観測経路を1つしか確かめていなかった**こと。
2つ目の経路を当てたら同じ0だった。

正しい記述は「cache write は**どの経路でも観測できず、両経路とも0**。購読利用では
実際に課金されているか確かめる手段が無い。API単価換算は write 分を計上しない」。

## 4. OTel を取り込む価値（cache write 以外）

盲点解消にはならなかったが、別の価値がある:

- **`codex.sse_event` は `model` を属性に持つ。** rollout の `token_count` はモデルを持たず
  直前の `turn_context` から引き継ぐ必要があるが、OTel なら不要になる。
- `codex.api_request` / `codex.turn_ttft` は rollout に無い**レイテンシ情報**を持つ。
- metsuke は Claude Code 向けに OTel タップ（`otelcol-contrib`）を既に持つので、
  受け口を増やす追加コストは小さい。

一方で **`user.email` / `user.account_id` が乗る**ため、取り込むなら collector 入口での
属性除去が必須（既存の OTel 設定と同じ扱い）。

**判断**: cache write の解決にはならないので、今回の目的では**採用しない**。
モデル解決の簡素化とレイテンシ取得を目的に、別途検討する価値はある。
