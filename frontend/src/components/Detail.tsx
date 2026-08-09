import type {
  PromptRequest,
  PromptResponse,
  RequestMeta,
  SessionResponse,
} from "../types";
import { useState } from "preact/hooks";
import { detailQuery } from "../url";

function timestamp(value: number, timezone: string): string {
  try {
    return new Intl.DateTimeFormat("ja-JP", {
      dateStyle: "medium",
      timeStyle: "medium",
      timeZone: timezone,
    }).format(new Date(value * 1000));
  } catch {
    return new Date(value * 1000).toISOString();
  }
}

function BackButton({ onBack }: { onBack: () => void }) {
  return (
    <button type="button" class="detail-back" onClick={onBack}>
      ← 元の画面へ戻る
    </button>
  );
}

function Warning({ count }: { count: number }) {
  return count > 0 ? (
    <div class="warn-banner" role="status">
      未知価格の request が {count.toLocaleString()} 件あります。表示合計は不完全です。
    </div>
  ) : null;
}

function TraceForm({
  csrfToken,
  sessionId,
  promptId,
}: {
  csrfToken: string | null;
  sessionId: string;
  promptId?: string;
}) {
  if (!csrfToken) {
    return null;
  }
  return (
    <form class="detail-trace" method="post" action="/trace-jobs">
      <input type="hidden" name="csrf_token" value={csrfToken} />
      <input type="hidden" name="session_id" value={sessionId} />
      {promptId ? <input type="hidden" name="prompt_id" value={promptId} /> : null}
      <button type="submit" class="apply">
        traceで見る
      </button>
    </form>
  );
}

function DetailLink({
  detail,
  id,
  request,
  onNavigate,
  children,
}: {
  detail: "prompt" | "session";
  id: string;
  request: RequestMeta;
  onNavigate: (query: string) => void;
  children: preact.ComponentChildren;
}) {
  const query = detailQuery(detail, id, request);
  return (
    <a
      href={`?${query}`}
      onClick={(event) => {
        event.preventDefault();
        onNavigate(query);
      }}
    >
      {children}
    </a>
  );
}

interface RequestGroup {
  id: string | null;
  requests: PromptRequest[];
  firstTs: number;
}

function requestGroups(requests: PromptRequest[]): RequestGroup[] {
  const groups = new Map<string, RequestGroup>();
  for (const request of requests) {
    const key = request.agent_id ?? "__main__";
    const group = groups.get(key);
    if (group) {
      group.requests.push(request);
      group.firstTs = Math.min(group.firstTs, request.ts);
    } else {
      groups.set(key, { id: request.agent_id, requests: [request], firstTs: request.ts });
    }
  }
  return [...groups.values()].sort((a, b) => {
    if (a.id === null) return -1;
    if (b.id === null) return 1;
    return a.firstTs - b.firstTs;
  });
}

function sumToken(group: RequestGroup, field: keyof PromptRequest): number {
  return group.requests.reduce((sum, request) => sum + Number(request[field] ?? 0), 0);
}

function groupMoney(group: RequestGroup): string {
  const known = group.requests.flatMap((request) =>
    request.amount.raw === null ? [] : [request.amount.raw],
  );
  if (known.length === 0) return "—";
  return `$${known.reduce((sum, value) => sum + value, 0).toLocaleString("en-US", {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  })}`;
}

function RequestBreakdown({ requests, timezone }: { requests: PromptRequest[]; timezone: string }) {
  const groups = requestGroups(requests);
  const [expanded, setExpanded] = useState<Record<string, boolean>>(() =>
    groups.length === 1 ? { [groups[0]?.id ?? "__main__"]: true } : {},
  );
  return (
    <div class="table-wrap">
      <table class="rank-table detail-table request-groups">
        <thead>
          <tr>
            <th scope="col">時刻</th>
            <th scope="col">model</th>
            <th scope="col">agent</th>
            <th scope="col" class="num">input</th>
            <th scope="col" class="num">cache read</th>
            <th scope="col" class="num">cache作成</th>
            <th scope="col" class="num">output</th>
            <th scope="col" class="num">tools</th>
            <th scope="col" class="num">金額</th>
            <th scope="col">状態</th>
          </tr>
        </thead>
        {groups.map((group) => {
          const key = group.id ?? "__main__";
          const open = Boolean(expanded[key]);
          const cacheCreation = group.requests.reduce(
            (sum, request) => sum + (request.cache_w5m_tok ?? 0) + (request.cache_w1h_tok ?? 0),
            0,
          );
          return (
            <tbody key={key} class="request-group">
              <tr class="request-group-head">
                <th colSpan={10} scope="rowgroup">
                  <button
                    type="button"
                    class="request-group-toggle"
                    aria-expanded={open}
                    onClick={() => setExpanded((previous) => ({ ...previous, [key]: !open }))}
                  >
                    <span aria-hidden="true">{open ? "▾" : "▸"}</span>
                    <strong>{group.id === null ? "main" : group.id.slice(0, 8)}</strong>
                    <span>{group.requests.length.toLocaleString()} requests</span>
                    <span>{groupMoney(group)}</span>
                    <span>
                      input {sumToken(group, "input_tok").toLocaleString()} · cache read{" "}
                      {sumToken(group, "cache_read_tok").toLocaleString()} · cache作成{" "}
                      {cacheCreation.toLocaleString()} · output {sumToken(group, "output_tok").toLocaleString()}
                    </span>
                  </button>
                </th>
              </tr>
              {open
                ? group.requests.map((item) => (
                    <tr key={item.request_id}>
                      <td>{timestamp(item.ts, timezone)}</td>
                      <td>{item.model ?? "?"}</td>
                      <td>{item.agent_id ?? "—"}</td>
                      <td class="num">{(item.input_tok ?? 0).toLocaleString()}</td>
                      <td class="num">{(item.cache_read_tok ?? 0).toLocaleString()}</td>
                      <td class="num">
                        {((item.cache_w5m_tok ?? 0) + (item.cache_w1h_tok ?? 0)).toLocaleString()}
                      </td>
                      <td class="num">{(item.output_tok ?? 0).toLocaleString()}</td>
                      <td class="num">{item.tool_count.toLocaleString()}</td>
                      <td class="num">{item.amount.display}</td>
                      <td>{item.interrupted ? "中断" : ""}</td>
                    </tr>
                  ))
                : null}
            </tbody>
          );
        })}
      </table>
    </div>
  );
}

