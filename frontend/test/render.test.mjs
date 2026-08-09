// The browser-free render gate: the equivalent of an SSR curl-check for a client app.
//
// It loads the COMMITTED bundle (dashboard2/assets/app.js) into jsdom, stubs fetch to return
// a FIXTURE overview payload (generated from the real to_jsonable serializer — see
// scripts/gen_v2_fixture.py), mounts the app on #app, and asserts the app actually renders
// the real data: the KPI displays, exactly 31 daily bars with the selected ones marked, the
// cost-part/provider legend entries, and outlier rows whose links point at the in-app detail
// URLs. A second test proves the gate is NOT vacuous: an empty payload must NOT yield the
// chart or legends.
//
// This proves correct data renders and is wired up; it does NOT prove the layout looks good
// or that hover/sort/drill FEEL right — that needs a human with a browser.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { dirname, resolve } from "node:path";
import { JSDOM } from "jsdom";

const here = dirname(fileURLToPath(import.meta.url));
const ASSET_DIR = resolve(here, "..", "..", "src", "metsuke", "dashboard2", "assets");
const BUNDLE = readFileSync(resolve(ASSET_DIR, "app.js"), "utf8");
const STYLES = readFileSync(resolve(ASSET_DIR, "app.css"), "utf8");
const FIXTURE = JSON.parse(readFileSync(resolve(here, "fixture.json"), "utf8"));

const SHELL = '<!doctype html><html><head></head><body><div id="app"></div></body></html>';

function mount(payload, { status = 200 } = {}) {
  const url =
    "http://localhost/v2/dashboard?view=overview&from=" +
    payload.request.from +
    "&to=" +
    payload.request.to;
  const dom = new JSDOM(SHELL, { url, runScripts: "outside-only", pretendToBeVisual: true });
  const calls = [];
  dom.window.fetch = (input) => {
    calls.push(String(input));
    return Promise.resolve({
      ok: status >= 200 && status < 300,
      status,
      json: () => Promise.resolve(payload),
    });
  };
  dom.window.eval(BUNDLE);
  return { dom, app: dom.window.document.getElementById("app"), calls };
}

// A controllable fetch queue for loading-state and response-order assertions. Each request
// stays unresolved until its `respond` function is called, matching a genuinely slow API.
function mountControlled() {
  const url =
    "http://localhost/v2/dashboard?view=overview&from=" +
    FIXTURE.request.from +
    "&to=" +
    FIXTURE.request.to;
  const dom = new JSDOM(SHELL, { url, runScripts: "outside-only", pretendToBeVisual: true });
  const calls = [];
  const style = dom.window.document.createElement("style");
  style.textContent = STYLES;
  dom.window.document.head.append(style);
  dom.window.fetch = (input) =>
    new Promise((resolveFetch) => {
      calls.push({
        url: String(input),
        respond(payload) {
          resolveFetch({
            ok: true,
            status: 200,
            json: () => Promise.resolve(payload),
          });
        },
      });
    });
  dom.window.eval(BUNDLE);
  return { dom, app: dom.window.document.getElementById("app"), calls };
}

function detailPayload(kind, baseRequest) {
  const prompt = FIXTURE.model.top_prompts[0];
  const session = FIXTURE.model.top_sessions[0];
  const id = kind === "prompt" ? prompt.prompt_id : session.session_id;
  const request = {
    ...baseRequest,
    view: kind,
    id,
    canonical_query:
      `view=${kind}&id=${encodeURIComponent(id)}` +
      `&from=${baseRequest.from}&to=${baseRequest.to}` +
      (baseRequest.project ? `&project=${encodeURIComponent(baseRequest.project)}` : "") +
      (baseRequest.limit !== 40 ? `&limit=${baseRequest.limit}` : ""),
  };
  const common = {
    request,
    freshness: { stale: false, last_ingest: null, age_seconds: null },
  };
  if (kind === "prompt") {
    return {
      ...common,
      model: {
        prompt_id: prompt.prompt_id,
        session_id: prompt.session_id,
        text: prompt.text,
        timezone: FIXTURE.model.timezone,
        amount: prompt.amount,
        unknown_cost_request_count: 1,
        dominant: { term: "cache_read", share_pct: 62.4 },
        requests: [
          {
            request_id: "request-detail-main-00000000001",
            ts: prompt.ts - 2,
            model: "claude-sonnet-5",
            agent_id: null,
            input_tok: 800,
            cache_read_tok: 300,
            cache_w5m_tok: 10,
            cache_w1h_tok: 5,
            output_tok: 20,
            interrupted: false,
            tool_count: 1,
            amount: { raw: 0.1, display: "$0.10" },
          },
          {
            request_id: "request-detail-00000000000001",
            ts: prompt.ts,
            model: "claude-sonnet-5",
            agent_id: "agent-a",
            input_tok: 1200,
            cache_read_tok: 500,
            cache_w5m_tok: 20,
            cache_w1h_tok: 10,
            output_tok: 34,
            interrupted: false,
            tool_count: 2,
            amount: prompt.amount,
          },
          {
            request_id: "request-detail-agent-b-0000001",
            ts: prompt.ts + 2,
            model: "claude-haiku-5",
            agent_id: "agent-b-12345678",
            input_tok: 400,
            cache_read_tok: 100,
            cache_w5m_tok: 0,
            cache_w1h_tok: 0,
            output_tok: 12,
            interrupted: false,
            tool_count: 0,
            amount: { raw: 0.02, display: "$0.02" },
          },
        ],
      },
    };
  }
  return {
    ...common,
    model: {
      session_id: session.session_id,
      project: session.project,
      first_ts: session.first_ts,
      last_ts: session.last_ts,
      timezone: FIXTURE.model.timezone,
      request_count: session.request_count,
      amount: session.amount,
      unknown_cost_request_count: 0,
      models: [["claude-sonnet-5", session.request_count]],
      prompts: [
        {
          prompt_id: prompt.prompt_id,
          ts: prompt.ts,
          text: prompt.text,
          request_count: prompt.request_count,
          amount: prompt.amount,
          unknown_cost_request_count: 0,
        },
      ],
    },
  };
}

