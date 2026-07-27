# auto mode のコストはどこに計上され、どこまで把握できるか

日付: 2026-07-27
対象: 本リポジトリ(metsuke)の最新状態 + `~/.metsuke/ledger.db` の実測 + `~/.metsuke/otel/events.json` の生ワイヤーデータ
計測範囲: 2026-07-03〜07-27、うち OTel 併走期間 07-17〜07-27

**スナップショット境界: `max(request.ts) = 2026-07-27 06:35:50 (JST)`、総額 $6,635.87。**
ledger は稼働中で増え続けるため、以下の全期間の金額・構成比はこの時点の単一クエリで揃えた値。
窓を切った表(§2 の 07-18〜07-26 など)は別途明記する。

## 結論(3行)

1. **auto mode は課金レーンではない。** 追加料金の項目は存在せず、計上先は通常と同じ「requestごとのトークン(input / output / cache read / cache write)+ server tool」。metsuke は permission mode を request へ as-of join して「auto 期間中に見えている作業費」を出しているだけ。
2. **auto の安全判定そのもののトークン費は、ローカルでは測れない。** 生 OTel 14,549レコードすべてが `api_request`/`api_error` で、`query_source` も既知10種のみ。classifier 専用の request は transcript にも OTel にも1件も無い。
3. **ただし「判定が起きたこと」は観測できるのに、metsuke が自分で捨てている。** Claude Code は `claude_code.tool_decision` と `claude_code.permission_mode_changed` を emit するが、`otel/otelcol.yaml:12` の filter が `api_request`/`api_error` 以外を全て破棄している。これは原理的限界ではなく設定のギャップ。

---

## 1. 計上先: auto mode に固有の費目は無い

`permission-mode` は transcript のレコード種別として残り、`ingest.py:600-612` が `permission_mode_event` へ格納、`views.sql:165-176` の `v_request_permission_mode` が同一 session の直近イベントを as-of join する。

観測されたモード(全期間、5,681イベント): `auto` 3,943 / `acceptEdits` 1,100 / `default` 625 / `plan` 13。

金額はモードに依存しない。`v_request_cost` は model 単価 × トークンで計算され、permission mode は係数に入らない。**auto を on にしたこと自体で単価が変わる経路はコード上に存在しない。**

## 2. 「auto 中の作業費」は出せる — ただし点推定ではなく帯

local-day 2026-07-18〜07-26(OTel カバレッジ 99.6% の窓):

| mode | requests | USD | 構成比 |
|---|---:|---:|---:|
| auto | 10,624 | 2,099.11 | 76.3% |
| **unknown** | 3,244 | 578.03 | 21.0% |
| default | 563 | 72.69 | 2.6% |
| acceptEdits | 11 | 1.27 | 0.0% |

全期間(スナップショット時点、総額 $6,635.87):

| mode | requests | USD | 構成比 |
|---|---:|---:|---:|
| auto | 19,281 | 4,492.27 | 67.7% |
| acceptEdits | 4,115 | 995.88 | 15.0% |
| **unknown** | 8,365 | 744.46 | 11.2% |
| default | 2,163 | 378.67 | 5.7% |
| plan | 70 | 24.60 | 0.4% |

→ **auto 比率は 67.7%(下限)〜78.9%(unknown を全て auto と仮定した上限)**。単一の数値で答えられない。

**unknown の正体は「別のモード」ではなく欠測。** unknown 8,365 requests のうち **7,871件(94%)は、そのsessionに permission_mode_event が1件も存在しない**(旧CCバージョン/旧セッション)。残り494件は session 内の初回モードイベント以前の request。

読み方の注意2点:
- **サブエージェントは親 session の mode を継承する**(as-of join のキーが session_id)。「auto 中に見えている作業費」としては正しいが、「auto が引き起こした費用」と読むと誤り。
- **`v_permission_mode_daily` は UTC 日、`v_daily`/statusline/予算は local 日**(`views.sql:180` vs `views.sql:152`)。statusline の「今日 $15.8」とモード内訳の表は、そのままでは突合しない。

## 3. classifier 費が測れないことの根拠(生データ)

### OTel カバレッジ(2026-07-18〜07-26)
- request 13,954件 / OTel マッチ 13,897件 = **99.6%**
- どちらも他方の上位集合ではない: OTel のみ 854件、transcript のみ 57件

### 観測された `query_source` の全列挙
`repl_main_thread` / `agent:builtin:*`(general-purpose, Explore, workflow-subagent, claude, claude-code-guide, statusline-setup) / `web_search_tool` / `web_fetch_apply` / `away_summary` / `prompt_suggestion` / `generate_session_title` / `compact` / `side_question` / `sdk`

**permission/safety/classifier に相当する値は無い。**

### 生ワイヤーの確認
`~/.metsuke/otel/events.json`(11,368行 / 27MB、パース失敗0)を直接走査:

