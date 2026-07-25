// Initial-load and cross-view placeholders. They reuse the real hero/panel/view-screen
// containers and their column geometry so loading does not introduce a second layout. All
// shimmer styling is class-based in app.css (including the reduced-motion fallback), keeping
// the strict CSP intact; same-view refreshes never render this component and retain real data.

function Line({ wide = false }: { wide?: boolean }) {
  return <span class={wide ? "skel skel-line skel-line-wide" : "skel skel-line"} />;
}

function TableSkeleton() {
  return (
    <div class="skel-table" aria-hidden="true">
      {Array.from({ length: 7 }, (_, index) => (
        <span class="skel skel-row" key={index} />
      ))}
    </div>
  );
}

function PanelSkeleton({ chart = false }: { chart?: boolean }) {
  return (
    <section class={chart ? "panel panel-wide" : "panel"}>
      <div class="panel-head">
        <Line />
      </div>
      {chart ? (
        <div class="chart-frame">
          <div class="skel skel-chart" />
        </div>
      ) : (
        <TableSkeleton />
      )}
    </section>
  );
}

function OverviewSkeleton() {
  return (
    <>
      <section class="hero" data-skeleton="overview" aria-hidden="true">
        <div class="hero-main">
          <div class="hero-metric">
            <Line />
            <span class="skel skel-value" />
            <Line />
          </div>
          <div class="hero-spark skel skel-spark" />
        </div>
        <ul class="stat-strip">
          {Array.from({ length: 4 }, (_, index) => (
            <li class="stat" key={index}>
              <Line />
              <span class="skel skel-stat-value" />
              <Line />
            </li>
          ))}
        </ul>
      </section>

      <PanelSkeleton chart />

      <section class="panel panel-wide">
        <div class="panel-head">
          <Line />
        </div>
        <div class="composition" aria-hidden="true">
          <span class="skel skel-composition" />
          <div class="skel-legend">
            {Array.from({ length: 6 }, (_, index) => (
              <Line key={index} />
            ))}
          </div>
        </div>
      </section>

      <div class="outlier-grid">
        <PanelSkeleton />
        <PanelSkeleton />
      </div>
    </>
  );
}

function NodeViewSkeleton() {
  return (
    <section class="view-screen" aria-hidden="true">
      <header class="view-header skel-view-header">
        <Line wide />
        <Line />
        <Line />
      </header>
      <div class="skel skel-insight" />
      <section class="node-card skel-node-card">
        <div class="skel-tab-strip">
          <Line />
          <Line />
          <Line />
        </div>
        <div class="skel skel-node-chart" />
        <TableSkeleton />
      </section>
      <section class="node-card skel-node-card">
        <Line wide />
        <TableSkeleton />
      </section>
    </section>
  );
}

export function DashboardSkeleton({ view }: { view: string }) {
  return view === "overview" ? <OverviewSkeleton /> : <NodeViewSkeleton />;
}