function mountDetailRouter() {
  const baseRequest = {
    ...FIXTURE.request,
    project: "metsuke",
    limit: 20,
    canonical_query:
      `view=overview&from=${FIXTURE.request.from}&to=${FIXTURE.request.to}` +
      "&project=metsuke&limit=20",
  };
  const overview = { ...FIXTURE, request: baseRequest };
  const dom = new JSDOM(SHELL, {
    url: `http://localhost/v2/dashboard?${baseRequest.canonical_query}`,
    runScripts: "outside-only",
    pretendToBeVisual: true,
  });
  const calls = [];
  dom.window.fetch = (input) => {
    const url = String(input);
    calls.push(url);
    const payload = url.includes("/v2/api/prompt")
      ? detailPayload("prompt", baseRequest)
      : url.includes("/v2/api/session")
        ? detailPayload("session", baseRequest)
        : overview;
    return Promise.resolve({
      ok: true,
      status: 200,
      headers: { get: (name) => (name === "X-CSRF-Token" ? "csrf-fixture" : null) },
      json: () => Promise.resolve(payload),
    });
  };
  dom.window.eval(BUNDLE);
  return { dom, app: dom.window.document.getElementById("app"), calls, baseRequest };
}

function assertCspSafe(app) {
  for (const element of app.querySelectorAll("*")) {
    assert.equal(element.getAttribute("style"), null, `<${element.tagName}> carries style=`);
    for (const name of element.getAttributeNames()) {
      assert.ok(!/^on/i.test(name), `<${element.tagName}> carries ${name}=`);
    }
  }
}

async function settle(check, tries = 120) {
  for (let i = 0; i < tries; i += 1) {
    if (check()) return true;
    await new Promise((r) => setTimeout(r, 5));
  }
  return check();
}