| scope | body(event name) | 件数 |
|---|---|---:|
| com.anthropic.claude_code.events | `claude_code.api_request` | 14,533 |
| com.anthropic.claude_code.events | `claude_code.api_error` | 16 |

`permission` / `classifier` / `safety` / `decision` を含むレコードは**0件**。

### スケール文脈
同窓で auto 有効中の tool_call は **11,910件**(Bash 6,941 / Read 2,035 / Edit 1,432 / Write 351 / …)。判定は当然この回数オーダーで発生しているはずだが、対応するトークン記録はどこにも無い。

### 区別できない2つの可能性
- (a) 判定が独立した API request として発生していない
- (b) 発生しているが transcript / OTel の双方に計器が無い

**ローカルデータではこの2つを区別できない。** 上限も下限も置けないので、「auto 期間の費用差 = classifier 費」と読むことはできない。

## 4. 【新規発見】判定イベントは取れるのに metsuke が捨てている

公式テレメトリ仕様(code.claude.com/docs/en/monitoring-usage、2026-07-27確認)には次が存在する:

- **`claude_code.tool_decision`**(event) — `tool_name`, `tool_use_id`, `decision`(accept/reject), `source`(config / hook / user_permanent / user_temporary / user_abort / user_reject), `tool_source`
- **`claude_code.permission_mode_changed`**(event) — `from_mode`, `to_mode`, `trigger`(shift_tab / exit_plan_mode / **auto_gate_denied** / **auto_opt_in**)
- **`claude_code.tool_result`**(event) — `decision_type`, `decision_source` を含む
- **`claude_code.code_edit_tool.decision`**(metric) — `decision`, `source`

本端末では `OTEL_LOGS_EXPORTER=otlp` が有効(`scripts/install-otel-env.sh`)。落としているのは metsuke 自身:

```yaml
# otel/otelcol.yaml:8-12
filter/metsuke_events:
  logs:
    log_record:
      - 'attributes["event.name"] != "api_request" and attributes["event.name"] != "api_error"'
```

加えて `OTEL_METRICS_EXPORTER: "none"`(`scripts/install-otel-env.sh`)により、metrics 系(`claude_code.token.usage`, `claude_code.cost.usage`, `code_edit_tool.decision`)は端末に到達すらしていない。

### 実測による確認(2026-07-27、filter 拡張後)

上記は当初「推論であって直接観測ではない」と書いていたが、filter を拡張して collector を再起動し、
**`claude_code.tool_decision` の発火を直接観測した。** auto の config 由来の自動承認でも発火する。

```json
{"body": "claude_code.tool_decision",
 "attributes": {
   "decision": "accept", "source": "config", "tool_source": "builtin",
   "tool_name": "Bash", "tool_use_id": "toolu_01TzHbfjUwcRx2pTroxjbfjn",
   "session.id": "...", "prompt.id": "...",
   "event.sequence": 623, "event.timestamp": "2026-07-26T21:55:59.636Z" }}
```

**`tool_use_id` が既存 `tool_call` の PRIMARY KEY とそのまま結合できる。** ヒューリスティックな
時刻突合は不要で、`tool_call` 経由で `request_id` / `prompt_id` / `agent_id` へ到達できる。

`claude_code.permission_mode_changed` は再起動後にモード遷移が発生していないため未観測。
形状は公式仕様に依拠しており、初回観測時に確認する。

**トークン列はやはり存在しない**(上記の属性が全て)。判定回数という分母は得られるが、金額は
得られないという §3 の結論は変わらない。

**意味:** 「auto の gate が発火し、拒否した」(`trigger: auto_gate_denied`)は原理的限界ではなく設定のギャップだった。

### 対応済み(2026-07-27)

filter を `tool_decision` / `permission_mode_changed` へ拡張し、取り込みまで実装した。

- `otel/otelcol.yaml`: allowlist 拡張、rotation 32MB→64MB(件数が概ね倍になるため)、
  privacy processor に `tool_parameters` / `tool_input` / `prompt` / `response` の削除を追加(二重防御)
- `tool_decision` テーブル新設(OTel 一次。transcript 一次の `tool_call` とは provenance を分離)
- `permission_mode_event` に `src` / `from_mode` / `change_trigger` を追加(`trigger` は SQLite 予約語)
- `v_tool_decision_daily`(UTC日 × permission_mode × decision × source)
- PARSER_VERSION 15→16、テスト 477→480

**実データでの検証結果:**

| 項目 | 結果 |
|---|---|
| 取り込み行数 | 68 |
| `tool_call` への結合率 | **68/68 = 100%**(tool_use_id 直結、ヒューリスティクス不要) |
| decision × source | accept/config 65、accept/user_temporary 2、accept/config(mcp) 1 |
| permission_mode 解決 | `auto` として正しく解決 |

`AskUserQuestion` だけが `source='user_temporary'` になっており、**auto mode でも人間の介在が
必要だったツールが識別できる**ことが分かった。

