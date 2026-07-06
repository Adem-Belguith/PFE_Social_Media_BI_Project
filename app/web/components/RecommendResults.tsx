"use client";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import type { RecommendResponse, RecommendedSlot, SlotScore } from "@/lib/api";
import { cn, pct, pp } from "@/lib/utils";

type Props = { result: RecommendResponse };

// Calendar-order so the heatmap reads left-to-right as a normal week.
const DAYS = [
  "Monday", "Tuesday", "Wednesday", "Thursday",
  "Friday", "Saturday", "Sunday",
] as const;

export function RecommendResults({ result }: Props) {
  return (
    <div className="grid gap-4">
      <Heatmap result={result} />
      <WhyThisTime result={result} />
      <TopSlots result={result} />
    </div>
  );
}

// ── "Why this time" — day-effect + hour-effect decomposition ──────────────
// The page is about TIMING, so the explanation must be about timing. Content
// features (text, platform, program) are identical across all 168 slots, so
// they can't explain why one slot beats another — only the day and the hour
// vary. We decompose the #1 slot's lift over a "typical" slot into:
//   • Day effect  = avg ER of that weekday (over its 24 hours) − week average
//   • Hour effect = avg ER of that hour   (over the 7 days)   − week average
// Both are computed straight from `all_slots` (no extra model call), and each
// measures slot-vs-slot — exactly the question the recommender answers.
function WhyThisTime({ result }: Props) {
  const best = result.top_slots[0];
  if (!best) return null;

  const ers = result.all_slots.map((s) => s.predicted_engagement_rate);
  const weekAvg = ers.reduce((a, b) => a + b, 0) / (ers.length || 1);

  const dayMean = mean(
    result.all_slots
      .filter((s) => s.day_of_week === best.day_of_week)
      .map((s) => s.predicted_engagement_rate),
  );
  const hourMean = mean(
    result.all_slots
      .filter((s) => s.published_hour === best.published_hour)
      .map((s) => s.predicted_engagement_rate),
  );

  const dayEffect = (dayMean - weekAvg) * 100; // pp
  const hourEffect = (hourMean - weekAvg) * 100; // pp
  const scale = Math.max(Math.abs(dayEffect), Math.abs(hourEffect), 0.01);

  const rows = [
    {
      key: "day",
      label: best.day_of_week,
      caption: "vs a typical day",
      effect: dayEffect,
    },
    {
      key: "hour",
      label: `${String(best.published_hour).padStart(2, "0")}:00`,
      caption: "vs a typical hour",
      effect: hourEffect,
    },
  ];

  return (
    <Card>
      <CardHeader>
        <CardTitle className="text-base font-normal text-muted-foreground">
          Why this time
        </CardTitle>
      </CardHeader>
      <CardContent>
        <div className="mb-4 text-sm text-muted-foreground border-l-2 border-ey-yellow pl-3">
          Your best slot is{" "}
          <strong className="text-ey-black">
            {best.day_of_week}, {String(best.published_hour).padStart(2, "0")}:00
          </strong>
          . Here&apos;s how much its <strong>day</strong> and its{" "}
          <strong>hour</strong> each add over an average slot for this draft —
          the two things the recommender actually varied.
        </div>

        <div className="space-y-3">
          {rows.map((r) => {
            const width = (Math.abs(r.effect) / scale) * 50;
            const positive = r.effect >= 0;
            return (
              <div
                key={r.key}
                className="grid grid-cols-[9rem_1fr_5rem] gap-3 items-center"
              >
                <div>
                  <div className="text-sm font-medium text-ey-black">{r.label}</div>
                  <div className="text-xs text-muted-foreground">{r.caption}</div>
                </div>
                <div className="relative h-6 bg-ey-grey-100 rounded overflow-hidden">
                  <div className="absolute inset-y-0 left-1/2 w-px bg-ey-grey-300" />
                  <div
                    className={cn(
                      "absolute inset-y-0 transition-all",
                      positive
                        ? "left-1/2 rounded-r bg-ey-yellow"
                        : "right-1/2 rounded-l bg-ey-grey-700",
                    )}
                    style={{ width: `${width}%` }}
                  />
                </div>
                <div
                  className={cn(
                    "text-sm font-mono text-right tabular-nums",
                    positive ? "text-ey-black font-semibold" : "text-ey-grey-700",
                  )}
                >
                  {pp(r.effect)}
                </div>
              </div>
            );
          })}
        </div>

        <p className="mt-4 text-xs text-muted-foreground leading-relaxed">
          Measured against this draft&apos;s average across all 168 weekly
          slots. The post&apos;s content (text, platform, program) shapes the
          overall level equally at every slot — see the Score page for that
          breakdown — so only the day and hour explain why this window wins.
        </p>
      </CardContent>
    </Card>
  );
}

