"""Small server-rendered pages that intentionally remain outside the v2 client app."""

from __future__ import annotations

import html


def _esc(value: object) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def _shell(title: str, content: str) -> str:
    """Render a CSP-safe server page using the shared committed v2 stylesheet."""

    return (
        '<!doctype html><html lang="ja"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        '<link rel="stylesheet" href="/v2/app.css">'
        f'<title>{_esc(title)}</title></head><body class="server-page">'
        f'<header><h1>{_esc(title)}</h1></header><main>{content}</main></body></html>'
    )


def trace_url(session_id: str, fragment: str = "") -> str:
    """Build the same-origin trace URL. Callers must pass an allowlist-validated ID."""

    return f"/traces/{session_id}.html{fragment}"


def trace_job_page(status: str, job_id: str, trace_target: str = "") -> str:
    """Render the intentional server-side waiting room for a standalone trace."""

    values = {
        "queued": ("traceを待機しています", "生成の順番を待っています。"),
        "running": ("traceを生成しています", "完了までこのページを更新できます。"),
        "ready": ("traceへ移動します", "生成したtraceをこのタブで開きます。"),
        "failed": (
            "traceを生成できませんでした",
            "再試行するか metsuke doctor を確認してください。",
        ),
    }
    title, message = values[status]
    action = (
        f'<p><a href="{_esc(trace_target)}">traceを開く</a></p>'
        if status == "ready" and trace_target
        else f'<p><a href="/trace-jobs/{_esc(job_id)}">状態を更新</a></p>'
    )
    content = (
        f'<p>{_esc(message)}</p>{action}'
        '<p class="backlink"><a href="/dashboard">dashboardへ戻る</a></p>'
    )
    return _shell(title, content)


def state_page(kind: str, *, retry_path: str = "/dashboard") -> str:
    """Render an HTTP/server state that cannot be delegated to the client app."""

    states = {
        "initial_sync": (
            "初期同期が必要です",
            "台帳がまだありません。Metsuke.appで初期同期を完了してから開き直してください。",
            "metsuke sync を実行し、解決しない場合は metsuke doctor を確認してください。",
        ),
        "busy": (
            "台帳を読み込み中です",
            "ingesterはそのまま動かしてください。短い時間をおいて再試行できます。",
            "",
        ),
        "unavailable": (
            "台帳を読み込めません",
            "ローカル台帳の状態を確認できませんでした。",
            "metsuke doctor を確認してください。",
        ),
        "not_found": (
            "詳細が見つかりません",
            "IDが存在しない、不正なprefixである、またはデータが削除済みです。",
            "",
        ),
        "stale": (
            "このページは古くなっています",
            "このページは古くなっています。再読み込みしてから、もう一度お試しください。",
            "",
        ),
        "port_conflict": (
            "dashboardを起動できません",
            "指定portは別のprocessが使用しています。別サービスへは接続していません。",
            "metsuke doctor を確認してください。",
        ),
        "loading": (
            "表示を準備しています",
            "集計が完了するまでお待ちください。別のタブへ移動することもできます。",
            "",
        ),
        "empty": (
            "選択期間にデータがありません",
            "期間またはprojectを変更して、別の投影を確認できます。",
            "",
        ),
        "response_too_large": (
            "表示件数を減らしてください",
            "安全な応答サイズを超えました。期間または一覧件数を小さくして再試行してください。",
            "",
        ),
    }
    title, message, help_text = states[kind]
    action = (
        f'<p><a href="{_esc(retry_path)}">再試行</a></p>'
        if kind == "busy"
        else '<p class="backlink"><a href="/dashboard">dashboardへ戻る</a></p>'
    )
    view_links = " ".join(
        f'<a class="viewtab" href="/dashboard?view={view}&amp;range=yesterday">{_esc(label)}</a>'
        for view, label in (
            ("overview", "概要"),
            ("period", "期間"),
            ("trend", "推移"),
            ("cache", "キャッシュ"),
            ("dist", "分布"),
        )
    )
    content = (
        f'<nav class="view-tabs" aria-label="表示">{view_links}</nav>'
        f'<p class="lead">{_esc(message)}</p><p class="dim">{_esc(help_text)}</p>{action}'
    )
    return _shell(title, content)