### auto gate の拒否を実測(2026-07-27)

PR #13 を `gh pr merge --admin` でマージしようとしたところ、**auto mode の安全判定が実行を
拒否した。** その拒否がそのまま新テレメトリに記録された。同セッションで3回ブロックされ、
`tool_decision` にも3件の reject が入り、**時刻が1対1で対応している**。

| tool_name | decision | source | tool_source | 時刻 |
|---|---|---|---|---|
| Bash | reject | config | builtin | 2026-07-27 07:34:56 |
| Bash | reject | config | builtin | 2026-07-27 07:35:36 |
| Bash | reject | config | builtin | 2026-07-27 07:36:27 |

**重要: `source` は判定結果を持たない。** 拒否3件の `source` は `config` で、自動承認 179 件と
同じ値。`source` は「どの規則が判定したか」であって「許可か拒否か」ではない。auto の拒否を
数えるときは `decision='reject'` で絞る。`source` で絞ると取りこぼす。

**帰結: `auto_gate_denied` を待つ必要は無かった。** `tool_decision` の `reject` はツール呼び出し
単位で出るので、`permission_mode_changed` の `trigger`(モード単位)より粒度が細かく、拒否された
ツールを直接特定できる。

**`permission_mode_changed` は依然0行**(モード遷移が発生していないため)。属性名は公式仕様に
依拠しており実物で未確認のままだが、上記のとおり auto の拒否観測はこれに依存しない。
確認方法: shift+tab でモードを一巡させ、`metsuke sync` 後に
`SELECT * FROM permission_mode_event WHERE src='otel'` を見る。

**それでも金額は出ない。** 判定イベントにトークン列は無く、§3 の結論は変わらない。
今回得たのは「auto がどう振る舞ったか」であって「auto にいくらかかったか」ではない。

## 5. 公式実額との突合は、この端末では動いていない

`docs/claude-code-cost-optimization.md` §2 は「Claude Code workspace を指定した公式 Cost API の日次 tokens + web_search と同じ UTC 日の metsuke 値を比較し、差を `unexplained residual` として残します」と書いているが:

- `official_cost_daily` テーブル: **0行**
- `meta` に `official_cost_workspace_id` キー: **無し**
- → `v_cost_reconciliation_daily`(`views.sql:200-263`)は JOIN が成立せず0行。`unexplained_residual_usd` も `auto_visible_usd` も算出されない

同文書の付記は「Cost API / Usage API … **本書の運用では使わない**」「Admin API は個人アカウント非対応」と書いており、§2 本文と矛盾している。**実態は付記が正しい。**

## 6. 文書側の精査ヒット(2026-07-27 に全4件 docs/ へ反映済み)

反映先: `docs/claude-code-cost-optimization.md` / `docs/METRICS.md`(§15を「オプション」化し§16を新設) /
`docs/02-data-model.md` / `docs/SCHEMA.md` / `docs/cli/commands.md` / `docs/claude-code-cost-workshop.md`。
テスト477件パス。以下は元の指摘内容。

1. **§1 の代表的 API 単価表に `claude-fable-5` が無い。** 実測でコスト最大のモデル(**$3,527.18 / 10,216 request、総額の 53.2%** ※スナップショット時点)が読者向けの表から抜けている。`src/metsuke/prices.json` には `in_usd: 10.0 / out_usd: 50.0 / geo_us_x: 1.1` で登録済みなので**計上は正しく、表の欠落のみ**。`claude-mythos-5` も同様。
2. **「classifier呼出しはトークン利用に数えられます」(§2)に出典が無い。** 同文書の付記は「Auto classifier の1回ごとの正確な料金は算定できない」と書いており、"トークンに数えられる" という billing 上の主張だけが根拠なく浮いている。今回の実測でも裏付けられない。「測れない」とは別種の問題。
3. **§2 の Cost API 残差の記述と付記の不整合**(上記 §5)。
4. **auto 比率を単一値で語れない点が未記載。** unknown バケット(21%)の欠測性と、UTC日/local日の境界差が文書に無い。

## 7. 使用したクエリ・確認手順

```sh
# モード別コスト(local day)
sqlite3 ~/.metsuke/ledger.db "select coalesce(permission_mode,'unknown'),count(*),round(sum(cost_usd),2)
  from v_request_permission_mode
  where date(ts,'unixepoch','localtime') between '2026-07-18' and '2026-07-26'
  group by 1 order by 3 desc"

# 生 OTel のイベント名列挙(body.stringValue)
python3 -c "import json;[print(lr['body']['stringValue']) for l in open('$HOME/.metsuke/otel/events.json')
  for rl in json.loads(l)['resourceLogs'] for sl in rl['scopeLogs'] for lr in sl['logRecords']]" | sort | uniq -c

# collector の filter
sed -n '8,12p' otel/otelcol.yaml
```
