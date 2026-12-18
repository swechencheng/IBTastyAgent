"use client";

import { useMemo, useRef, useState } from "react";
import type { PointerEvent as ReactPointerEvent } from "react";

import type { Benchmark, BenchmarkPoint } from "@/lib/api";
import { fmtMoney0 } from "@/lib/api";
import { cn, formatLocalDateParts } from "@/lib/utils";

const W = 760;
const H = 240;
const PAD = { t: 12, r: 16, b: 28, l: 52 };
const EMPTY_POINTS: BenchmarkPoint[] = [];

function fmtMoneyExact(n: number): string {
  const sign = n < 0 ? "−" : "";
  return `${sign}$${Math.abs(n).toLocaleString("en-US", {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  })}`;
}

function formatPointTime(point: BenchmarkPoint, compact = false): string {
  if (point.ts) {
    const { date, time } = formatLocalDateParts(point.ts);
    if (!time) return date;
    return compact ? `${date} ${time.slice(0, 5)}` : `${date} ${time}`;
  }
  return point.date;
}

/** Compute X coordinate proportionally based on array length so both curves span full width. */
function xFor(len: number, i: number): number {
  return len > 1 ? PAD.l + (i / (len - 1)) * (W - PAD.l - PAD.r) : (PAD.l + W - PAD.r) / 2;
}

