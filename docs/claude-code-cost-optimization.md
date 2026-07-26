# Claude Codeのコストを「成果を落とさず」最適化する

> 対象: Claude Codeを日常的に使う開発チーム
>
> チームの運用上限: **$150/日**
>
> 料金の確認日: **2026-07-25（JST、同梱単価表 `src/metsuke/prices.json` の `checked_at` と一致）**
>
> 仕様の確認日: **2026-07-23（JST）** — キャッシュ失効の粒度、TTLの扱い、`/context`の内訳
>
> Auto mode・テレメトリの確認日: **2026-07-27（JST）** — permission mode別の計上、Auto判定の観測可否、
> Claude Code公式OTelのevent/metric一覧（`claude_code.tool_decision`、`claude_code.permission_mode_changed`）

このファイルはリファレンスです。ワークショップとして実施する場合の進行台本は [claude-code-cost-workshop.md](./claude-code-cost-workshop.md) にあります。90分で読む順序は、§3の実測 → §2の仕組み → §1の請求レーン → 各自のデータ、であって本ファイルの掲載順ではありません。

## 発表前に確認する前提

この記事は、Claude Codeの費用を管理・改善したい開発者とチームリーダー向けです。発表当日は、次を最新の状態へ更新してください。

- チームの「$150/日」が、実請求額、usage credits、API単価換算値のどれか
- 利用中の認証・契約・モデルと、Anthropic公式Pricingの単価
- metsukeの単価確認日と計測ヘルス
- 画面共有へ個人のプロンプト、コード、プロジェクト名、認証情報が映らないこと

この記事の価格や仕様は上記確認日時点のものです。契約と公式情報が異なる場合は、契約と公式情報を正としてください。

## 今日のゴール

上限を超えた人を探すことが目的ではありません。目指すのは、次の3つをチームの共通言語にすることです。

1. 何に対して課金されるのかを説明できる
2. 高コストを「長いコンテキスト」「キャッシュ再作成」「並列展開（fan-out）」など、制御可能な原因へ分解できる
3. 施策を1本だけ選び、受入条件と判定日を決める

3つ目は「勝敗を判断できる」ではありません。1回の実施で判断はできず、できるのは**施策1本と判定日をカレンダーへ入れるところまで**です。勝敗は1〜2週間後に人間が記録します。

$150は「使ってはいけない線」ではなく、成果へ配分する有限のヘッドルームです。安くするために難しい仕事まで弱いモデルへ寄せ、手戻りが増えれば最適化は失敗です。

### この記事で使う用語

- **prompt（プロンプト）:** 人間が入力した1つの指示。metsukeでは、そこから派生した処理の費用を起点のpromptへまとめる
- **request:** Claude APIを1回呼び出す単位。1つの人間の指示から複数回発生する
- **コンテキスト:** そのrequestでモデルへ渡る、指示・履歴・ファイル・ツール情報などのまとまり
- **prefill / decode:** 入力をまとめて処理する段階 / 出力を1トークンずつ生成する段階。キャッシュできるのは前者だけ
- **KVキャッシュ:** attentionの中間計算結果（Key/Valueベクトル）。プロンプトキャッシュの実体
- **cache write / cache read:** コンテキストの共通部分をキャッシュへ書くこと / 再利用して読むこと。画面上の項目名に合わせ、以降は英語表記も使う
- **TTL:** キャッシュの有効期間（Time To Live）
- **server tool:** Web Searchなど、Anthropic側で実行され、トークン料金とは別の料金があり得るツール
- **burn rate:** 直近のコスト増加速度
- **handoff:** 新しいセッションへ、決定事項と次の一手だけを短く引き継ぐこと
- **p90 / p99:** 費用の小さい順に並べたとき、90% / 99%がその金額以下に収まる境界。高額側の変化を見る指標

---

## 1. Claude Codeの課金体系

### 最初に確認すること: どの請求レーンにいるか

Claude Codeの見た目が同じでも、認証方法により費用の意味が違います。

| 利用形態 | 計上の考え方 | 確認の入口 |
|---|---|---|
| Team / 旧seat-based Enterprise | メンバーごとの契約内利用枠を消費 | Claude Codeの`/status`、Organization settings、契約 |
| usage-based Enterprise | 最初のトークンから利用量ベース。標準API単価が基準 | Organization settings、契約 |
| Console / Bedrock / Vertex / Foundry等のAPIキー | Consoleまたは各クラウドの従量課金 | Claude Codeの`/cost`、各請求管理画面 |
| 定額・seat枠を超えてusage creditsへ移行 | 契約料金とは別に、標準API単価で追加課金 | Claude / Organization settingsのUsage |

特に`ANTHROPIC_API_KEY`が環境変数にあると、サブスクリプションへログインしていてもAPIキーが優先され、従量課金になる場合があります。したがって、チームの「$150/日」が、実請求の上限なのか、API単価換算の利用量なのか、管理画面上のどのメーターを指すのかを最初に合意します。

**重要:** metsukeが表示するUSDは、ローカルトランスクリプトのトークン数を同梱単価表で再計算した**API単価換算値**です。定額プランの請求額そのものではなく、usage creditsやクラウド請求とも契約割引・集計境界・計測範囲によって差が出ます。

発表前にClaude Code内で`/status`を実行し、現在の認証方法を確認します。画面共有中にシェルでAPIキーの値を表示してはいけません。

`/cost`が示すのは、API課金レーンにおける**現在のセッション**のトークン量とドル推計です。Teamの契約内利用枠やチーム全体の日次実額を示すコマンドではありません。認証・プラン残量は`/status`、組織全体の実額はOrganization / Console / クラウド側の管理画面で確認します。

### API従量課金の基本式

モデルの単価を、100万トークンあたりの入力単価を`P_in`、出力単価を`P_out`とします。

```text
token_cost =
  F × (
      input_tokens          × P_in
    + output_tokens         × P_out
    + cache_write_5m_tokens × P_in × 1.25
    + cache_write_1h_tokens × P_in × 2.00
    + cache_read_tokens     × P_in × 0.10
  ) / 1,000,000

total_cost =
  token_cost
  + Σ(server_tool_units × tool_unit_price)
```

`F`は、そのrequestへ実際に適用された追加係数の積です。例として、Batch APIは対象トークン料金が0.5倍、US-only inferenceは対象モデルで1.1倍、Fast modeはモデル・時期ごとのプレミアムがあります。これはMessages APIの一般式であり、対話型のClaude CodeがBatchを使うという意味ではありません。サーバーツールは係数適用後のトークン料金へ別建てで加算します。たとえば公式Web Searchは$10/1,000検索に加え、検索結果がコンテキストへ入るトークン料金も発生します。Web Fetch自体の追加料金は$0ですが、取得内容のトークン料金は発生します。

