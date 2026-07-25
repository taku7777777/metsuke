# ADR 0012: dashboardの主入口をクライアント描画（v2）へ移し、SSR-MPAを段階的に廃止する

日付: 2026-07-25 / 状態: 採択・実装済み（Phase 1・Phase 2完了）

## 文脈

[ADR 0011](0011-local-dashboard.md)はdashboard人間UIの方針として、server-side renderingのMPAを基本とし
JavaScriptはtrace生成進捗等の漸進強化に限定する、SPAとJS無効fallbackの二重実装をしない、と決めた
（ADR 0011 決定本文・§3「画面遷移をリソースとして扱う」）。

実装・運用の中で、列ソート・ホバー強調・画面間遷移といった操作がSSR-MPAでは毎回サーバ往復になり、
概要・期間・推移・キャッシュ・分布の5画面を同一の期間フィルタのまま切り替えて見比べるという
dashboardの中核体験（[08-dashboard.md](../08-dashboard.md) §1）が組めないという摩擦が確認された。

`0691e9e`（v2クライアントアプリ実装）・`fe7bd7e`（既定パスのv2切替、v1の`/v1/dashboard`移設）
（いずれも2026-07-23）で、TypeScript/Preactによるクライアント描画dashboard（以下v2）を実装し、
既に出荷した。本ADRはこの決定を事後的に記録する。

## 決定

人間向けdashboardの主入口を、**TypeScript/Preact + esbuildによるクライアント描画**（成果物は事前ビルド
してリポジトリへコミットし、利用者側にnode/npmを要求しない）へ移す。SSR-MPAは段階的に廃止する。

ここで廃止するSSR-MPAは、dashboardのindexとprompt/session詳細のデータ描画を指す。
HTTP到達前・クライアント起動前の状態を伝える`state_page`と、自己完結trace HTMLの待合室である
`trace_job_page`は意図的にサーバ描画のまま残す。したがって本決定は「HTMLをサーバで一切生成しない」
というSSR全廃ではない。ADR 0011 §4の「traceは静的HTMLのまま残す」も撤回しない。

## 根拠

1. 列ソート・ホバー強調・画面間遷移といったインタラクションが、MPAでは毎回サーバ往復になり体験として
   成立しなかった。
2. 概要・期間・推移・キャッシュ・分布の5画面を**同一の期間フィルタのまま切り替えて見比べる**のが
   このdashboardの中核体験であり、都度リロードするMPAでは組めなかった。

## ADR 0011との関係（supersedeの範囲）

ADR 0011のうち、次の1点（08 §17のS3）**だけ**を撤回する。

> 人間UIはserver-side renderingのMPAを基本とし、JavaScriptはtrace生成進捗等の漸進強化に限定する。
> （中略）SPAとJS無効fallbackの二重実装をしない。

ADR 0011の主題である以下は、引き続き有効である。

- 人間がpull型で調べる際の主入口を、動的なローカルWeb UIへ移す
- loopback（`127.0.0.1`）限定でしか待ち受けない
- DBはread-only（query-only reader）で、dashboardはDB writerにならない
- dashboardは設定変更・marker・approve等の状態変更UIを持たない（trace cache生成だけを許す）

ADR全体を無効化するものではない。

**撤回するのは結論であって、動機ではない。** ADR 0011および08-dashboard.md §5.1・§7・§9が
「SSRとSPA用rendererの二重実装」「JS無効fallbackの二重実装」を避けたかった動機は、単一保守者の
保守予算だった。この動機は今回も否定されない。v2への一本化は、SSR(v1)とSPA(v2)を恒久併存させず
最終的に単一実装へ収束させることで、むしろその動機を満たす方向に進む（下記「帰結・移行計画」）。
「SPAを採用する代わりに二重実装を容認する」という決定ではない。

## 現状（実態）

- `src/metsuke/dashboard/server.py`が単一のHTTPサーバである。`dashboard2/web.py`にサーバ実装はなく、
  `dashboard/routes`のquery・識別子契約をimportして使う。
- `/dashboard`と`/v2/dashboard`は同じv2 shellを返す。旧`/v1/dashboard`は削除済みである。
- v2は5つの比較画面に加え、`?view=prompt&id=...` / `?view=session&id=...`の詳細画面を持つ。
  JSON APIは5画面とprompt/session詳細の計7本で、すべて共有`viewmodel`を使う。
- `/prompts/<id>`・`/sessions/<id>`は、既存bookmarkを維持する互換入口として、既存の検証・
  prefix解決後にv2詳細URLへ303 redirectする。ledger値をHTML描画しない。
- 認証・read-only DB・launcher・trace生成・`viewmodel/`は単一の共有基盤である。indexおよび
  prompt/session詳細の二重rendererは存在しない。
- `/trace-jobs/<job_id>`の待合室、`/traces/<session_id>.html`の自己完結trace、HTTPエラーの
  `state_page`はSPA外の正当なサーバHTMLとして残る。

## 帰結・移行計画

- **Phase 1（完了）**: prompt/session詳細をv2へ移植した（JSON APIとクライアント画面）。
- **Phase 2（完了）**: SSR index・SSR prompt/session詳細と旧CSS/JSを削除し、単一rendererへ
  収束した。旧詳細pathは安全なv2 redirectとして維持する。
- `state_page`と`trace_job_page`は移行残ではなく、上記「決定」の境界に従って維持する。

## 受け入れたトレードオフ

- [08-dashboard.md](../08-dashboard.md) §9（:388）の「JavaScript無効の実ブラウザE2Eを必須にし、
  fallbackではなくMPAの基本動作として扱う」は成立しなくなる。v2はJavaScript前提のクライアント描画
  であり、JS無効環境は非対応になる。
- 同 §9（:379）が明示的に避けていたbuild step（esbuild）が入る。
- 対価として、ビルド成果物のdrift・型・テストをCIでゲートする（`.github/workflows/ci.yml`の
  `frontend` job: typecheck・test・`node frontend/build.mjs`実行後の`git diff`によるコミット済み
  バンドルの鮮度検査。実装済み）。

## 棄却した代替案

| 案 | 棄却理由 |
|---|---|
| SSR-MPAを維持しインタラクションを諦める | 列ソート・ホバー強調・5画面を同一期間フィルタで見比べるという中核体験が成立しない |
| v1/v2を恒久的に併存させる | 単一保守者の保守予算に反する。index画面の二重実装が固定化する |