function mean(xs: number[]): number {
  return xs.length ? xs.reduce((a, b) => a + b, 0) / xs.length : 0;
}

// ── 7×24 heatmap ─────────────────────────────────────────────────────────
function Heatmap({ result }: Props) {
  // Build a quick (day, hour) → SlotScore lookup so the rendering loop is O(1).
  const lookup = new Map<string, SlotScore>();
  result.all_slots.forEach((s) =>
    lookup.set(`${s.day_of_week}-${s.published_hour}`, s),
  );

  // Colour normalisation: map the full ER range across all 168 slots to a
  // 0-100% intensity scale. We use the brand yellow at full intensity for the
  // global max; near-white for the min.
  const ers = result.all_slots.map((s) => s.predicted_engagement_rate);
  const min = Math.min(...ers);
  const max = Math.max(...ers);
  const span = max - min || 1;

  const intensity = (er: number) => (er - min) / span; // 0..1

  return (
    <Card>
      <CardHeader>
        <CardTitle className="text-base font-normal text-muted-foreground">
          Predicted engagement rate across all 168 weekly slots
        </CardTitle>
      </CardHeader>
      <CardContent>
        <div className="overflow-x-auto">
          <div className="inline-block min-w-full">
            {/* Hour column headers */}
            <div className="flex">
              <div className="w-24 shrink-0" />
              {Array.from({ length: 24 }, (_, h) => (
                <div
                  key={h}
                  className="flex-1 text-center text-[10px] text-muted-foreground py-1 min-w-[24px]"
                >
                  {h}
                </div>
              ))}
            </div>

            {/* Day rows */}
            {DAYS.map((day) => (
              <div key={day} className="flex items-center">
                <div className="w-24 shrink-0 text-xs font-medium text-ey-black pr-3 py-1 text-right">
                  {day.slice(0, 3)}
                </div>
                {Array.from({ length: 24 }, (_, h) => {
                  const slot = lookup.get(`${day}-${h}`);
                  if (!slot) return <div key={h} className="flex-1 min-w-[24px]" />;
                  const intens = intensity(slot.predicted_engagement_rate);
                  const isCurrent =
                    day === result.current_slot.day_of_week &&
                    h === result.current_slot.published_hour;
                  const isTop = result.top_slots.some(
                    (t) => t.day_of_week === day && t.published_hour === h,
                  );
                  return (
                    <div
                      key={h}
                      className={cn(
                        "flex-1 min-w-[24px] h-7 m-[1px] rounded-sm relative group transition-transform hover:scale-110 hover:z-10 cursor-help",
                        isCurrent && "ring-2 ring-ey-grey-700 ring-offset-1",
                        isTop && "ring-2 ring-ey-black ring-offset-1",
                      )}
                      style={{
                        backgroundColor: `rgba(255, 230, 0, ${0.10 + intens * 0.90})`,
                      }}
                      title={`${day} ${h}:00  →  ${pct(slot.predicted_engagement_rate, 2)}`}
                    >
                      {/* Hover tooltip */}
                      <div
                        className="invisible group-hover:visible absolute z-20 -top-12 left-1/2 -translate-x-1/2 bg-ey-black text-white text-xs px-2 py-1 rounded whitespace-nowrap pointer-events-none shadow-lg"
                      >
                        {day.slice(0, 3)} {h}:00 → {pct(slot.predicted_engagement_rate, 2)}
                      </div>
                    </div>
                  );
                })}
              </div>
            ))}

            {/* Legend */}
            <div className="flex items-center gap-4 mt-4 text-xs text-muted-foreground">
              <div className="flex items-center gap-1">
                <div className="w-4 h-4 rounded-sm bg-ey-grey-100" />
                <span>{pct(min, 2)} (min)</span>
              </div>
              <div className="flex items-center gap-1">
                <div
                  className="w-4 h-4 rounded-sm"
                  style={{ backgroundColor: "rgba(255, 230, 0, 1)" }}
                />
                <span>{pct(max, 2)} (max)</span>
              </div>
              <div className="flex items-center gap-1 ml-4">
                <div className="w-4 h-4 rounded-sm ring-2 ring-ey-grey-700 ring-offset-1 bg-ey-grey-100" />
                <span>your slot</span>
              </div>
              <div className="flex items-center gap-1">
                <div className="w-4 h-4 rounded-sm ring-2 ring-ey-black ring-offset-1 bg-ey-yellow" />
                <span>top-{result.top_slots.length}</span>
              </div>
            </div>
          </div>
        </div>
      </CardContent>
    </Card>
  );
}

