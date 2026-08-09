// The hero: one dominant cost number and a compact strip of secondary count KPIs.
import type { Kpi } from "../types";
import { deltaGlyph } from "../format";

function Delta({ kpi }: { kpi: Kpi }) {
  const glyph = deltaGlyph(kpi.comparison);
  return (
    <p class={`delta ${glyph.cls}`}>
      <span class="delta-mark" aria-hidden="true">
        {glyph.symbol}
      </span>
      <span class="delta-text">{glyph.text}</span>
    </p>
  );
}

export function Hero({ kpis }: { kpis: Kpi[] }) {
  const primary = kpis[0];
  const rest = kpis.slice(1);
  return (
    <section class="hero" aria-label="概要サマリ">
      <div class="hero-main">
        {primary ? (
          <div class="hero-metric">
            <p class="hero-name">{primary.name}</p>
            <p class="hero-value">{primary.display}</p>
            {primary.subdisplay ? <p class="hero-subdisplay">{primary.subdisplay}</p> : null}
            <Delta kpi={primary} />
          </div>
        ) : null}
      </div>
      <ul class="stat-strip">
        {rest.map((kpi) => (
          <li class="stat" key={kpi.name}>
            <p class="stat-name">{kpi.name}</p>
            <p class="stat-value">{kpi.display}</p>
          </li>
        ))}
      </ul>
    </section>
  );
}
