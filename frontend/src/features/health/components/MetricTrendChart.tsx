import { memo, useId, useMemo } from "react";
import { Area, AreaChart, CartesianGrid, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { HEALTH_TREND_METRICS, type HealthTrendMetric, type HealthTrendMetricOption, type HealthTrendPoint } from "@/lib/healthContract";
import { cn } from "@/lib/utils";

interface MetricTrendChartProps {
  metric: HealthTrendMetric; onMetricChange: (metric: HealthTrendMetric) => void;
  points: HealthTrendPoint[]; summary?: Record<string, unknown> | null; days: number;
  isLoading?: boolean; isFetching?: boolean; error?: string | null;
}
interface TooltipProps {
  active?: boolean; payload?: ReadonlyArray<{ value?: number | string | null; payload?: HealthTrendPoint }>;
  label?: string | number; unit: string; metricLabel: string; metric: HealthTrendMetric;
}

function fmtNum(v: number, metric: HealthTrendMetric): string {
  if (metric === "weight_kg") return v.toFixed(1);
  if (metric === "steps" || metric === "active_kcal") return Math.round(v).toLocaleString("zh-CN");
  return Number.isInteger(v) ? String(v) : v.toFixed(1);
}
const fmtShort = (v: number, metric: HealthTrendMetric) =>
  metric === "sleep_minutes" ? `${Math.floor(v / 60)}h${Math.round(v % 60)}m` : fmtNum(v, metric);
function fmtAxis(raw: string): string {
  const m = raw.match(/^\d{4}-(\d{2})-(\d{2})/);
  return m ? `${m[1]}/${m[2]}` : raw;
}
function readSummary(summary: Record<string, unknown> | null | undefined, keys: string[]): number | null {
  if (!summary) return null;
  for (const k of keys) if (typeof summary[k] === "number" && Number.isFinite(summary[k])) return summary[k] as number;
  return null;
}

function CustomTrendTooltip({ active, payload, label, unit, metricLabel, metric }: TooltipProps) {
  if (!active || !payload?.length) return null;
  const first = payload[0], raw = first?.value;
  const num = typeof raw === "number" && Number.isFinite(raw) ? raw : null;
  const bucket = first?.payload?.bucket || (label !== undefined ? String(label) : "");
  return (
    <div className="rounded-lg border border-border bg-popover px-3 py-2 text-xs text-popover-foreground shadow-md">
      <p className="mb-1 text-muted-foreground">{bucket}</p>
      <p className="font-medium tabular-nums">
        {metricLabel}：
        {num !== null ? (metric === "sleep_minutes" ? `${fmtShort(num, metric)}（${Math.round(num)} ${unit}）` : `${fmtNum(num, metric)} ${unit}`) : "无数据"}
      </p>
    </div>
  );
}

export const MetricTrendChart = memo(function MetricTrendChart({
  metric, onMetricChange, points, summary, days, isLoading = false, isFetching = false, error = null,
}: MetricTrendChartProps) {
  const gradientId = useId();
  const activeOption: HealthTrendMetricOption = useMemo(
    () => HEALTH_TREND_METRICS.find((item) => item.value === metric) ?? HEALTH_TREND_METRICS[0],
    [metric],
  );
  const validValues = useMemo(
    () => points.map((p) => p.value).filter((v): v is number => v !== null && Number.isFinite(v)),
    [points],
  );
  const stats = useMemo(() => {
    const avg = readSummary(summary, ["avg", "mean", "average"]);
    const max = readSummary(summary, ["max", "maximum"]);
    const min = readSummary(summary, ["min", "minimum"]);
    if (!validValues.length) return [["均值", avg], ["最高", max], ["最低", min]] as const;
    return [
      ["均值", avg ?? validValues.reduce((a, b) => a + b, 0) / validValues.length],
      ["最高", max ?? Math.max(...validValues)],
      ["最低", min ?? Math.min(...validValues)],
    ] as const;
  }, [summary, validValues]);

  const hasData = validValues.length > 0;
  return (
    <Card>
      <CardHeader className="gap-4 pb-4">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2">
            <CardTitle>指标趋势</CardTitle>
            <span className="text-xs text-muted-foreground">
              近 {days} 天 · {activeOption.label}{isFetching && !isLoading ? " · 更新中…" : ""}
            </span>
          </div>
          {hasData && (
            <div className="flex flex-wrap items-center gap-3 text-xs text-muted-foreground tabular-nums">
              {stats.map(([lbl, val]) => val !== null && (
                <span key={lbl}>
                  {lbl}{" "}
                  <strong className="font-medium text-foreground">
                    {fmtShort(val, metric)}{metric === "sleep_minutes" ? "" : ` ${activeOption.unit}`}
                  </strong>
                </span>
              ))}
            </div>
          )}
        </div>
        <div className="flex flex-wrap gap-1.5" role="tablist" aria-label="选择趋势指标">
          {HEALTH_TREND_METRICS.map((opt) => {
            const active = opt.value === metric;
            return (
              <button key={opt.value} type="button" role="tab" aria-selected={active} onClick={() => onMetricChange(opt.value)} className={cn(
                "rounded-full border px-3 py-1 text-xs font-medium transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring/50",
                active ? "border-transparent bg-primary text-primary-foreground" : "border-border bg-transparent text-muted-foreground hover:bg-accent hover:text-foreground",
              )}>{opt.label}</button>
            );
          })}
        </div>
      </CardHeader>
      <CardContent>
        {isLoading ? (
          <div className="flex h-64 items-center justify-center text-sm text-muted-foreground">加载趋势数据…</div>
        ) : error ? (
          <div className="flex h-64 items-center justify-center rounded-lg border border-dashed border-destructive/40 px-4 text-center text-sm text-destructive">{error}</div>
        ) : !hasData ? (
          <div className="flex h-64 flex-col items-center justify-center gap-1 rounded-lg border border-dashed border-border px-4 text-center">
            <p className="text-sm font-medium text-foreground">暂无{activeOption.label}趋势数据</p>
            <p className="text-xs text-muted-foreground">当前时间范围内没有来自 Mi Health Pro 的有效记录，不会自动补全或伪造数据。</p>
          </div>
        ) : (
          <div className="h-64 w-full">
            <ResponsiveContainer width="100%" height="100%">
              <AreaChart data={points} margin={{ top: 8, right: 12, left: 0, bottom: 0 }}>
                <defs>
                  <linearGradient id={gradientId} x1="0" y1="0" x2="0" y2="1">
                    <stop offset="5%" stopColor={activeOption.stroke} stopOpacity={0.28} />
                    <stop offset="95%" stopColor={activeOption.stroke} stopOpacity={0.02} />
                  </linearGradient>
                </defs>
                <CartesianGrid stroke="var(--border)" strokeDasharray="3 3" vertical={false} />
                <XAxis dataKey="label" tickFormatter={fmtAxis} tick={{ fontSize: 11, fill: "var(--muted-foreground)" }} tickLine={false} axisLine={{ stroke: "var(--border)" }} minTickGap={16} />
                <YAxis tick={{ fontSize: 11, fill: "var(--muted-foreground)" }} tickLine={false} axisLine={false} width={48} domain={["auto", "auto"]} />
                <Tooltip content={<CustomTrendTooltip metric={metric} unit={activeOption.unit} metricLabel={activeOption.label} />} />
                <Area type="monotone" dataKey="value" name={activeOption.label} stroke={activeOption.stroke} strokeWidth={2} fill={`url(#${gradientId})`}
                  connectNulls={false} dot={{ r: 2.5, fill: activeOption.stroke, strokeWidth: 0 }} activeDot={{ r: 4.5, fill: activeOption.stroke, strokeWidth: 0 }} isAnimationActive={false} />
              </AreaChart>
            </ResponsiveContainer>
          </div>
        )}
      </CardContent>
    </Card>
  );
});