/** Clean SVG equity curve — brand-red strategy vs. optional S&P 500 benchmark when custom capital is active. */
export default function EquityChart({
  data,
  useCustomCapital = true,
}: {
  data: Benchmark;
  useCustomCapital?: boolean;
}) {
  const svgRef = useRef<SVGSVGElement | null>(null);
  const [hoverIdx, setHoverIdx] = useState<number | null>(null);

  const isBenchmarkEnabled = useCustomCapital && data.use_custom_working_capital !== false;
  const rawStrategy = data.strategy_curve || EMPTY_POINTS;
  const rawSp500 = isBenchmarkEnabled ? (data.sp500_curve || EMPTY_POINTS) : EMPTY_POINTS;

  const { strategy, sp500, min, max, strategyPath, sp500Path, areaPath } = useMemo(() => {
    if (rawStrategy.length === 0) {
      return {
        strategy: [] as BenchmarkPoint[],
        sp500: [] as BenchmarkPoint[],
        min: 0,
        max: 1,
        strategyPath: "",
        sp500Path: "",
        areaPath: "",
      };
    }

    // If there is only 1 point (e.g. right after reset), synthesize a flat baseline so the starting point can render
    const strat: BenchmarkPoint[] =
      rawStrategy.length === 1
        ? [rawStrategy[0], { date: "Today", value: rawStrategy[0].value, ts: null }]
        : rawStrategy;
    const sp: BenchmarkPoint[] =
      isBenchmarkEnabled && rawSp500.length === 1
        ? [rawSp500[0], { date: "Today", value: rawSp500[0].value, ts: null }]
        : isBenchmarkEnabled
        ? rawSp500
        : [];

    const all = [...strat, ...sp];
    const minVal = Math.min(...all.map((d) => d.value));
    const maxVal = Math.max(...all.map((d) => d.value));
    const diff = maxVal - minVal;
    // If baseline is completely flat, give it a tiny 2% margin so line is centered
    const lo = diff === 0 ? minVal * 0.98 : minVal;
    const hi = diff === 0 ? maxVal * 1.02 : maxVal;
    const range = hi - lo || 1;
    const yAt = (v: number) => PAD.t + (1 - (v - lo) / range) * (H - PAD.t - PAD.b);

    const makeLine = (arr: { value: number }[]) =>
      arr.map((d, i) => `${i ? "L" : "M"}${xFor(arr.length, i).toFixed(1)},${yAt(d.value).toFixed(1)}`).join(" ");

    const sPath = makeLine(strat);
    const len = strat.length;
    return {
      strategy: strat,
      sp500: sp,
      min: lo,
      max: hi,
      strategyPath: sPath,
      sp500Path: sp.length > 1 ? makeLine(sp) : "",
      areaPath: `${sPath} L${xFor(len, len - 1)},${H - PAD.b} L${xFor(len, 0)},${H - PAD.b} Z`,
    };
  }, [rawStrategy, rawSp500, isBenchmarkEnabled]);

  if (strategy.length === 0) {
    return <div className="py-8 text-center text-[13px] text-text-faint">Equity curve builds as the agent trades.</div>;
  }

  const n = strategy.length;
  const y = (v: number) => PAD.t + (1 - (v - min) / (max - min || 1)) * (H - PAD.t - PAD.b);
  const ticks = [min, (min + max) / 2, max];
  const labelStep = Math.max(1, Math.floor(n / 6));
  const outperf = isBenchmarkEnabled ? data.outperformance_pct : null;

  const lastStrat = strategy[n - 1].value;
  const lastSp = isBenchmarkEnabled && sp500.length ? sp500[sp500.length - 1].value : null;

  const handlePointerMove = (e: ReactPointerEvent<SVGSVGElement>) => {
    const svg = svgRef.current;
    if (!svg || n < 2) return;
    const rect = svg.getBoundingClientRect();
    if (rect.width <= 0) return;
    const svgX = ((e.clientX - rect.left) / rect.width) * W;
    const plotW = W - PAD.l - PAD.r;
    const ratio = Math.max(0, Math.min(1, (svgX - PAD.l) / plotW));
    const idx = Math.round(ratio * (n - 1));
    setHoverIdx((prev) => (prev === idx ? prev : idx));
  };

  const clearHover = () => setHoverIdx(null);

  const activeIdx = hoverIdx !== null ? Math.min(hoverIdx, n - 1) : null;
  const activeStrat = activeIdx !== null ? strategy[activeIdx] : null;
  const activeSpIdx =
    activeIdx !== null && isBenchmarkEnabled && sp500.length > 0
      ? sp500.length === n
        ? activeIdx
        : sp500.length === 1
        ? 0
        : Math.round((activeIdx / (n - 1)) * (sp500.length - 1))
      : null;
  const activeSp = activeSpIdx !== null ? sp500[activeSpIdx] : null;
  const activeX = activeIdx !== null ? xFor(n, activeIdx) : 0;
  const activeSpX = activeSpIdx !== null ? xFor(sp500.length, activeSpIdx) : activeX;
  const activePctX = (activeX / W) * 100;
  const flipTooltipLeft = activePctX > 55;

  return (
    <div>
      <div className="mb-2 flex flex-wrap items-center gap-[18px] text-xs text-muted-foreground">
        <span className="inline-flex items-center gap-2">
          <i className="inline-block h-[3px] w-3 rounded-sm bg-brand align-middle" /> IBTastyAgent
          <span className="font-mono font-semibold text-foreground">({fmtMoney0(lastStrat)})</span>
        </span>
        {isBenchmarkEnabled && (
          <span className="inline-flex items-center gap-2">
            <i className="inline-block h-[3px] w-3 rounded-sm bg-muted-foreground align-middle" /> S&amp;P 500
            {lastSp != null && (
              <span className="font-mono font-medium text-muted-foreground">({fmtMoney0(lastSp)})</span>
            )}
          </span>
        )}
        {isBenchmarkEnabled && outperf != null && (
          <span
            className={cn(
              "ml-auto rounded-full px-2.5 py-0.5 font-mono text-[11px] font-medium",
              outperf >= 0 ? "bg-gain-soft text-gain" : "bg-loss-soft text-loss"
            )}
          >
            outperformance {outperf > 0 ? "+" : outperf < 0 ? "−" : ""}
            {Math.abs(outperf).toFixed(2)}%
          </span>
        )}
        {!isBenchmarkEnabled && (
          <span className="ml-auto rounded-full border border-border bg-surface-2 px-2.5 py-0.5 font-mono text-[11px] text-muted-foreground">
            Custom capital disabled · S&amp;P 500 benchmark inactive
          </span>
        )}
      </div>

      <div className="relative">
        <svg
          ref={svgRef}
          viewBox={`0 0 ${W} ${H}`}
          width="100%"
          preserveAspectRatio="xMidYMid meet"
          className="block w-full cursor-crosshair select-none touch-pan-y"
          onPointerMove={handlePointerMove}
          onPointerDown={handlePointerMove}
          onPointerLeave={clearHover}
          onPointerCancel={clearHover}
        >
          {ticks.map((t, i) => (
            <g key={i}>
              <line x1={PAD.l} x2={W - PAD.r} y1={y(t)} y2={y(t)} stroke="hsl(var(--border))" strokeDasharray="3 3" />
              <text x={PAD.l - 8} y={y(t) + 4} textAnchor="end" className="fill-text-faint font-mono text-[10px]">
                ${(t / 1000).toFixed(1)}k
              </text>
            </g>
          ))}
          {strategy
            .filter((_, i) => i % labelStep === 0)
            .map((d, i) => (
              <text key={i} x={xFor(n, i * labelStep)} y={H - 4} textAnchor="middle" className="fill-text-faint font-mono text-[10px]">
                {d.date}
              </text>
            ))}
          <path d={areaPath} fill="hsl(var(--brand) / 0.13)" />
          {isBenchmarkEnabled && sp500Path && (
            <path
              d={sp500Path}
              fill="none"
              stroke="hsl(var(--muted-foreground))"
              strokeWidth="2"
              strokeDasharray="4 2"
            />
          )}
          <path d={strategyPath} fill="none" stroke="hsl(var(--brand))" strokeWidth="2.5" />

          {activeStrat && (
            <g className="pointer-events-none">
              <line
                x1={activeX}
                x2={activeX}
                y1={PAD.t}
                y2={H - PAD.b}
                stroke="hsl(var(--foreground) / 0.35)"
                strokeWidth="1"
                strokeDasharray="3 3"
              />
              {activeSp && (
                <circle
                  cx={activeSpX}
                  cy={y(activeSp.value)}
                  r={4}
                  fill="hsl(var(--muted-foreground))"
                  stroke="hsl(var(--card))"
                  strokeWidth="2"
                />
              )}
              <circle
                cx={activeX}
                cy={y(activeStrat.value)}
                r={4.5}
                fill="hsl(var(--brand))"
                stroke="hsl(var(--card))"
                strokeWidth="2"
              />
            </g>
          )}
        </svg>

        {activeStrat && (
          <>
            <div
              className="pointer-events-none absolute top-2 z-10 min-w-[168px] rounded-md border border-border-strong bg-surface-2/95 px-2.5 py-2 text-[11px] shadow-lg backdrop-blur-sm"
              style={
                flipTooltipLeft
                  ? { right: `calc(${100 - activePctX}% + 10px)` }
                  : { left: `calc(${activePctX}% + 10px)` }
              }
            >
              <div className="mb-1 font-mono text-[10px] font-medium text-muted-foreground">
                {formatPointTime(activeStrat)}
              </div>
              <div className="flex items-center justify-between gap-3 leading-5">
                <span className="inline-flex items-center gap-1.5 text-foreground">
                  <i className="inline-block h-[3px] w-2.5 rounded-sm bg-brand" />
                  IBTastyAgent
                </span>
                <span className="font-mono font-semibold text-foreground">
                  {fmtMoneyExact(activeStrat.value)}
                </span>
              </div>
              {activeSp && (
                <div className="flex items-center justify-between gap-3 leading-5">
                  <span className="inline-flex items-center gap-1.5 text-muted-foreground">
                    <i className="inline-block h-0 w-2.5 border-t-2 border-dashed border-muted-foreground" />
                    S&amp;P 500
                  </span>
                  <span className="font-mono font-medium text-muted-foreground">
                    {fmtMoneyExact(activeSp.value)}
                  </span>
                </div>
              )}
            </div>

            <div
              className="pointer-events-none absolute bottom-0 z-10 whitespace-nowrap rounded border border-border-strong bg-surface-2 px-1.5 py-0.5 font-mono text-[10px] leading-tight text-foreground shadow-sm"
              style={{
                left: `${activePctX}%`,
                transform:
                  activePctX < 14
                    ? "translateX(0%)"
                    : activePctX > 86
                    ? "translateX(-100%)"
                    : "translateX(-50%)",
              }}
            >
              {formatPointTime(activeStrat, true)}
            </div>
          </>
        )}
      </div>
    </div>
  );
}