test("renders the overview fixture into the real DOM", async () => {
  const { app, calls } = mount(FIXTURE);
  const bars = () => app.querySelectorAll("rect.ch-bar, rect.ch-bar-sel");
  const ok = await settle(() => bars().length === 31);
  assert.ok(ok, "app never rendered 31 daily bars");

  // The app actually called the overview API (same-origin).
  assert.ok(calls.some((u) => u.includes("/v2/api/overview")), "did not fetch /v2/api/overview");

  // Exactly 31 daily bars, with the selected ones marked as a distinct class.
  assert.equal(bars().length, 31);
  const selected = FIXTURE.model.daily_costs.filter((d) => d.selected).length;
  assert.ok(selected >= 1);
  assert.equal(app.querySelectorAll("rect.ch-bar-sel").length, selected);
  assert.equal(app.querySelectorAll("rect.ch-bar").length, 31 - selected);
  // Selection is shown three ways, never colour alone: band + two dashed edges.
  assert.equal(app.querySelectorAll("rect.ch-selband").length, 1);
  assert.equal(app.querySelectorAll("line.ch-seledge").length, 2);

  // Every KPI display string reaches the DOM verbatim.
  const text = app.textContent ?? "";
  for (const kpi of FIXTURE.model.kpis) {
    assert.ok(text.includes(kpi.display), `missing KPI display ${kpi.display}`);
  }
  assert.equal(app.querySelector("svg.sparkline"), null, "removed hero sparkline rendered");
  assert.equal(app.querySelectorAll(".stat .delta").length, 0, "count KPI deltas rendered");
  assert.equal(FIXTURE.model.top_prompts.length, 5, "fixture does not exercise top-5 focus");
  assert.ok(FIXTURE.model.top_prompt_count > 5, "fixture does not truncate prompt rankings");
  assert.ok(FIXTURE.model.top_session_count > 5, "fixture does not truncate session rankings");
  const rankingSections = app.querySelectorAll(".outlier-grid > section");
  for (const [section, rows, total] of [
    [rankingSections[0], FIXTURE.model.top_prompts, FIXTURE.model.prompt_total_amount.raw],
    [rankingSections[1], FIXTURE.model.top_sessions, FIXTURE.model.session_total_amount.raw],
  ]) {
    let running = 0;
    const cumulative = section.querySelectorAll("tbody td.cumulative");
    assert.equal(cumulative.length, 5);
    rows.forEach((row, index) => {
      running += row.amount.raw ?? 0;
      assert.equal(cumulative[index].textContent, `${Math.round((running / total) * 100)}%`);
    });
    assert.notEqual(cumulative[4].textContent, "100%", "top-5 subtotal became the denominator");
  }
  assert.ok(text.includes(`全 ${FIXTURE.model.top_prompt_count} 件を期間ビューで見る`));
  assert.equal(app.querySelectorAll(".next-check-list a").length, FIXTURE.model.next_checks.length);
  assert.ok(text.includes("仮定単価（codex-auto-review）由来"));
  assert.ok(text.includes("最安の公開単価を当てた下限値"));

  // Cost-part and provider composition both reach the DOM.
  assert.equal(
    app.querySelectorAll(".legend .chip").length,
    FIXTURE.model.cost_parts.length + FIXTURE.model.provider_costs.length,
  );

  // Outlier rows carry real in-app detail URLs with the resolved window retained.
  const hrefs = new Set(
    Array.from(app.querySelectorAll("a[href]")).map((a) => a.getAttribute("href")),
  );
  for (const p of FIXTURE.model.top_prompts) {
    const expected =
      `?view=prompt&id=${encodeURIComponent(p.prompt_id)}` +
      `&from=${FIXTURE.request.from}&to=${FIXTURE.request.to}`;
    assert.ok(
      hrefs.has(expected),
      `missing prompt link for ${p.prompt_id}`,
    );
  }
  for (const s of FIXTURE.model.top_sessions) {
    const expected =
      `?view=session&id=${encodeURIComponent(s.session_id)}` +
      `&from=${FIXTURE.request.from}&to=${FIXTURE.request.to}`;
    assert.ok(
      hrefs.has(expected),
      `missing session link for ${s.session_id}`,
    );
  }
});

test("suppresses assumed-price banner when the displayed amount rounds to zero", async () => {
  for (const assumed_price_cost of [
    { raw: 0.0049, display: "$0.00" },
    { raw: null, display: "$0.00" },
  ]) {
    const fixture = structuredClone(FIXTURE);
    fixture.model.assumed_price_cost = assumed_price_cost;
    fixture.model.assumed_price_models = ["codex-auto-review"];
    const { app } = mount(fixture);
    await settle(() => (app.textContent ?? "").length > 0, 40);
    assert.ok(!(app.textContent ?? "").includes("仮定単価（codex-auto-review）由来"));
  }
});

test("shows assumed-price banner from the half-cent raw threshold", async () => {
  const fixture = structuredClone(FIXTURE);
  fixture.model.assumed_price_cost = { raw: 0.005, display: "$0.01" };
  fixture.model.assumed_price_models = ["codex-auto-review"];
  const { app } = mount(fixture);
  await settle(() => (app.textContent ?? "").includes("仮定単価（codex-auto-review）由来"));
  assert.ok((app.textContent ?? "").includes("仮定単価（codex-auto-review）由来"));
});

