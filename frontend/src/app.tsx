// Root of the client app. Owns: last-good content + revalidation state, the theme choice, and
// URL-driven navigation. The URL query is the source of truth — the app fetches it verbatim,
// renders the resolved `request` the API returns, and canonicalizes the URL in place
// (replaceState) so bare/preset queries settle to explicit windows without polluting history.
// Same-view refetches retain content; a monotonic token prevents late responses from winning.
// Preset/date edits pushState + refetch; popstate refetches. All of this is behaviour SSR
// cannot do without a full round-trip per interaction.
import { useCallback, useEffect, useRef, useState } from "preact/hooks";
import type {
  OverviewResponse,
  PromptResponse,
  RequestMeta,
  SessionResponse,
  ViewResponse,
} from "./types";
import { ApiError, fetchDetail, fetchOverview, fetchView } from "./api";
import { currentSearch, dayQuery, detailQuery, routeFromSearch, viewQuery } from "./url";
import { staleAge } from "./format";
import { Rail, type ThemeChoice } from "./components/Rail";
import { ViewTabs } from "./components/ViewTabs";
import { NodeScreen } from "./components/NodeView";
import { Hero } from "./components/Hero";
import { DailyChart } from "./components/DailyChart";
import { Composition } from "./components/Composition";
import { PromptsTable, SessionsTable } from "./components/Outliers";
import { DashboardSkeleton } from "./components/Skeleton";
import { PromptDetail, SessionDetail } from "./components/Detail";

const THEME_KEY = "metsuke.v2.theme";

function readTheme(): ThemeChoice {
  try {
    const stored = localStorage.getItem(THEME_KEY);
    if (stored === "light" || stored === "dark" || stored === "auto") {
      return stored;
    }
  } catch {
    // localStorage may be unavailable; fall back to auto.
  }
  return "auto";
}

function applyTheme(choice: ThemeChoice): void {
  const root = document.documentElement;
  if (choice === "auto") {
    root.removeAttribute("data-theme");
  } else {
    root.setAttribute("data-theme", choice);
  }
}

type ContentState =
  | { kind: "overview"; data: OverviewResponse }
  | { kind: "nodeview"; data: ViewResponse }
  | { kind: "prompt"; data: PromptResponse }
  | { kind: "session"; data: SessionResponse }
  | null;

// Metadata the rail needs, kept independent of the content status so it survives view switches.
type RailMeta = { request: RequestMeta; timezone: string };