// ── Top-K list with cohort enrichment + delta vs current ─────────────────
function TopSlots({ result }: Props) {
  const current = result.current_slot;

  return (
    <Card>
      <CardHeader>
        <CardTitle className="text-base font-normal text-muted-foreground">
          Top {result.top_slots.length} recommended slots
        </CardTitle>
      </CardHeader>
      <CardContent>
        <div className="mb-4 text-sm text-muted-foreground border-l-2 border-ey-grey-300 pl-3">
          Your current slot ({current.day_of_week} {current.published_hour}:00){" "}
          predicts <strong className="text-ey-black">{pct(current.predicted_engagement_rate, 2)}</strong>{" "}
          ER. Slots below are ranked by predicted ER; <strong>delta</strong>{" "}
          shows the percentage-point lift each gives vs your current choice.
        </div>

        <div className="space-y-2">
          {result.top_slots.map((slot, i) => (
            <TopSlotRow key={`${slot.day_of_week}-${slot.published_hour}`} rank={i + 1} slot={slot} />
          ))}
        </div>

        <p className="mt-4 text-xs text-muted-foreground">
          Cohort = historical posts on the same platform · same program ·
          same weekday · same hour ± 2. Larger cohort = more confident reference.
        </p>
      </CardContent>
    </Card>
  );
}

function TopSlotRow({ rank, slot }: { rank: number; slot: RecommendedSlot }) {
  const positive = slot.delta_vs_current_pp > 0;
  return (
    <div className="grid grid-cols-[3rem_1fr_8rem_8rem_8rem] gap-3 items-center py-2 border-b last:border-b-0">
      <div className={cn(
        "w-9 h-9 rounded-md flex items-center justify-center font-semibold text-sm",
        rank === 1 ? "bg-ey-yellow text-ey-black" : "bg-ey-grey-100 text-ey-grey-700",
      )}>
        #{rank}
      </div>
      <div>
        <div className="font-medium text-ey-black">
          {slot.day_of_week}, {String(slot.published_hour).padStart(2, "0")}:00
        </div>
        <div className="text-xs text-muted-foreground">
          80% interval: {pct(slot.predicted_lower, 2)} – {pct(slot.predicted_upper, 2)}
        </div>
      </div>
      <div className="text-right">
        <div className="text-xl font-semibold text-ey-black">
          {pct(slot.predicted_engagement_rate, 2)}
        </div>
        <div className="text-xs text-muted-foreground">predicted ER</div>
      </div>
      <div className="text-right">
        <div className={cn(
          "text-base font-semibold font-mono",
          positive ? "text-ey-black" : "text-ey-grey-500",
        )}>
          {pp(slot.delta_vs_current_pp)}
        </div>
        <div className="text-xs text-muted-foreground">vs current</div>
      </div>
      <div className="text-right">
        <div className="text-base text-ey-black">
          {slot.cohort.n_matched > 0
            ? pct(slot.cohort.avg_engagement_rate ?? 0, 2)
            : "—"}
        </div>
        <div className="text-xs text-muted-foreground">
          cohort avg (n={slot.cohort.n_matched})
        </div>
      </div>
    </div>
  );
}