test("prompt/session details render from v2 APIs under strict CSP", async () => {
  const { app, calls } = mountDetailRouter();
  const loaded = await settle(() => app.querySelectorAll("rect.ch-bar, rect.ch-bar-sel").length === 31);
  assert.ok(loaded, "overview did not load before detail drills");

  const promptLink = app.querySelector('a[href^="?view=prompt&"]');
  assert.ok(promptLink, "prompt detail link is missing");
  promptLink.click();
  const promptRendered = await settle(() => app.querySelector('[data-detail="prompt"]'));
  assert.ok(promptRendered, "prompt detail did not render");
  assert.ok(calls.some((url) => url.includes("/v2/api/prompt")), "prompt API was not fetched");
  assert.ok((app.textContent ?? "").includes("prompt詳細"));
  assert.ok((app.textContent ?? "").includes(FIXTURE.model.top_prompts[0].amount.display));
  assert.equal(app.querySelectorAll(".view-tabs .viewtab").length, 5, "detail became a sixth tab");
  assert.equal(app.querySelectorAll(".viewtab-on").length, 0, "detail selected a comparison tab");
  assert.ok(app.querySelector('form[action="/trace-jobs"] input[name="csrf_token"]'));
  const groupHeads = app.querySelectorAll(".request-group-head");
  assert.equal(groupHeads.length, 3, "request rows were not grouped by lane");
  assert.ok(groupHeads[0].textContent.includes("main"), "main lane is not first");
  assert.equal(
    app.querySelectorAll(".request-group > tr:not(.request-group-head)").length,
    0,
    "multi-group request detail did not start collapsed",
  );
  groupHeads[0].querySelector("button").click();
  const expanded = await settle(
    () => app.querySelectorAll(".request-group > tr:not(.request-group-head)").length === 1,
  );
  assert.ok(expanded, "main request group did not expand");
  assertCspSafe(app);

  const sessionLink = app.querySelector('a[href^="?view=session&"]');
  assert.ok(sessionLink, "prompt detail has no session drill");
  sessionLink.click();
  const sessionRendered = await settle(() => app.querySelector('[data-detail="session"]'));
  assert.ok(sessionRendered, "session detail did not render");
  assert.ok(calls.some((url) => url.includes("/v2/api/session")), "session API was not fetched");
  assert.ok((app.textContent ?? "").includes("session詳細"));
  assert.ok(app.querySelector('a[href^="?view=prompt&"]'), "session prompt link is missing");
  assertCspSafe(app);
});

test("detail drill retains filters and browser back restores the original view/window", async () => {
  const { dom, app, baseRequest } = mountDetailRouter();
  const loaded = await settle(() => app.querySelectorAll("rect.ch-bar, rect.ch-bar-sel").length === 31);
  assert.ok(loaded, "overview did not load");

  app.querySelector('a[href^="?view=prompt&"]').click();
  const detailRendered = await settle(() => app.querySelector('[data-detail="prompt"]'));
  assert.ok(detailRendered, "prompt detail did not render");
  const detailSearch = dom.window.location.search;
  assert.ok(detailSearch.includes("view=prompt"));
  assert.ok(detailSearch.includes(`from=${baseRequest.from}`));
  assert.ok(detailSearch.includes(`to=${baseRequest.to}`));
  assert.ok(detailSearch.includes("project=metsuke"));
  assert.ok(detailSearch.includes("limit=20"));

  dom.window.history.back();
  const restored = await settle(
    () =>
      dom.window.location.search === `?${baseRequest.canonical_query}` &&
      app.querySelectorAll("rect.ch-bar, rect.ch-bar-sel").length === 31 &&
      !app.querySelector("[data-detail]"),
  );
  assert.ok(restored, "back did not restore the original overview and filters");
});

test("gate is not vacuous: an empty payload does not render charts or legends", async () => {
  const empty = {
    request: FIXTURE.request,
    freshness: { stale: false, last_ingest: null, age_seconds: null },
    model: {
      window: FIXTURE.model.window,
      previous_window: FIXTURE.model.previous_window,
      timezone: FIXTURE.model.timezone,
      kpis: [],
      daily_costs: [],
      cost_parts: [],
      provider_costs: [],
      top_prompts: [],
      top_prompt_count: 0,
      prompt_total_amount: { raw: 0, display: "$0.00" },
      top_sessions: [],
      top_session_count: 0,
      session_total_amount: { raw: 0, display: "$0.00" },
      cache_rebuilds: [],
      next_checks: [],
      unknown_cost_request_count: 0,
      assumed_price_cost: { raw: 0, display: "$0.00" },
      assumed_price_models: [],
    },
  };
  const { app } = mount(empty);
  // Give the app the same opportunity to render something before asserting absence.
  await settle(() => (app.textContent ?? "").length > 0, 40);
  assert.notEqual(app.querySelectorAll("rect.ch-bar, rect.ch-bar-sel").length, 31);
  assert.equal(app.querySelectorAll(".legend .chip").length, 0);
});