export function PromptDetail({
  data,
  onNavigate,
  onBack,
}: {
  data: PromptResponse;
  onNavigate: (query: string) => void;
  onBack: () => void;
}) {
  const { model } = data;
  return (
    <article class="detail-screen" data-detail="prompt">
      <header class="detail-header">
        <BackButton onBack={onBack} />
        <h1>prompt詳細</h1>
      </header>
      <section class="detail-card">
        <dl class="detail-meta">
          <dt>prompt ID</dt>
          <dd class="mono">{model.prompt_id}</dd>
          <dt>session</dt>
          <dd class="mono">
            <DetailLink
              detail="session"
              id={model.session_id}
              request={data.request}
              onNavigate={onNavigate}
            >
              {model.session_id}
            </DetailLink>
          </dd>
          <dt>API換算コスト</dt>
          <dd>{model.amount.display}</dd>
          <dt>request</dt>
          <dd>{model.requests.length.toLocaleString()}</dd>
          <dt>支配項</dt>
          <dd>
            {model.dominant.term} ({model.dominant.share_pct.toFixed(0)}%)
          </dd>
        </dl>
        <Warning count={model.unknown_cost_request_count} />
        <h2>prompt</h2>
        <p class="detail-prompt">{model.text ?? "—"}</p>
        <TraceForm
          csrfToken={data.csrf_token}
          sessionId={model.session_id}
          promptId={model.prompt_id}
        />
      </section>
      <section class="detail-card">
        <h2>request内訳</h2>
        <RequestBreakdown requests={model.requests} timezone={model.timezone} />
      </section>
    </article>
  );
}

export function SessionDetail({
  data,
  onNavigate,
  onBack,
}: {
  data: SessionResponse;
  onNavigate: (query: string) => void;
  onBack: () => void;
}) {
  const { model } = data;
  return (
    <article class="detail-screen" data-detail="session">
      <header class="detail-header">
        <BackButton onBack={onBack} />
        <h1>session詳細</h1>
      </header>
      <section class="detail-card">
        <dl class="detail-meta">
          <dt>session ID</dt>
          <dd class="mono">{model.session_id}</dd>
          <dt>project</dt>
          <dd>{model.project ?? "—"}</dd>
          <dt>期間</dt>
          <dd>
            {timestamp(model.first_ts, model.timezone)} — {timestamp(model.last_ts, model.timezone)}
          </dd>
          <dt>API換算コスト</dt>
          <dd>{model.amount.display}</dd>
          <dt>request</dt>
          <dd>{model.request_count.toLocaleString()}</dd>
          <dt>models</dt>
          <dd>{model.models.map(([name, count]) => `${name}: ${count}`).join("、")}</dd>
        </dl>
        <Warning count={model.unknown_cost_request_count} />
        <TraceForm csrfToken={data.csrf_token} sessionId={model.session_id} />
      </section>
      <section class="detail-card">
        <h2>prompt一覧</h2>
        <div class="table-wrap">
          <table class="rank-table detail-table">
            <thead>
              <tr>
                <th scope="col">prompt</th>
                <th scope="col">時刻</th>
                <th scope="col" class="num">request</th>
                <th scope="col" class="num">金額</th>
                <th scope="col">状態</th>
              </tr>
            </thead>
            <tbody>
              {model.prompts.map((item) => (
                <tr key={item.prompt_id}>
                  <td>
                    <DetailLink
                      detail="prompt"
                      id={item.prompt_id}
                      request={data.request}
                      onNavigate={onNavigate}
                    >
                      {item.text ?? item.prompt_id}
                    </DetailLink>
                  </td>
                  <td>{timestamp(item.ts, model.timezone)}</td>
                  <td class="num">{item.request_count.toLocaleString()}</td>
                  <td class="num">{item.amount.display}</td>
                  <td>
                    {item.unknown_cost_request_count
                      ? `未知価格 ${item.unknown_cost_request_count.toLocaleString()}`
                      : ""}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </section>
    </article>
  );
}