export function App() {
  const [content, setContent] = useState<ContentState>(null);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<ApiError | null>(null);
  const [theme, setTheme] = useState<ThemeChoice>(readTheme);
  const [rail, setRail] = useState<RailMeta | null>(null);
  const [screen, setScreen] = useState<string>(() => routeFromSearch(currentSearch()).name);
  const loadToken = useRef(0);

  useEffect(() => {
    applyTheme(theme);
  }, [theme]);

  const load = useCallback((search: string) => {
    const route = routeFromSearch(search);
    const target = route.name;
    const token = ++loadToken.current;
    setScreen(target);
    setPending(true);
    setError(null);
    setContent((current) => (current && current.data.request.view !== target ? null : current));

    const onError = (reason: unknown): void => {
      if (token !== loadToken.current) {
        return;
      }
      setError(reason instanceof ApiError ? reason : new ApiError("error", 0));
      setPending(false);
    };
    const settle = (meta: RailMeta): void => {
      setRail(meta);
      if (currentSearch() !== meta.request.canonical_query) {
        history.replaceState(null, "", `?${meta.request.canonical_query}`);
      }
    };

    if (route.kind === "detail") {
      fetchDetail(route.name, search)
        .then((data) => {
          if (token !== loadToken.current) {
            return;
          }
          settle({ request: data.request, timezone: data.model.timezone });
          setContent(
            route.name === "prompt"
              ? { kind: "prompt", data: data as PromptResponse }
              : { kind: "session", data: data as SessionResponse },
          );
          setPending(false);
        })
        .catch(onError);
    } else if (target === "overview") {
      fetchOverview(search)
        .then((data) => {
          if (token !== loadToken.current) {
            return;
          }
          settle({ request: data.request, timezone: data.model.timezone });
          setContent({ kind: "overview", data });
          setPending(false);
        })
        .catch(onError);
    } else {
      fetchView(target, search)
        .then((data) => {
          if (token !== loadToken.current) {
            return;
          }
          settle({ request: data.request, timezone: data.model.timezone });
          setContent({ kind: "nodeview", data });
          setPending(false);
        })
        .catch(onError);
    }
  }, []);

  useEffect(() => {
    load(currentSearch());
    const onPop = (): void => load(currentSearch());
    addEventListener("popstate", onPop);
    return () => removeEventListener("popstate", onPop);
  }, [load]);

  const navigate = useCallback(
    (query: string) => {
      history.pushState(null, "", `?${query}`);
      load(query);
    },
    [load],
  );

  const selectView = useCallback(
    (target: string) => {
      navigate(rail ? viewQuery(target, rail.request) : `view=${target}`);
    },
    [navigate, rail],
  );

  const changeTheme = useCallback((choice: ThemeChoice) => {
    setTheme(choice);
    try {
      localStorage.setItem(THEME_KEY, choice);
    } catch {
      // persistence is best-effort
    }
  }, []);

  if (error) {
    return <ErrorScreen error={error} onRetry={() => load(currentSearch())} />;
  }

  return (
    <div class="layout">
      {rail ? (
        <Rail
          view={screen}
          request={rail.request}
          timezone={rail.timezone}
          theme={theme}
          onTheme={changeTheme}
          onNavigate={navigate}
        />
      ) : (
        <aside class="rail rail-skeleton" aria-hidden="true" />
      )}
      <main class={pending && content ? "cockpit is-pending" : "cockpit"} aria-busy={pending}>
        <ViewTabs current={screen} onSelect={selectView} />
        <Content
          key={screen}
          view={screen}
          content={content}
          onNavigate={navigate}
          onBack={() => history.back()}
          onSelectDay={(day) =>
            content?.kind === "overview"
              ? navigate(dayQuery("overview", content.data.request, day))
              : undefined
          }
        />
      </main>
    </div>
  );
}

function Content({
  view,
  content,
  onNavigate,
  onBack,
  onSelectDay,
}: {
  view: string;
  content: ContentState;
  onNavigate: (query: string) => void;
  onBack: () => void;
  onSelectDay: (day: string) => void;
}) {
  if (content?.kind === "overview") {
    return <Cockpit data={content.data} onSelectDay={onSelectDay} onNavigate={onNavigate} />;
  }
  if (content?.kind === "nodeview") {
    return <NodeScreen model={content.data.model} />;
  }
  if (content?.kind === "prompt") {
    return <PromptDetail data={content.data} onNavigate={onNavigate} onBack={onBack} />;
  }
  if (content?.kind === "session") {
    return <SessionDetail data={content.data} onNavigate={onNavigate} onBack={onBack} />;
  }
  return <DashboardSkeleton view={view} />;
}

