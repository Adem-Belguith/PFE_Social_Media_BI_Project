"use client";
import type { ChartSpec } from "@/lib/api";

// Dependency-free SVG charts in the brand palette. Bar / line / pie cover the
// shapes the assistant draws (rankings, trends, distributions). Kept inline
// (no recharts) so the web image needs no extra dependency / heavier build.

const BRAND_YELLOW = "#FFE600";
const BRAND_BLACK = "#2E2E38";
const BRAND_GREY = "#747480";
const BRAND_GREY_LIGHT = "#C4C4CD";
const PALETTE = [
  "#FFE600", "#2E2E38", "#747480", "#FF9831",
  "#35A4E8", "#A0A0AB", "#188CE5", "#C4C4CD",
];

function fmt(v: number): string {
  if (!isFinite(v)) return "";
  const a = Math.abs(v);
  if (a !== 0 && (a < 0.01 || a >= 1000)) return v.toPrecision(3);
  return Number.isInteger(v) ? String(v) : v.toFixed(2);
}

function trunc(s: string, n = 10): string {
  return s.length > n ? s.slice(0, n - 1) + "…" : s;
}

export function ChartView({ chart }: { chart: ChartSpec }) {
  const { title, type, labels, values } = chart;
  if (!labels?.length || !values?.length) return null;
  return (
    <figure className="my-3 rounded-lg border border-ey-grey-100 bg-white p-3">
      <figcaption className="mb-2 text-xs font-semibold text-ey-black">{title}</figcaption>
      {type === "pie" ? (
        <Pie labels={labels} values={values} />
      ) : type === "line" ? (
        <Line labels={labels} values={values} />
      ) : (
        <Bar labels={labels} values={values} />
      )}
    </figure>
  );
}

function Bar({ labels, values }: { labels: string[]; values: number[] }) {
  const max = Math.max(...values, 0) || 1;
  const W = 480, H = 210, padB = 42, padT = 18, padL = 8, padR = 8;
  const n = values.length;
  const bw = (W - padL - padR) / n;
  return (
    <svg viewBox={`0 0 ${W} ${H}`} className="w-full h-auto" role="img" aria-label="bar chart">
      {values.map((v, i) => {
        const h = (H - padB - padT) * (Math.max(0, v) / max);
        const x = padL + i * bw;
        const y = H - padB - h;
        return (
          <g key={i}>
            <rect x={x + bw * 0.15} y={y} width={bw * 0.7} height={h} fill={BRAND_YELLOW} stroke={BRAND_BLACK} strokeWidth="0.5" rx="2" />
            <text x={x + bw / 2} y={y - 4} textAnchor="middle" fontSize="9" fill={BRAND_BLACK}>{fmt(v)}</text>
            <text x={x + bw / 2} y={H - padB + 13} textAnchor="middle" fontSize="8" fill={BRAND_GREY}>{trunc(labels[i])}</text>
          </g>
        );
      })}
      <line x1={padL} y1={H - padB} x2={W - padR} y2={H - padB} stroke={BRAND_GREY_LIGHT} strokeWidth="1" />
    </svg>
  );
}

function Line({ labels, values }: { labels: string[]; values: number[] }) {
  const max = Math.max(...values);
  const min = Math.min(...values, 0);
  const range = max - min || 1;
  const W = 480, H = 210, padB = 42, padT = 18, padL = 26, padR = 10;
  const n = values.length;
  const xstep = n > 1 ? (W - padL - padR) / (n - 1) : 0;
  const pts = values.map((v, i) => {
    const x = padL + i * xstep;
    const y = H - padB - (H - padB - padT) * ((v - min) / range);
    return [x, y] as const;
  });
  const d = pts.map((p, i) => `${i ? "L" : "M"} ${p[0].toFixed(1)} ${p[1].toFixed(1)}`).join(" ");
  const labelEvery = Math.max(1, Math.ceil(n / 8));
  return (
    <svg viewBox={`0 0 ${W} ${H}`} className="w-full h-auto" role="img" aria-label="line chart">
      <line x1={padL} y1={H - padB} x2={W - padR} y2={H - padB} stroke={BRAND_GREY_LIGHT} strokeWidth="1" />
      <path d={d} fill="none" stroke={BRAND_BLACK} strokeWidth="1.5" />
      {pts.map((p, i) => (
        <circle key={i} cx={p[0]} cy={p[1]} r="2.5" fill={BRAND_YELLOW} stroke={BRAND_BLACK} strokeWidth="0.75" />
      ))}
      {labels.map((l, i) =>
        i % labelEvery === 0 ? (
          <text key={i} x={pts[i][0]} y={H - padB + 13} textAnchor="middle" fontSize="8" fill={BRAND_GREY}>
            {trunc(l, 8)}
          </text>
        ) : null,
      )}
    </svg>
  );
}

function Pie({ labels, values }: { labels: string[]; values: number[] }) {
  const total = values.reduce((a, b) => a + Math.max(0, b), 0) || 1;
  let acc = 0;
  const cx = 90, cy = 90, r = 80;
  const slices = values.map((v, i) => {
    const frac = Math.max(0, v) / total;
    const a0 = acc * 2 * Math.PI;
    acc += frac;
    const a1 = acc * 2 * Math.PI;
    const large = a1 - a0 > Math.PI ? 1 : 0;
    const x0 = cx + r * Math.sin(a0), y0 = cy - r * Math.cos(a0);
    const x1 = cx + r * Math.sin(a1), y1 = cy - r * Math.cos(a1);
    // Full-circle guard (single non-zero slice) — draw a plain circle.
    const d = frac >= 0.999
      ? `M ${cx} ${cy - r} A ${r} ${r} 0 1 1 ${cx - 0.01} ${cy - r} Z`
      : `M ${cx} ${cy} L ${x0.toFixed(1)} ${y0.toFixed(1)} A ${r} ${r} 0 ${large} 1 ${x1.toFixed(1)} ${y1.toFixed(1)} Z`;
    return { d, color: PALETTE[i % PALETTE.length], label: labels[i], frac };
  });
  return (
    <div className="flex items-center gap-4 flex-wrap">
      <svg viewBox="0 0 180 180" className="w-40 h-40 flex-shrink-0" role="img" aria-label="pie chart">
        {slices.map((s, i) => (
          <path key={i} d={s.d} fill={s.color} stroke="#fff" strokeWidth="1" />
        ))}
      </svg>
      <ul className="text-xs space-y-1">
        {slices.map((s, i) => (
          <li key={i} className="flex items-center gap-2">
            <span className="inline-block w-3 h-3 rounded-sm flex-shrink-0" style={{ background: s.color }} />
            <span className="text-ey-black">{trunc(s.label, 20)}</span>
            <span className="text-muted-foreground">{(s.frac * 100).toFixed(0)}%</span>
          </li>
        ))}
      </ul>
    </div>
  );
}