test("initial load uses geometry skeletons; same-view refresh retains last-good content", async () => {
  const { app, calls } = mountControlled();
  const started = await settle(() => calls.length === 1);
  assert.ok(started, "initial fetch never started");
  assert.equal(app.querySelector("main.cockpit").getAttribute("aria-busy"), "true");
  assert.ok(app.querySelector('[data-skeleton="overview"]'), "overview skeleton hero is missing");
  assert.equal(app.querySelector(".loading-note"), null, "legacy loading note still rendered");

  calls[0].respond(FIXTURE);
  const loaded = await settle(() => app.querySelectorAll("rect.ch-bar, rect.ch-bar-sel").length === 31);
  assert.ok(loaded, "initial overview never settled");

  const hero = app.querySelector("section.hero");
  const bars = Array.from(app.querySelectorAll("rect.ch-bar, rect.ch-bar-sel"));
  const selectedClasses = bars.map((bar) => bar.getAttribute("class"));
  const yesterday = Array.from(app.querySelectorAll("button.preset")).find(
    (button) => button.textContent === "昨日",
  );
  assert.ok(yesterday, "yesterday preset is missing");
  yesterday.click();

  const refreshing = await settle(
    () => calls.length === 2 && app.querySelector("main.cockpit").classList.contains("is-pending"),
  );
  assert.ok(refreshing, "same-view refresh never entered pending state");
  assert.equal(app.querySelector("main.cockpit").getAttribute("aria-busy"), "true");
  assert.equal(app.querySelector("section.hero"), hero, "hero was remounted during refresh");
  assert.equal(
    app.querySelector('[data-skeleton="overview"]'),
    null,
    "real overview was replaced by a skeleton",
  );
  const dailyPanel = app.querySelector(".panel-daily");
  assert.ok(dailyPanel, "daily-cost panel has no stable identifier");
  assert.equal(
    app.ownerDocument.defaultView.getComputedStyle(hero).opacity,
    "0.75",
    "changing overview content is not dimmed while pending",
  );
  assert.notEqual(
    app.ownerDocument.defaultView.getComputedStyle(dailyPanel).opacity,
    "0.75",
    "daily-cost panel was dimmed while pending",
  );
  assert.notEqual(
    app.ownerDocument.defaultView.getComputedStyle(app.querySelector(".view-tabs")).opacity,
    "0.75",
    "view tabs were dimmed with data content",
  );
  assert.deepEqual(
    Array.from(app.querySelectorAll("rect.ch-bar, rect.ch-bar-sel")).map((bar) =>
      bar.getAttribute("class"),
    ),
    selectedClasses,
    "daily selection was changed before the server response",
  );

  calls[1].respond(FIXTURE);
  const settled = await settle(
    () => app.querySelector("main.cockpit").getAttribute("aria-busy") === "false",
  );
  assert.ok(settled, "same-view refresh never settled");
});

test("view switches use a node skeleton and stale responses cannot overwrite the latest request", async () => {
  const { app, calls } = mountControlled();
  await settle(() => calls.length === 1);
  calls[0].respond(FIXTURE);
  await settle(() => app.querySelectorAll("rect.ch-bar, rect.ch-bar-sel").length === 31);

  const yesterday = Array.from(app.querySelectorAll("button.preset")).find(
    (button) => button.textContent === "昨日",
  );
  const today = Array.from(app.querySelectorAll("button.preset")).find(
    (button) => button.textContent === "今日",
  );
  assert.ok(yesterday && today, "race-test presets are missing");
  yesterday.click();
  await settle(() => calls.length === 2);
  today.click();
  await settle(() => calls.length === 3);

  const stale = structuredClone(FIXTURE);
  stale.model.kpis[0].display = "STALE";
  const latest = structuredClone(FIXTURE);
  latest.model.kpis[0].display = "LATEST";
  calls[2].respond(latest);
  const latestRendered = await settle(() => (app.textContent ?? "").includes("LATEST"));
  assert.ok(latestRendered, "latest response was not rendered");
  calls[1].respond(stale);
  await new Promise((resolve) => setTimeout(resolve, 20));
  assert.ok((app.textContent ?? "").includes("LATEST"), "stale response replaced latest content");
  assert.ok(!(app.textContent ?? "").includes("STALE"), "stale response reached the DOM");

  const period = Array.from(app.querySelectorAll("button.viewtab")).find(
    (button) => button.textContent === "期間",
  );
  assert.ok(period, "period view tab is missing");
  period.click();
  const switched = await settle(() => calls.length === 4 && app.querySelector(".skel-node-card"));
  assert.ok(switched, "cross-view load did not render the node-view skeleton");
  assert.equal(app.querySelector("section.hero"), null, "overview content survived a view switch");
  assert.equal(
    app.querySelector('[data-skeleton="overview"]'),
    null,
    "overview skeleton used for a node view",
  );
});