function Cockpit({
  data,
  onSelectDay,
  onNavigate,
}: {
  data: OverviewResponse;
  onSelectDay: (day: string) => void;
  onNavigate: (query: string) => void;
}) {
  const { model, freshness } = data;
  const assumedPriceIsVisible =
    model.assumed_price_models.length > 0 &&
    (model.assumed_price_cost.raw !== null
      ? model.assumed_price_cost.raw >= 0.005
      : model.assumed_price_cost.display !== "$0.00");
  return (
    <>
      {model.unknown_cost_request_count > 0 ? (
        <div class="warn-banner" role="status">
          <span class="warn-mark" aria-hidden="true">
            ⚠
          </span>
          未知価格の request が {model.unknown_cost_request_count.toLocaleString()} 件あります。表示コストは下限値です。
        </div>
      ) : null}
      {assumedPriceIsVisible ? (
        <div class="warn-banner" role="status">
          <span class="warn-mark" aria-hidden="true">⚠</span>
          仮定単価（{model.assumed_price_models.join("、")}）由来 {model.assumed_price_cost.display} は、
          最安の公開単価を当てた下限値です。
        </div>
      ) : null}
      {freshness.stale ? (
        <div class="stale-banner" role="status">
          <strong>台帳の取込が遅れています。</strong> 経過 {staleAge(freshness.age_seconds)}。過去データを表示しています。
        </div>
      ) : null}

      <Hero kpis={model.kpis} />

      <section class="panel panel-wide panel-daily">
        <div class="panel-head">
          <h2 class="panel-title">日次コスト</h2>
          <p class="panel-note">選択範囲を帯・境界線・強調バーで表示。日をクリックでその日に絞り込み。</p>
        </div>
        <div class="chart-frame">
          <DailyChart daily={model.daily_costs} onSelectDay={onSelectDay} />
        </div>
      </section>

      <section class="panel panel-wide">
        <div class="panel-head">
          <h2 class="panel-title">費目構成</h2>
        </div>
        <Composition parts={model.cost_parts} />
      </section>

      <section class="panel panel-wide">
        <div class="panel-head">
          <h2 class="panel-title">provider内訳</h2>
        </div>
        <Composition parts={model.provider_costs} />
      </section>

      <div class="outlier-grid">
        <section class="panel">
          <div class="panel-head">
            <h2 class="panel-title">高額prompt</h2>
          </div>
          <PromptsTable
            rows={model.top_prompts}
            total={model.prompt_total_amount.raw ?? 0}
            request={data.request}
            onNavigate={onNavigate}
          />
          <p class="panel-foot">
            <a
              href={`?${viewQuery("period", data.request)}`}
              onClick={(event) => {
                event.preventDefault();
                onNavigate(viewQuery("period", data.request));
              }}
            >
              全 {model.top_prompt_count.toLocaleString()} 件を期間ビューで見る
            </a>
          </p>
        </section>
        <section class="panel">
          <div class="panel-head">
            <h2 class="panel-title">高額session</h2>
          </div>
          <SessionsTable
            rows={model.top_sessions}
            total={model.session_total_amount.raw ?? 0}
            request={data.request}
            onNavigate={onNavigate}
          />
        </section>
      </div>

      {model.cache_rebuilds.length > 0 ? (
        <section class="panel panel-wide">
          <div class="panel-head">
            <h2 class="panel-title">cache再作成</h2>
          </div>
          <div class="table-wrap">
            <table class="rank-table">
              <thead>
                <tr>
                  <th scope="col" class="head">
                    原因
                  </th>
                  <th scope="col" class="num">
                    req
                  </th>
                  <th scope="col" class="num">
                    金額
                  </th>
                </tr>
              </thead>
              <tbody>
                {model.cache_rebuilds.map((item) => (
                  <tr key={item.cause}>
                    <td class="head">{item.cause}</td>
                    <td class="num">{item.request_count.toLocaleString()}</td>
                    <td class="num">{item.amount.display}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </section>
      ) : null}

      {model.next_checks.length > 0 ? (
        <section class="panel panel-wide next-checks">
          <div class="panel-head">
            <h2 class="panel-title">次の確認</h2>
          </div>
          <ul class="next-check-list">
            {model.next_checks.map((item, index) => {
              const query = detailQuery(item.kind, item.target_id, data.request);
              return (
                <li key={`${item.kind}-${item.target_id}-${index}`}>
                  <a
                    href={`?${query}`}
                    onClick={(event) => {
                      event.preventDefault();
                      onNavigate(query);
                    }}
                  >
                    {item.label}
                  </a>
                  <span class="next-check-note">{item.amount.display} · {item.note}</span>
                </li>
              );
            })}
          </ul>
        </section>
      ) : null}
    </>
  );
}

function ErrorScreen({ error, onRetry }: { error: ApiError; onRetry: () => void }) {
  const message =
    error.kind === "unauthorized"
      ? "セッションが失効しました。Metsuke.app から開き直してください。"
      : error.kind === "initial_sync"
        ? "初回同期が完了していません。取込後に再読み込みしてください。"
        : error.kind === "network"
          ? "サーバに接続できませんでした。"
          : "データを取得できませんでした。";
  return (
    <div class="error-screen" role="alert">
      <p class="error-title">{message}</p>
      {error.kind !== "unauthorized" ? (
        <button type="button" class="apply" onClick={onRetry}>
          再試行
        </button>
      ) : null}
    </div>
  );
}