キャッシュ書き込みは通常入力より高価ですが、ヒットした読み出しは入力単価の0.1倍です。つまり「書き込みが高いからキャッシュを避ける」のではなく、安定したプレフィックスを再利用して書き込み費を回収することが大切です。

たとえば、説明用に`P_in=$3/MTok`、`P_out=$15/MTok`、追加係数なしと仮定し、通常入力10k、出力5k、5分write 100k、cache read 100k、Web Search 1回なら:

```text
$0.030 + $0.075 + $0.375 + $0.030 + $0.010 = $0.520
```

これは特定モデルの現行価格を示す例ではなく、同じ「入力」でも通常入力・cache write・cache readで単価が違い、server toolが別に足されることを確認するための仮例です。

### 2026-07-25時点の代表的なAPI単価

すべてUSD/100万トークンです。Claude Codeで実際に選べるモデルは契約により異なるため、`/model`を正とします。この表は同梱単価表`src/metsuke/prices.json`（`checked_at: 2026-07-25`）の抜粋であり、そこに無いモデルを使っている場合はコストが`NULL`になります。

| モデル | 通常入力 | 5分write | 1時間write | cache read | 出力 |
|---|---:|---:|---:|---:|---:|
| Claude Fable 5 | $10 | $12.50 | $20 | $1.00 | $50 |
| Claude Mythos 5 | $10 | $12.50 | $20 | $1.00 | $50 |
| Claude Opus 5 | $5 | $6.25 | $10 | $0.50 | $25 |
| Claude Opus 4.8 | $5 | $6.25 | $10 | $0.50 | $25 |
| Claude Sonnet 5（2026-08-31までの導入価格） | $2 | $2.50 | $4 | $0.20 | $10 |
| Claude Sonnet 4.6 | $3 | $3.75 | $6 | $0.30 | $15 |
| Claude Haiku 4.5 | $1 | $1.25 | $2 | $0.10 | $5 |

**単価差はモデル選択の帰結として総額を支配します。** metsukeの実測（2026-07-27時点、34,000超のrequest）では、Claude Fable 5が総額の53%（$3,527 / 10,216 request）を占め、request数で上回るOpus 4.8（11,673 request）の34%を超えていました。「どのモデルをどこに使うか」は、コンテキスト整理やキャッシュ運用より大きな桁で効きます。

価格・提供条件は変わるため、この表だけを長期運用の正にはしません。発表時と単価更新時に公式Pricingを確認します。

モデル名・単価・提供条件は変わるため、発表時には同梱単価の確認日も確認します。

```sh
metsuke prices
```

これはネットワークへ問い合わせず、`src/metsuke/prices.json`に同梱された単価、適用期間、最終確認日を表示します。最終的な正はAnthropic公式価格ページです。未知モデルは0円扱いせず、metsukeではコストを`NULL`にして異常として見せます。

2026-07-25時点では、Opus 4.6以降、Sonnet 4.6以降など公式が列挙する現行モデルは1Mコンテキストまで標準単価です。metsukeも長文であること自体の倍率は掛けず、観測されたBatch・Fast・地域係数だけを適用します。モデルやクラウドが違えば提供条件も異なるため、200k超を一律に割増とみなさず、利用日・モデル・プロバイダーの公式条件を確認します。

### 公式一次情報

