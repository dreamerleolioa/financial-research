import type { DailyRadarCandidate } from "../../lib/dailyRadarTypes";
import { formatMetric, formatSignedPct, getPriceMapPoints } from "../../features/daily-radar/presentation";

export function PriceMapBar({ candidate }: { candidate: DailyRadarCandidate }) {
  const points = getPriceMapPoints(candidate);
  const ordered = [...points].sort((left, right) => left.price - right.price);
  const min = ordered[0]?.price;
  const max = ordered.at(-1)?.price;
  const lanes: number[] = [];
  // Stagger nearby labels while keeping each tick at its exact price, including ties.
  const ticks = min !== undefined && max !== undefined && max > min ? ordered.map(point => {
    const position = (point.price - min) / (max - min) * 100;
    const freeLane = lanes.findIndex(end => position - end >= 22);
    const lane = freeLane < 0 ? lanes.length : freeLane;
    lanes[lane] = position;
    return { ...point, position, lane };
  }) : [];
  return (
    <section aria-label="關鍵價位座標條" className="rounded-xl border border-border bg-card p-4">
      <div className="flex flex-wrap items-baseline justify-between gap-1">
        <h3 className="text-sm font-semibold text-text-primary">關鍵價位座標條</h3>
        {points.length > 0 && <span className="text-xs text-text-muted">距現價 %</span>}
      </div>
      {ticks.length > 0 && (
        <div aria-hidden="true" className="relative mx-5 mt-2 border-b-2 border-border" style={{ height: 8 + 18 * lanes.length }}>
          {ticks.map(({ label, position, lane }) => (
            <div key={label} className="absolute bottom-0 w-px bg-border" style={{ left: `${position}%`, height: 5 + 18 * lane }}>
              <span className="absolute bottom-full left-1/2 -translate-x-1/2 whitespace-nowrap rounded bg-card px-0.5 text-[10px] text-text-secondary">
                {label}
              </span>
              <span className={`absolute -bottom-1 -left-1 size-2 rounded-full ${label === "現價" ? "bg-accent" : "bg-text-muted"}`} />
            </div>
          ))}
        </div>
      )}
      {points.length ? (
        <dl className="mt-3 flex flex-wrap gap-x-5 gap-y-2 text-xs">
          {points.map(({ label, price, distance }) => (
            <div key={label}>
              <dt className={label === "現價" ? "font-semibold text-accent" : "text-text-muted"}>{label}</dt>
              <dd className="mt-1 font-medium tabular-nums text-text-primary">{formatMetric(price)}
                <span className="ml-1 text-text-muted" title="相對現價">{formatSignedPct(distance, 1)}</span>
              </dd>
            </div>
          ))}
        </dl>
      ) : <p className="mt-2 text-sm text-text-muted">尚無可用價位</p>}
    </section>
  );
}