- [Anthropic Platform: Pricing](https://platform.claude.com/docs/en/about-claude/pricing) — モデル、キャッシュ、Batch、Fast、地域、server tools
- [Anthropic Platform: Prompt caching](https://platform.claude.com/docs/en/build-with-claude/prompt-caching) — 5分/1時間TTL、書込・読出倍率
- [Anthropic Platform: Tool use with prompt caching](https://platform.claude.com/docs/en/agents-and-tools/tool-use/tool-use-with-prompt-caching) — キャッシュ失効条件、遅延ロード
- [Claude Help Center: Models, usage, and limits in Claude Code](https://support.claude.com/en/articles/14552983-models-usage-and-limits-in-claude-code) — 認証別の計上、`/cost`、`/clear`、`/compact`
- [Claude Help Center: Team / EnterpriseでClaude Codeを使う](https://support.claude.com/en/articles/11845131-use-claude-code-with-your-team-or-enterprise-plan) — Team、seat-based / usage-based Enterpriseの違い
- [Claude Help Center: Team / seat-based Enterpriseのusage credits](https://support.claude.com/en/articles/12005970-manage-usage-credits-for-team-and-seat-based-enterprise-plans) — 追加課金、組織・ユーザー上限
- [Claude Help Center: APIキー環境変数の優先順位](https://support.claude.com/en/articles/12304248-manage-api-key-environment-variables-in-claude-code) — `/status`での認証確認、APIキー優先
- [Claude Code Docs: Manage costs effectively](https://code.claude.com/docs/en/costs) — 公式のコスト最適化ガイド

---

## 2. Claude Codeの仕組みと、コストが積み上がる構造

Claude Codeは「最初のプロンプトを一度送って終わり」ではありません。おおまかには次のループです。

```text
人間の指示
  ↓
[tools定義 + system/CLAUDE.md + 会話履歴 + 読み込んだ内容 + 新しい指示]
  ↓ API request（入力・cache read/write）
Claudeの応答（出力、tool_use）
  ↓
ローカル/MCP/server toolを実行 → tool_resultを会話へ追加
  ↓
次のAPI request …… 完了まで反復
```

各ターンでは、それまでの会話、`CLAUDE.md`、読み込んだファイル、利用可能なツール情報、新しい指示がモデルへ渡ります。ツールのstdout、エラー、長いファイル内容も次の入力になります。このため、短い「続けて」の一言でも、その裏では大きなコンテキストを再送・キャッシュ読出ししていることがあります。

### 1 requestの中身: prefillとdecode

APIはステートレスです。サーバー側に「この会話」という記録はなく、毎requestで履歴の全文が再送されます。前回のClaudeの応答が次のターンで参照できるのは、サーバーが覚えているからではなく、クライアントが入力トークンとして貼り直しているからです。

1 requestの処理は性質の違う2段階に分かれます。

| | prefill（入力の処理） | decode（出力の生成） |
|---|---|---|
| 処理単位 | 入力全体を一括 | 1トークンずつ |
| 並列性 | 全トークン同時 | 不可（前のトークンに依存） |
| ボトルネック | GPU演算能力 | メモリ帯域 |
| 計算量 | attention部が入力長の2乗 | 1トークンあたり入力長に比例 |
| キャッシュ | 可能 | 不可 |
| usage項目 | `input` / `cache read` / `cache write` | `output` |

出力単価が入力の5倍なのはこの非対称性によります。prefillは1回の重み読み出しで数千トークンを処理できますが、decodeは1トークンごとにモデル全体を読み直します。**拡張思考（thinking）もdecodeで生成されるため`output_tokens`として課金されます。** 表示が`omitted`でも計算量と料金は変わりません。

### キャッシュはKVキャッシュであり、会話の記憶ではない

キャッシュされるのはテキストでも「どう答えたか」でもなく、attentionの中間計算結果（Key/Valueベクトル）です。プレフィックスを再度prefillする計算を省くための、記憶ではなく計算のキャッシュです。

再利用が先頭からの連続部分に限られるのは、自己回帰モデルの構造そのものによります。あるトークンのK/Vはそれ以前の全トークンに依存する一方、**後ろに何が来ても変わりません**。だから末尾への追記は既存のK/Vを無効化せず、途中の1バイトの変更はそこから後ろを全て無効化します。キャッシュのキーもセッションIDではなくプレフィックスの内容そのもので、同じ会話の続きでも先頭から1バイト違えばミスします。

ヒット時の増分prefillは「既存NトークンのK/Vを読み出しつつ、新規Mトークンが関わる項だけを計算する」形になります。attentionの計算量は `(N+M)²` から `M×(N+M)` へ落ち、削減率はトークン比率 `M/(N+M)` と一致します。cache readが0円ではなく入力単価の0.1倍という**従量制**なのは、キャッシュ済みトークン数に比例したK/V読み出しと突き合わせ計算が残るためです。逆にTTL失効後の再開が高くつくのは、この増分がゼロになり、プレフィックス全体のprefillを`×1.25`〜`×2.00`で計算し直すためです。

### キャッシュ失効の粒度

プレフィックスは`tools → system → messages`の順に並びます。何を変えたかによって、失効する範囲が違います。

| 変更内容 | 失効する範囲 |
|---|---|
| ツール定義の追加・削除・並べ替え | 全体 |
| モデル切り替え | 全体（キャッシュはモデル単位） |
| system prompt・`CLAUDE.md`の変更 | system以降 |
| `tool_choice`・画像の有無・thinkingのon/off | messages以降 |
| 会話履歴の書き換え（compaction等） | 書き換えた位置以降 |
| messagesへの追記のみ | 失効なし（増分だけprefill） |

全面再構築を強制するのは**ツール定義の変更とモデル切り替えの2つ**です。MCPの着脱とモデル変更をタスク境界へ寄せる根拠はここにあります。逆に、thinkingのon/offや画像の有無ではtools+systemのキャッシュは生き残ります。

なお、どこにキャッシュ境界を置くかはクライアント（Claude Code）側が決めており、利用者が直接指定するものではありません。

標準の5分キャッシュはヒットするたび追加料金なしで有効期間が更新されますが、有効期間を越えて再開すれば再作成が必要です。1時間TTLは書込単価がさらに高い代わりに長く維持されます。TTLが存在するのは、KVキャッシュがメモリ上の実体で、サイズがトークン数に比例して増えるためです。20万トークンのプレフィックスは相応の容量を占有し続けます。

また、compactionは無料の掃除ではありません。会話を要約してコンテキストを小さくできますが、要約生成と、その後の新しいプレフィックス作成が必要です。metsukeの実運用検証では、クリーンな事例でcache readが224kから20kへ縮小し、要約側の新規writeが発生しました。続行に必要なら有効ですが、別タスクへ移るだけなら`/clear`や新セッションの方が自然です。

### `/context`の数字はプレフィックスそのもの

`/context`が列挙するsystem prompt、system tools、memory files、skills、messagesは、そのまま**次のrequestで送信するプレフィックス**です。実測でも、`/context`表示の352.7kと直近requestのusage実測値352,727が一致しました。違いは`/context`がクライアント側の見積り、usageがサーバー側の実測という点だけです。

一方、tool searchで遅延ロードされるツール（MCP、一部のsystem tools）は`/context`上も送信量も0です。`/context`がMCP 26.8k・system tools 16.7kを「deferred」として別掲するのはこのためで、これらは名前だけが候補一覧に載ります。

「コンテキストが何%か」を見るときは、セッション開始時の値ではなく作業中の推移を見ます。metsukeプロジェクトの9セッション（`requestId`重複除去後の334 request、2026-07-25時点）の実測は次のとおりです。

| 指標 | 実測 |
|---|---:|
| メインループのrequest数 | 334 |
| 平均prefix | 約204,000 |
| 最大prefix | 881,372 |
| cache write合計 | 1,914,155 |
| cache read合計 | 66,248,861 |
| 実効入力トークン（fresh×1 + write×2 + read×0.1） | 10,463,646 |
| 内訳 | write 37% / read 63% |

セッション開始時の固定費が25k程度でも、作業中の実際の送信量はその8〜35倍になります。`CLAUDE.md`やMCPの常駐分を削る効果は、この分母に対して評価します。

### skillの一時ロードは常駐コストと別物

`/context`の`Skills`欄（数kトークン）は**説明文だけの常駐分**です。skillを実際に呼び出すと本文が会話へ注入され、使い終わると解放されます。この一時ロードは常駐分と桁が違います。

大型skillを1回呼んだときの実測:

| request | cache write | cache read | 実効コスト |
|---|---:|---:|---:|
| skillロード時 | 235,634 | 61,344 | 477,404 |
| 以降10 request | 少量 | 約310,000を毎回0.1× | 約310,000 |
| 解放後 | 11,482 | 317,631 | 54,728 |

1回の呼び出しで実効約78万トークン、11 request後に約310,000が解放されました。常駐分は2k、一時ロードは78万です。大型skillを常用するなら、常駐MCPの整理より先にこちらの頻度を見ます。

### サブエージェントも独立したAPI利用

サブエージェントは無料の並列化ではありません。それぞれがコンテキストを持ち、API requestとtool loopを実行します。ただし、探索を本体から分離して本体コンテキストを守れるため、委任自体が悪いわけでもありません。

見るべきは「必要な探索を分割できたか」です。似た依頼を多数へ無制限に並列展開し、最後に本体が同じファイルを全部読み直すと二重払いになります。

### Auto modeに固有の費目は無い。判定そのものの費用は測れない

permission modeのAutoは、その操作が危険かどうかを自動で判定して承認を省きます。**Autoに固有の課金項目は存在せず、
単価や係数がpermission modeで変わる経路もありません。** 計上先は通常と同じrequestごとの
input / output / cache read / cache write と server toolです。

**判定そのもののトークン費が課金対象かどうかは、ローカル観測からは判定できません。** metsukeの実測
（2026-07-27時点、OTel併走の10日間）では、記録された14,549件のAPI呼び出しはすべて
`claude_code.api_request`と`claude_code.api_error`で、`query_source`も既知の値
（`repl_main_thread`、`agent:builtin:*`、`web_search_tool`、`web_fetch_apply`、`away_summary`、
`prompt_suggestion`、`generate_session_title`、`compact`、`side_question`、`sdk`）のみでした。
判定に対応するAPI呼び出しはtranscriptにもOTelにも1件もありません。同じ期間にAuto中のtool呼び出しは
11,910件あり、判定自体はその桁で起きているはずですが、対応するトークン記録が存在しません。

したがって残るのは次の2つで、**ローカルデータではどちらか区別できません**。

- 判定が独立したAPI requestとして発生していない
- 発生しているが、transcript / OTelの双方に計器が無い

上限も下限も置けないため、「Auto期間の費用差 = 判定の費用」とは読めません。0円と決めつけることも、
何割かを見積もることもしません。

### 判定の「回数」は取れる。「金額」は取れない

費用が測れないことと、判定が観測できないことは別問題です。**判定が起きた事実そのものは公式
テレメトリのeventとして出ており、metsukeは2026-07-27からこれを取り込みます。**

| event | 得られるもの | 状態 |
|---|---|---|
| `claude_code.tool_decision` | tool呼び出しごとの`decision`（accept / reject）、`source`（config / hook / user_permanent / user_temporary / user_abort / user_reject）、`tool_source`、`tool_use_id` | **実測で確認済み** |
| `claude_code.permission_mode_changed` | `from_mode` / `to_mode` / `trigger`（`auto_gate_denied`、`auto_opt_in`等） | 実装済み・**発火は未観測** |

`tool_use_id`は`tool_call`の主キーとそのまま結合できるため、判定をrequest・プロンプト・
サブエージェントへ辿れます（実データ68件で結合率100%）。これで**Auto期間の分母**（判定回数）と
拒否率が読めます。実測では`AskUserQuestion`だけが`source=user_temporary`となり、Auto中でも
人間の介在が要ったツールを識別できました。

**Autoが拒否した瞬間も観測できます。** 2026-07-27に、Autoの安全判定がツール実行を3回拒否した
事象を捕捉しました。いずれも`decision='reject'` / `source='config'` / `tool_source='builtin'`で、
拒否された3回のツール呼び出しと時刻が1対1で対応しています。

```text
tool_name  decision  source  時刻
Bash       reject    config  2026-07-27 07:34:56
Bash       reject    config  2026-07-27 07:35:36
Bash       reject    config  2026-07-27 07:36:27
```

ここで注意すべきは、**`source`ではなく`decision`が判定結果を持つ**ことです。拒否された3件の
`source`は`config`で、自動承認された179件の`source`と同じ値です。`source`は「どの規則が判定したか」
であって「許可したか拒否したか」ではありません。Autoの拒否を数えるときは`decision='reject'`で
絞ります。

`permission_mode_changed`のほうは、取り込みコードはありますがモード遷移が発生しておらず
**まだ1行も観測できていません**（属性名は公式仕様に依拠しており実物で未確認）。ただし
**Autoが安全側に倒れた回数を知るためにこのeventを待つ必要はありません。** `tool_decision`の
`reject`はツール呼び出し単位で出るので、`permission_mode_changed`の`trigger: auto_gate_denied`
（モード単位）より粒度が細かく、拒否されたツールを直接特定できます。

ただし**これらのeventにトークン列は無く、金額は得られません。** 分母は得られても、
「その判定にいくらかかったか」は上記のとおり依然として測れません。取り込みで解決したのは
「Autoがどう振る舞ったか」であって「Autoにいくらかかったか」ではありません。

### Auto中の作業費は「帯」で読む

metsukeは`permission-mode`の変更時刻を保存し、requestをAuto期間と通常期間へ分けます。これは
「Auto中に見えている作業費」であって、判定の費用ではありません。読むときの前提が3つあります。

- **単一の比率にならない。** 実測（2026-07-27時点、総額$6,635.87）ではAuto 67.7%、`unknown` 11.2%、
  acceptEdits 15.0%、default 5.7%、plan 0.4%。**Auto比率は67.7%〜78.9%の帯**として読みます。
- **`unknown`は「別のモード」ではなく欠測。** `unknown` 8,365 requestのうち7,871件（94%）は、その
  sessionに`permission_mode_event`が1件も無いもの（旧セッション・旧バージョン）です。残りは
  session内の初回モードイベント以前のrequestです。
- **サブエージェントは親sessionのモードを継承します**（as-of joinのキーがsession_id）。「Auto中に
  見えている費用」としては正しく、「Autoが引き起こした費用」と読むと誤りです。

集計境界にも注意します。`v_permission_mode_daily`はUTC日、`v_daily`・statusline・日次予算は端末
ローカル日です。statuslineの当日累積とモード別内訳は、そのままでは突合しません。

**公式Cost APIとの突合は、本書の運用では行いません。** 引ける条件が限られるためで、理由と、仮に
引ける場合の合計値の読み方は巻末の「付記: 公式Cost APIという選択肢（本書の運用では未使用）」に
まとめました。したがってAuto期間の費用差を未説明残差から説明することもしません。

### metsukeはどう計上するか

metsukeは`~/.claude/projects/**/*.jsonl`のローカルトランスクリプトを一次ソースにし、`requestId`、モデル、input/output、5分/1時間cache write、cache read、server tool usageを取り込みます。

取り込みで外せない前提が2つあります。**1つのAPIレスポンスは同じ`requestId`を持つ複数のassistantレコードへ分割されて書かれ**（実測で全requestの79%）、真のusageを持つのは`stop_reason`が付いた最終レコードだけです。先行レコードは暫定値なので、最初のレコードを採用すると過小計上になります。metsukeは最終レコードを採用します（重複なので合算はしません）。

もう1つは`usage.iterations`です。**`advisor_message`と`fallback_message`のiterationは別モデルの利用量で、top-level usageには含まれません。** advisor toolやserver-side fallbackを使うと、これを読まない限り丸ごと欠落します。

```text
transcript / hooks / OTel補完
  → archive（無加工原本）
  → ledger.db（トークン等の事実）
  → 読み出し時に期間付き単価表とJOIN
  → statusline / CLI / local dashboard
```

金額はDBへ保存せず、読み出し時に再計算します。そのため、単価や定義を直せば全履歴へ遡及できます。サブエージェント費用は、走行した時刻のたまたまのプロンプトではなく、起動（spawn）した起点の人間指示へ因果帰属します。実運用検証では、旧方式と行き先が変わる費用がサブエージェント系の約4分の1、総コストの約5%あり、プロンプト順位も数百位から1桁へ逆転する例がありました。完了通知（task-notification）後の作業も起点へ畳み込み、日次総額を変えずに「この指示が引き起こした総コスト」を見えるようにしています。

### 計測の設計と限界

どこまでを確定額として算定でき、どこからが推定で、何が原理的に算定できないか。そして計測値そのものの限界。これらは数字を疑うときに必要になりますが、コストを下げる行動を選ぶ場面では要りません。巻末の[付記: metsukeの算定範囲と計測の限界](#付記-metsukeの算定範囲と計測の限界)へ移しました。

ここで押さえるのは1点だけです。**metsukeが出すのは確定額・決定論的レンジ・統計的推定の3層で、推定を確定総額へ混ぜません。** 表示された金額は下限値になり得ます。

---

## 3. コストを最適化するときの注意点

| 嵩みやすいパターン | なぜ増えるか | 品質を落とさない行動 |
|---|---|---|
| 1セッションで別タスクを続ける | 全会話・読込結果を毎ターン持ち回る | タスク境界で`/clear`または新セッション。必要事項だけhandoff |
| 必要な作業中に早すぎる`/compact`を繰り返す | 要約と新しいcache write、判断理由の欠落 | 続行に必要なときだけ実施。却下案・決定・次の一手を先に短く残す |
| 5分/1時間をまたいだ重い再開 | cacheが失効し、大きなプレフィックスのprefillをやり直す | 短い中断ならTTL内に一区切り。長く離れるならhandoffして新規開始 |
| 巨大な`CLAUDE.md`、過剰な常駐拡張 | `CLAUDE.md`は毎requestへ入り、MCPも名前等の常駐分や利用時のschemaが増える | `/context`と`/mcp`で実測。不変の最小ルールだけ常駐し、不要MCPを外す |
| ツール定義・モデルを頻繁に切り替える | この2つだけがプレフィックス全体を失効させる（§2の失効粒度） | 同種作業をまとめる。MCP着脱とモデル変更はタスク境界へ寄せる |
| 高価なモデルを固定 | 単価差が全requestへ効く | 難所の計画・設計だけ上位、定型実装・検索はSonnet/Haiku等へ |
| 無制限な並列展開 | サブエージェントごとにAPI loopが増える | 調査範囲、成果物、最大人数、停止条件を決める |
| 曖昧な依頼で作って戻す | 読み直し・大diff・説明・再生成を二重払い | 大きな変更は先に計画と変更対象を確認。受入条件を最初に書く |
| 長いstdout、ログ、生成物を丸ごと読む | tool_resultが次ターンの入力になる | `rg`、行範囲、要約、失敗箇所だけに絞る |
| 「安くする」だけをKPIにする | 弱いモデル・過剰分割で手戻り増 | completed率、quality、reworkと費用を同時に見る |

### 実測: どのレバーが実際に効いたか

上の表は原理ですが、レバーごとの実効幅は桁が違います。metsukeプロジェクトの9セッション（334 request、2026-07-25時点）で測った結果です。

**離席時間とプレフィックス再作成**

| 直前requestからの間隔 | 件数 | 平均cache write | prefixに対する再書込率 |
|---|---:|---:|---:|
| 5分未満 | 312 | 3,833 | 2.6% |
| 5〜60分 | 15 | 4,827 | 2.7% |
| **60分超** | **4** | **138,356** | **73.0%** |

連続作業中はキャッシュがほぼ正常に効いており（再書込率2.6%）、削る余地はほとんどありません。効いていたのは離席の方でした。1時間TTLを越えて大きなセッションへ戻ると、プレフィックス全体を`×2`で作り直します。実測では72分の中断後の1 requestが+425,826トークン（当時のprefix 447,150）を書き直し、実効851,652トークンを消費しました。

プレフィックスの8割超を書き直したrequestは4件だけですが、その実効合計1,321,182トークンは9セッション全体の**13%**でした。ユーザー入力は37文字です。

判断は「何ターン経ったか」ではなく「これから1時間以上離れるか」で行います。復帰コストは`prefix × 2`なので、prefixが数万トークンを超えていれば、離席前にhandoffして新セッションで再開する方が安くなります。

**常駐情報（`CLAUDE.md`）の実際の重み**

| 対象 | 1セッション（37 request）の実効コスト | 平均prefixに対する比率 |
|---|---:|---:|
| `CLAUDE.md` 300トークン | 1,680 | +0.15% |
| `CLAUDE.md` 600トークン | 3,360 | +0.29% |
| 「どこに何があるか」の探索（実測1,723トークン） | 7,237 | — |

常駐分と探索結果は**同じキャッシュ階層に乗る**ため、以降のrequestで0.1×が掛かる点は双方同じです。差はサイズだけで、`CLAUDE.md`側は書込が`×2`になる分だけ倍率が不利になります。つまり「置かない方が安い」の節約幅は平均prefixの0.3%程度しかなく、コストは判断軸になりません。

判断軸はコストではなく、探索の往復と誤爆です。実測ログには、ディレクトリ名やテスト実行コマンドを推測して探しに行く痕跡が残っていました。数百トークンで消える種類のコストなので、`CLAUDE.md`は「小さく保つ」が正しく、「置かない」は不要です。目安は300〜600トークンで、現行のディレクトリ構成・テスト実行コマンド・ドキュメントの入口に絞ります。

### $150/日の運用ルール

上限超過を個人の失敗へしないため、判断の時点を3つに分けます。

- **着手前:** 難易度、変更範囲、モデル、サブエージェント数、受入条件を決める
- **実行中:** statuslineの当日累積、burn rate、着地予測、高額promptを確認する
- **終了後:** 「何ドル使ったか」ではなく「どのレバーが動いたか」と成果を記録する

metsukeの予算警告は自動停止ではありません。誤爆で作業を壊さないため、警告と代替行動の提示に留めます。

```sh
# ~/.metsuke/config.env
METSUKE_BUDGET_DAY=150
METSUKE_BUDGET_WARN_ENABLED=1
```

これは、この端末のAPI換算値へ置く参考線であり、チーム合算のhard limitではありません。AnthropicのTeam / seat-based Enterpriseのusage credit上限は組織・seat・ユーザー単位の**月次**設定で、処理前判定のため最後の1 request分だけ超える場合もあります。社内の$150/日は別の運用ルールとして、警告を手前に置き、重いタスクの予定と日内ペースを共有し、チーム全体の管理画面を請求の正とします。個人枠へ人数で機械的に等分し、個人を責める運用にはしません。

たとえば、チーム合算の管理画面に対して次の段階を置けます。これは導入例であり、業務の緊急度と管理画面の更新遅延に合わせて調整します。

| チーム合算 | チームの行動 |
|---:|---|
| $105（70%） | 当番がburn rateと高額タスクの予定を確認する |
| $127.50（85%） | 重い新規タスクの開始前に共有し、品質を保てる場合のモデル変更・並列数・翌日への延期を選ぶ |
| $150（100%）以上 | 緊急でない重い新規作業は翌日へ回す。緊急作業は止めず、翌営業日に原因、得られた成果、再発防止の要否を15分で確認する |

判断材料は個人ランキングではなく、チーム合算のペースと高額指示の**支配費目**です。

---

## 4. これまでの自分の使い方を理解するデモ

この節のコマンドは**metsukeを導入した端末（ワークショップではファシリテーター）向け**です。参加者側は導入不要の読み取り専用スクリプト`scripts/cc-cost-peek.py`だけを使います（→ [ワークショップ運営](./claude-code-cost-workshop.md)）。

### デモ0: 計測を信じてよいか（2分）

```sh
metsuke doctor
metsuke prices
metsuke config
```

**観察点:** `state_freshness`、未知モデル、未価格server tool、quarantine、単価の最終確認日、
日次予算。`fail`、未知モデル、未価格toolがあれば、ランキング分析より先に計測範囲を確認します。

**公式実額との突合はここでは行いません。** `metsuke cost status`が出す`unexplained residual`と
Auto visible shareは、事前にCost APIを同期している場合にだけ意味を持ちます。本書はCost APIを
利用しない前提なので、同期していない環境では該当ビューが0行になり、これらの値は表示されません。
判断材料はローカル観測とAPI単価換算値だけで組み立てます（→ 巻末の付記）。

Claude Code側では、別途`/status`で認証レーン、`/context`でコンテキスト内訳、`/mcp`でMCPごとの負荷を確認します。APIキーの値そのものは画面へ出しません。

**データがない場合:** `ledger unavailable`なら`metsuke sync`を実行します。それでも無ければ、デモ4の構造説明へ切り替え、数値を作らないでください。

### デモ1: 今日のペースを見る（3分）

```sh
metsuke today
metsuke week
```

**観察点:** 今日の累積、直近30分のburn rate、同曜日ペース、着地予測。$150に近いかだけでなく「今も燃えているか」を見ます。朝など比較対象の同時刻累積が小さい時間は、pace倍率を参考値として扱います。

**期待する学び:** 日次総額は事後の通知、burn rateと着地予測は実行中の意思決定です。

**次の行動:** 着地予測がチームの注意線を超えるなら、これから始める重いタスクを共有し、モデル、サブエージェント数、実施日のどれを変えるか決めます。個人端末の値はチーム合算と混同しません。

### デモ2: 高額な指示を因果でたどる（4分）

```sh
metsuke view period --days 7 --open
metsuke explain last --html --open
```

または、ブラウザで横断的に見る場合:

```sh
metsuke dashboard open
```

**観察点:** p50/p90/p99、高額prompt、支配費目、request数、サブエージェント数、中断。高額promptには、起点から派生したサブエージェントと完了通知後の作業も含まれます。

**期待する学び:** 「長い依頼文だから高い」とは限りません。cache read、cache creation、output、input、server toolのどれが支配したかで打ち手が変わります。

**次の行動:** 支配費目をひとつ選び、cache readならタスク境界、cache creationなら失効原因、outputなら成果物の粒度、サブエージェント費なら役割重複を次に確認します。

**データがない場合:** 記事の課金式へ仮のトークン数を入れるだけに留め、個人傾向とは呼びません。

### デモ3: キャッシュの再構築を見る（4分）

```sh
metsuke view cache --days 28 --open
metsuke ttl-review --days 28
```

**観察点:** `ttl_expiry`、`compaction`、`model_switch`、`config_change`、`interruption`、`unknown`。`unknown`の総数だけを削減目標にせず、read喪失側と既知の偽陽性を分けて読みます。

**期待する学び:** 離席をすべて悪とするのではなく、再構築費が十分大きいかを確認してからTTL施策を続けます。`ttl-review`は28日・10稼働日未満ならデータ不足と判定し、暦日あたり$5未満または全cache writeの10%未満なら優先度を下げます。

**次の行動:** `continue_experiment`なら候補施策を1本だけ記録し、`insufficient_data`なら観測を続け、`deprioritize`ならTTLより支配費目の大きい課題を優先します。

### デモ4: 起動固定費と並列展開を見る（2分）

dashboardの分布・プロンプト詳細で、同一モデルのセッション起動contextとagent構成を比較します。必要に応じて:

```sh
metsuke task status
metsuke nudges
```

**観察点:** MCPや`CLAUDE.md`変更後に起動contextが増えていないか、サブエージェント費が高い指示で本体も同じ調査を繰り返していないか。現行Claude CodeではMCP tool searchにより未使用schemaは遅延ロードされるため、「MCP数」だけで結論を出しません。一方、実運用では起動固定費が短期間に約4割増えて数万トークン規模になった事例があり、`/context`・`/mcp`と前後比較を併用して整理の判断材料にしました。

**次の行動:** 不要な常駐情報が増えたなら1項目だけ外して前後比較します。役割重複があれば、次回は最大人数と各サブエージェントの調査範囲・停止条件を依頼時に指定します。

### デモ5: 個人データを施策へ変える（2分）

```sh
metsuke mark start \
  --category context-hygiene \
  --hypothesis "タスク境界でhandoffすると高額promptのp90が下がる" \
  --expected "p90低下、completed率とreworkは悪化しない"

# 1〜2週間、通常どおり作業

metsuke mark end
metsuke mark verdict MARKER_ID win \
  --note "p90低下。completed率とreworkの悪化なし"
```

`MARKER_ID`は`mark start`または`mark end`で表示されたIDへ置き換えます。施策終了後は前後期間、休暇・モデル変更などの外生要因、品質・手戻りを確認し、`win / loss / inconclusive`を人間が記録します。同時に試す施策は2本以下、できれば1本にします。

### デモ中に完成させる記録

数値を眺めて終わらせず、発表中に次の1行を埋めます。

| 実測した事実 | 解釈 | 明日変える行動 | 1〜2週間後の判定 |
|---|---|---|---|
| 例: 高額promptの支配費目はcache creation | タスク中断後の再作成が候補 | 長い離席前にhandoffを残す | p90低下、completed率・rework悪化なし |

ここでいうcompleted率は「着手した対象作業を完了した割合」、reworkは「完了後に同じ原因でやり直した回数または時間」です。qualityは、テスト結果、レビュー差し戻し、障害など、チームですでに使っている指標を1つ選びます。

---

## 5. これからの実践

### 明日から

- タスクが変わったら`/clear`または新セッション
- 大きな変更は実装前に対象ファイルと受入条件を確認
- サブエージェントへは調査範囲、成果物、最大人数、停止条件を指定
- 高価モデルは難所へ限定し、機械的実装では切り替えを検討
- 日中はstatusline、異常時は`metsuke doctor`、高額時は`metsuke explain last`

### 毎週15分

1. 日次総額と高額promptのp90/p99を見る
2. 支配費目と、起動context・cache喪失・サブエージェント比率を確認する
3. 品質、completed率、reworkも確認する
4. 改善レバーをひとつ選び、markerを開始する
5. 前週施策へ`win / loss / inconclusive`を付ける

### チームで共有する最小フォーマット

```text
事実:
  今週の高額側は [cache creation / context / output / 並列展開] が支配

仮説:
  [行動] を変えると [指標] が下がる

ガードレール:
  completed率 / quality / reworkを悪化させない

次の1週間:
  施策は1本、担当、開始日、判定日
```

## まとめ

Claude Codeのコストは、プロンプトの文字数だけでは決まりません。会話履歴、読み込んだファイル、ツール定義、キャッシュの作成と再利用、出力、server tools、サブエージェントの全requestが積み上がります。

最も効く順番は、まず請求レーンと計測ヘルスを確認し、次に高額側の支配費目を特定し、最後に品質を守った小さな行動実験へ変えることです。$150を守ること自体ではなく、**同じ$150で、手戻りを増やさず、より多くの成果を得ること**を目標にします。

---

## 付記: metsukeの算定範囲と計測の限界

本文§2から移した節です。表示された金額をどこまで信じてよいかを判断するときに読みます。

### コストをどこまで算定できるか

ここでいう「確定」は、Anthropicの請求書と一致したという意味ではなく、ローカルに観測されたusageと
適用単価から一意に計算できるという意味です。Cost APIを引けるかは端末ではなくアカウント種別
（§1の請求レーン）で決まり、引けないレーンが存在するため必須データ源にせず、「その他の算定方法」に
置きます。

#### 確定として算定できるコスト

| 対象 | 算定方法 |
|---|---|
| transcriptに残った通常request | input、output、cache read、5分/1時間cache creationの実測値 × request日時点のモデル単価 |
| `stop_reason`付きの中断request | 記録されたoutputを含めて通常requestと同様に計上 |
| サブエージェント | 各agentのrequestを個別計上し、spawn元の人間指示へ因果帰属 |
| transcriptで観測されたserver tool | `server_tool_use`の実測回数 × tool単価。Web Searchは1検索$0.01、Web Fetchの直接料金は$0 |
| Fast・Batch・地域係数 | requestに`speed`、`service_tier`、`inference_geo`が記録されている場合に適用 |
| **advisor tool・fallbackが使う別モデル** | `usage.iterations`の`advisor_message` / `fallback_message`を、**そのiteration自身のモデル単価**で計上。top-level usageには含まれないため、これを読まないと丸ごと欠落する |
| OTelでのみ観測された背景requestのトークン数 | OTelの`input` / `output` / `cache_read`はAPIレスポンスのusage由来の実測値。欠けている属性が金額を動かさないrequest（cache creationが0など）はこれで一意に計算できる |

トークン数の一次情報はtranscriptです。OTelは同じusageを属性を落として投影したものなので、
**同じrequestについてOTelがtranscriptより正確になることはありません**（OTelには5分/1時間の内訳、
`service_tier`、`inference_geo`、server toolの帰属が無い）。OTelの役割はtranscriptに現れない
requestのカバレッジ補完です。

#### 推定できるコスト

レンジには性質の違う2種類があります。**決定論的レンジ**は欠けている属性の取りうる値が有限で、
原理的に上下限が確定するもの。**統計的レンジ**は原記録そのものが無く、分布から当てるものです。
前者の方がはるかに狭く、扱いも違います。

| 対象 | レンジ種別 | 推定方法・レンジ |
|---|---|---|
| OTel-only requestのcache creation | **決定論的** | TTL内訳が不明なため`×1.25`〜`×2.00`の上下限。実測では全cache creationの5分:1時間比は約34:66 |
| assistant行が完全に欠落した中断 | 統計的 | 直前requestから求める入力側推定＋同一モデルのoutput p50/p90 |
| `stop_reason`なしの途中切断output | 統計的 | 同一モデルの正常requestにおけるoutput p50/p90 |
| API error・失敗リトライ | 統計的 | 下限$0、同一sessionの成功request費p50/p90を露出レンジとして表示 |

これらは請求された事実ではないため、`v_daily`の確定額へ自動加算しません。決定論的レンジは
`cost_lo_usd` / `cost_hi_usd` として確定額とは別列で保持します。

#### その他、何かしらの方法で算定できるコスト

| 対象 | 方法・位置づけ |
|---|---|
| OTelのWeb Search | `query_source=web_search_tool`を1 request＝1検索として$0.01を補完。transcript実測値があれば実測を優先 |
| **SDK推計値（OTelの`cost_usd`）** | Claude Code自身が別の単価表で計算した**第2推計器**。総額へは加算せず、2層の診断に使う。**層1**: 同一requestのトークン数がtranscriptと一致するか（同一起源なので不一致は取り込みバグのシグナル）。**層2**: SDK costがmetsukeの上下限レンジに収まるか（外れれば同梱単価のズレか属性欠損の想定違い） |
| Auto利用に伴う観測コスト増分 | permission mode別に、同モデル・同規模・同種タスクのOTel費用を比較する。`unknown`は欠測なので帯で読み、差をAuto判定の費用とは断定しない |
| Cost API / Usage API | 公式の日次実額・利用量とUTC日で突合し、未説明残差を求める。**本書の運用では使わない**（引ける条件が限られるため。→ 末尾の補足） |
| 月次請求額 | `metsuke invoice`で登録し、月次ledger総額と突合 |
| Auto on/off校正実験 | 同型タスクを複数回実施して差を比較。上記で説明できない場合の低優先度手段 |

#### 算定できないコスト

| 対象 | 算定できない理由 |
|---|---|
| Auto判定そのもののトークン費（課金対象かどうかを含む） | 判定に対応するrequestをローカルtranscript/OTelで識別できず、親requestのtoken/cache列とも対応付けられない。「独立requestとして発生していない」のか「発生しているが両ソースに計器が無い」のかを区別できないため、0円とも見積り値とも扱わない |
| Auto期間と通常期間の費用差のうちAuto判定に起因する分 | 判定の費用を独立に観測できないため、観測された費用差を判定へ帰属できない。相関として読むに留める |
| 完全欠落した中断の正確なinput/output | usageの原記録が存在しない |
| API error・途中切断の正確な請求額 | 部分処理が請求されたかをローカル情報だけでは判断できない |
| OTel-only requestのrequest単位の地域・server tool | OTelに属性がなければ日次集計から個別requestへ逆配分できない |
| Server-side Code Executionのローカル直接料金 | 実行時間と無料枠消費がローカルにない。今回は対象外。Cost APIが使える場合だけ参考値を取得可能 |
| 外部MCPサービスの独自料金 | Anthropic請求の対象外であり、metsukeでは意図的に計上しない |
| 定額プランにおける1 requestの「実請求額」 | Pro/Max・Team/Enterpriseのシート枠は請求が定額であり、requestごとの請求額という概念が存在しない。metsukeのUSDはAPI単価換算値であって請求額ではない |

#### 合計値の読み方

レンジの性質が違うので、2段階で読みます。

```text
確定額                = TTL内訳まで判明しているrequestの計算値
確定レンジ（決定論的）  = 確定額 + TTL不明分の ×1.25 〜 ×2.00
推定利用額レンジ（統計的）= 確定レンジ + 中断・エラー等のp50/p90
```

`metsuke`では確定額を`cost_usd`、決定論的レンジを`cost_lo_usd` / `cost_hi_usd`として別列で持ちます。
統計的推定は`v_daily`の確定額へ自動加算しません。

これは請求額ではなく、API単価換算の利用量です。定額プランなら請求額は定額であり、この値がそのまま
請求へ現れることはありません。確定額と推定額は必ず分けて表示し、推定額を確定総額へ混ぜません。

### 計測値の限界

- 中断時にassistant行自体が無い、または`stop_reason`が無いoutputは未計上。`stop_reason`付き実数は計上するが、総額はなお下限値になり得る
- 完全欠落中断は入力側下限と同一モデルoutputのp50/p90を、API errorは0〜同一session成功requestのp90を**確定総額とは別の推定レンジ**で表示する
- 一部の背景機能はトランスクリプトに現れず、OTel補完がないと欠ける
- OTelの`query_source=web_search_tool`は1 request=1検索として`web_search_requests:1`を補い、$0.01を計上する。transcriptにusageがある行は観測値を優先する
- Server-side Code Executionの直接料金は実行時間と無料枠消費がローカルに無いため対象外
- 外部MCPサービス独自の料金はAnthropic請求ではないため対象外
- **外部エージェントへ実装を委譲する運用では、委譲先の探索・実装コストが計測範囲の外へ出る。** Claude Code側のトークンが減っても総コストが減ったとは限らず、「安くなった」と読む前に委譲先の利用量を別途確認する。委譲先が読む規約ファイル（Codexなら`AGENTS.md`）を置かないと、委譲のたびに委譲先でリポジトリ探索が繰り返されるが、その費用はledgerに現れない
- APIエラー、リトライ、途中切断の課金有無はローカル証拠だけでは確定できず、統計的推定レンジと確定額を混同しない
- OTelでのみ観測されたrequestはcache creationのTTL内訳を持たないため、確定額から外し`×1.25`〜`×2.00`の決定論的レンジで持つ。上限へ張り付けて確定額に入れない
- 同一`requestId`の分割レコードは最終レコード（`stop_reason`付き）を採用する。先行する暫定レコードを採ると過小、全レコードを合算すると過大になる
- `usage.iterations`の`advisor_message` / `fallback_message`は別モデルの利用量で、その単価が同梱表に無ければコストはNULLになる（0円扱いにしない）
- cache identityの`unknown`には実際の喪失と報告値由来の偽陽性が混在する
- ローカル日次はJST等の端末ローカル時刻、請求画面はUTC境界の場合がある
- 同梱単価が古い、または未知モデルなら正確なUSDを出せない
- transcript・archiveにはコードやプロンプトを含むため、共有用に生データを持ち出さない

よって「小数点以下まで一致する請求書」ではなく、原因を比較し行動を変えるための意思決定メーターとして使います。月次には請求側と突合します。

---

## 付記: 公式Cost APIという選択肢（本書の運用では未使用）

metsukeは請求実額のアンカーを持たず、ローカル観測とAPI単価換算で完結させています。組織で従量課金を
使っている場合に限り、公式の実額と突合する道もあるため、選択肢として要点だけ残します。

**引ける条件が限られる。** `cost_report`にはAdmin key（Console → Settings → Admin keys、adminロール、
`sk-ant-admin01-`で始まる。通常のAPIキーとは別物）が要ります。**Admin APIは個人アカウント非対応**の
ため、個人のPro/Maxでは引けません。Team/Enterpriseのシート利用も`cost_report`はAPI従量課金分のみなので
対象外、Claude Enterprise（claude.ai組織）はAnalytics API keyで別API、Bedrock等は各クラウドの管理画面に
なります。Console組織を持っていても、Claude Codeがサブスクリプションログインで認証していれば該当行は
0件です。

**サブスクリプション利用では実額アンカーが原理的に存在しません。** 定額の月次請求は利用量と連動せず、
Claude Code Analytics APIが返すのも`estimated_cost`、つまりAnthropic側の推計です。metsukeの推計と
計算経路が違うため独立したクロスチェックにはなりますが、校正の基準にはできません。

**引ける場合は、合計値の読み方が変わります。** 同一費目について`公式実額 = 確定額 + 未説明残差`が
成立し、推定額は総額への加算対象ではなく残差の内訳候補になります。`確定額 + 推定額 + 残差`は
二重計上です。

**ただし範囲の一致が前提です。** Priority Tierはcost endpointに含まれない、default workspaceは
`workspace_id=null`で`workspace_ids[]`に掛からない、日次粒度・UTC境界・約5分の反映遅延がある、
ユーザー単位の内訳が無い、といった制約があります。いずれかに該当すると、残差は「metsukeの取りこぼし」
ではなく「範囲のずれ」を意味します。

## 付記: metsukeで参照した設計・検証

- `README.md`, `docs/00-vision.md`, `docs/01-architecture.md`
- `docs/METRICS.md`, `docs/PRICES.md`, `docs/06-open-questions.md`, `docs/BENCH.md`
- `docs/adr/0001-transcripts-as-primary-source.md`
- `docs/adr/0008-compact-interventions.md`
- `docs/adr/0009-causal-prompt-attribution.md`
- `docs/adr/0010-notification-prompt-folding.md`
- `docs/cli/commands.md`, `docs/cli/contract.md`
- `src/metsuke/prices.json`, `src/metsuke/views.sql`, `src/metsuke/cli.py`
