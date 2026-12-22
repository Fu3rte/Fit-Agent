import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { RefreshCw } from "lucide-react";
import {
  Bar,
  BarChart,
  CartesianGrid,
  ReferenceLine,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";
import { toast } from "sonner";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { getSleepSummary, syncSleepNow } from "@/lib/healthApi";
import {
  formatSleepMinutes,
  formatSleepScore,
  type SleepDailySummary,
  type SleepStageName,
} from "@/lib/healthContract";
import { HEALTH_CONFIG_QUERY_KEY, HEALTH_QUERY_KEY } from "@/lib/query";

const STAGE_COLORS: Record<SleepStageName, string> = {
  deep: "#9333ea",
  light: "#007bff",
  rem: "#38bdf8",
  awake: "#ea580c",
};

const STAGE_META = [
  { key: "deep", label: "深睡", color: STAGE_COLORS.deep },
  { key: "light", label: "浅睡", color: STAGE_COLORS.light },
  { key: "rem", label: "REM", color: STAGE_COLORS.rem },
  { key: "awake", label: "清醒", color: STAGE_COLORS.awake },
] as const;

interface SleepChartPoint {
  label: string;
  date: string;
  hasData: boolean;
  deep: number;
  light: number;
  rem: number;
  awake: number;
  topStage: SleepStageName;
  asleepMinutes: number;
  durationMinutes: number;
  deepMinutes: number;
  lightMinutes: number;
  remMinutes: number;
  awakeMinutes: number;
  score: number | null;
}

function getTopStage(night: SleepDailySummary): SleepStageName {
  if (night.awake_minutes > 0) return "awake";
  if (night.rem_minutes > 0) return "rem";
  if (night.light_minutes > 0) return "light";
  return "deep";
}

function parseIsoDateUtc(value: string): number | null {
  const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(value);
  if (!match) return null;
  const ms = Date.UTC(Number(match[1]), Number(match[2]) - 1, Number(match[3]));
  return Number.isFinite(ms) ? ms : null;
}

function buildChartData(nights: SleepDailySummary[]): SleepChartPoint[] {
  const sorted = [...nights].sort((a, b) => a.date.localeCompare(b.date));
  const toPoint = (night: SleepDailySummary): SleepChartPoint => ({
    label: night.date.slice(5),
    date: night.date,
    hasData: true,
    deep: night.deep_minutes / 60,
    light: night.light_minutes / 60,
    rem: night.rem_minutes / 60,
    awake: night.awake_minutes / 60,
    topStage: getTopStage(night),
    asleepMinutes: night.total_asleep_minutes,
    durationMinutes: night.total_duration_minutes,
    deepMinutes: night.deep_minutes,
    lightMinutes: night.light_minutes,
    remMinutes: night.rem_minutes,
    awakeMinutes: night.awake_minutes,
    score: night.sleep_score,
  });

  if (sorted.length < 2) return sorted.map(toPoint);
  const startMs = parseIsoDateUtc(sorted[0].date);
  const endMs = parseIsoDateUtc(sorted[sorted.length - 1].date);
  if (startMs === null || endMs === null || endMs < startMs) return sorted.map(toPoint);

  const byDate = new Map(sorted.map((n) => [n.date, n]));
  const result: SleepChartPoint[] = [];
  for (let ms = startMs; ms <= endMs; ms += 86_400_000) {
    const date = new Date(ms).toISOString().slice(0, 10);
    const night = byDate.get(date);
    if (night) {
      result.push(toPoint(night));
    } else {
      result.push({
        label: date.slice(5),
        date,
        hasData: false,
        deep: 0,
        light: 0,
        rem: 0,
        awake: 0,
        topStage: "deep",
        asleepMinutes: 0,
        durationMinutes: 0,
        deepMinutes: 0,
        lightMinutes: 0,
        remMinutes: 0,
        awakeMinutes: 0,
        score: null,
      });
    }
  }
  return result;
}

function RoundedStageBar(props: {
  x?: number;
  y?: number;
  width?: number;
  height?: number;
  fill?: string;
  payload?: SleepChartPoint;
  stage: SleepStageName;
}) {
  const { x = 0, y = 0, width = 0, height = 0, fill, payload, stage } = props;
  if (!Number.isFinite(width) || !Number.isFinite(height) || width <= 0 || height <= 0) {
    return null;
  }
  if (!payload || payload.topStage !== stage) {
    return <rect x={x} y={y} width={width} height={height} fill={fill} />;
  }
  const r = Math.min(4, width / 2, height);
  const d = `M${x},${y + height}V${y + r}Q${x},${y} ${x + r},${y}H${x + width - r}Q${x + width},${y} ${x + width},${y + r}V${y + height}Z`;
  return <path d={d} fill={fill} />;
}

function SleepTooltip({ point }: { point: SleepChartPoint }) {
  if (!point.hasData) {
    return (
      <div className="min-w-[132px] rounded-lg border border-border bg-popover px-3 py-2 text-xs text-popover-foreground shadow-md">
        <div className="mb-1 font-medium tabular-nums">{point.date}</div>
        <div className="text-muted-foreground">暂无记录</div>
      </div>
    );
  }

  const stageMinutes: Record<SleepStageName, number> = {
    deep: point.deepMinutes,
    light: point.lightMinutes,
    rem: point.remMinutes,
    awake: point.awakeMinutes,
  };

  return (
    <div className="min-w-[168px] rounded-lg border border-border bg-popover px-3 py-2.5 text-xs text-popover-foreground shadow-md">
      <div className="mb-2 flex items-center justify-between gap-4 border-b border-border pb-1.5 font-medium tabular-nums">
        <span>{point.date}</span>
        {point.score !== null && <span>{formatSleepScore(point.score)} 分</span>}
      </div>
      <div className="space-y-1 tabular-nums">
        <div className="flex items-center justify-between gap-4 font-medium">
          <span className="text-muted-foreground">总睡眠</span>
          <span>{formatSleepMinutes(point.asleepMinutes)}</span>
        </div>
        {point.durationMinutes > point.asleepMinutes && (
          <div className="flex items-center justify-between gap-4">
            <span className="text-muted-foreground">总时长</span>
            <span className="text-muted-foreground">
              {formatSleepMinutes(point.durationMinutes)}
            </span>
          </div>
        )}
        <div className="my-1 border-t border-border/70" />
        {STAGE_META.map((stage) => (
          <div key={stage.key} className="flex items-center justify-between gap-4">
            <span className="flex items-center gap-1.5 text-muted-foreground">
              <span
                className="size-2 shrink-0 rounded-[2px]"
                style={{ backgroundColor: stage.color }}
              />
              {stage.label}
            </span>
            <span>{formatSleepMinutes(stageMinutes[stage.key])}</span>
          </div>
        ))}
      </div>
    </div>
  );
}

export default function SleepCard() {
  const queryClient = useQueryClient();
  const sleep = useQuery({
    queryKey: HEALTH_QUERY_KEY,
    queryFn: ({ signal }) => getSleepSummary(14, false, signal),
  });

  const refreshMut = useMutation({
    mutationFn: () => syncSleepNow(14),
    onSuccess: (data) => {
      queryClient.setQueryData(HEALTH_QUERY_KEY, data);
      void queryClient.invalidateQueries({ queryKey: HEALTH_CONFIG_QUERY_KEY });
    },
    onError: (err: unknown) => toast.error(err instanceof Error ? err.message : "同步失败"),
  });

  const data = sleep.data;
  const summary = data?.summary;
  const nights = data?.nights ?? [];
  const latest = summary?.latest_night ?? null;

  const chartData = buildChartData(nights);

  return (
    <Card>
      <CardHeader className="flex flex-row items-center justify-between gap-3">
        <div className="flex flex-wrap items-center gap-2">
          {summary && nights.length > 0 && <CardTitle>最近{summary.nights_with_data} 晚</CardTitle>}

          {data?.status === "auth_expired" && <Badge variant="outline">登录已过期</Badge>}
          {data?.status === "unpaired" && <Badge variant="secondary">未配对</Badge>}
          {data?.status === "unavailable" && <Badge variant="outline">暂不可用</Badge>}
          {data?.meta.stale && <Badge variant="secondary">缓存</Badge>}
        </div>
        <Button
          variant="outline"
          size="sm"
          disabled={refreshMut.isPending}
          onClick={() => refreshMut.mutate()}
        >
          <RefreshCw className={refreshMut.isPending ? "animate-spin" : undefined} aria-hidden />
          {refreshMut.isPending ? "同步中…" : "刷新"}
        </Button>
      </CardHeader>

      <CardContent className="space-y-5">
        {sleep.isLoading ? (
          <p className="text-sm text-muted-foreground">加载中…</p>
        ) : sleep.isError ? (
          <p role="alert" className="text-sm text-destructive">{sleep.error.message}</p>
        ) : !data || data.status === "unpaired" ? (
          <p className="text-sm text-muted-foreground">未配对</p>
        ) : data.status === "auth_expired" && (nights.length === 0 || !summary) ? (
          <p className="text-sm text-muted-foreground">登录已过期</p>
        ) : data.status === "unavailable" && (nights.length === 0 || !summary) ? (
          <p className="text-sm text-muted-foreground">
            {data.warnings[0] ?? "睡眠数据暂不可用"}
          </p>
        ) : data.status === "disabled" || nights.length === 0 || !summary ? (
          <p className="text-sm text-muted-foreground">暂无睡眠记录</p>
        ) : (
          <>
            <div className="grid grid-cols-2 gap-3 sm:grid-cols-4">
              <div className="rounded-xl border border-border bg-secondary/50 px-4 py-3.5">
                <div className="text-xs font-medium text-muted-foreground">平均睡眠</div>
                <div className="mt-1.5 text-2xl font-semibold tracking-tight tabular-nums">
                  {formatSleepMinutes(summary.avg_asleep_minutes)}
                </div>
              </div>
              <div className="rounded-xl border border-border bg-secondary/50 px-4 py-3.5">
                <div className="flex items-center justify-between gap-2 text-xs font-medium text-muted-foreground">
                  <span>最近睡眠</span>
                  {latest && <span className="tabular-nums">{latest.date.slice(5)}</span>}
                </div>
                <div className="mt-1.5 text-2xl font-semibold tracking-tight tabular-nums">
                  {formatSleepMinutes(latest?.total_asleep_minutes ?? null)}
                </div>
              </div>
              <div className="rounded-xl border border-border bg-secondary/50 px-4 py-3.5">
                <div className="flex items-center gap-1.5 text-xs font-medium text-muted-foreground">
                  <span
                    className="size-2 shrink-0 rounded-[2px]"
                    style={{ backgroundColor: STAGE_COLORS.deep }}
                  />
                  <span>深睡均值</span>
                </div>
                <div className="mt-1.5 text-2xl font-semibold tracking-tight tabular-nums">
                  {formatSleepMinutes(summary.avg_deep_minutes)}
                </div>
              </div>
              <div className="rounded-xl border border-border bg-secondary/50 px-4 py-3.5">
                {summary.avg_sleep_score != null ? (
                  <>
                    <div className="text-xs font-medium text-muted-foreground">平均评分</div>
                    <div className="mt-1.5 flex items-baseline gap-1 tabular-nums">
                      <span className="text-2xl font-semibold tracking-tight">
                        {formatSleepScore(summary.avg_sleep_score)}
                      </span>
                      <span className="text-xs text-muted-foreground">/ 100</span>
                    </div>
                  </>
                ) : (
                  <>
                    <div className="text-xs font-medium text-muted-foreground">不足 6h</div>
                    <div className="mt-1.5 text-2xl font-semibold tracking-tight tabular-nums">
                      {summary.short_sleep_nights} 晚
                    </div>
                  </>
                )}
              </div>
            </div>

            <div className="rounded-xl border border-border bg-background/40 p-4">
              <div className="mb-4 flex flex-wrap items-center justify-between gap-3">
                <span className="text-sm font-medium text-foreground">每日睡眠构成</span>
                <div className="flex flex-wrap items-center gap-x-4 gap-y-1.5 text-xs font-medium">
                  {STAGE_META.map((seg) => (
                    <div key={seg.key} className="flex items-center gap-1.5">
                      <span
                        className="size-2.5 shrink-0 rounded-[3px]"
                        style={{ backgroundColor: seg.color }}
                      />
                      <span className="text-muted-foreground">{seg.label}</span>
                    </div>
                  ))}
                </div>
              </div>

              <div className="h-[260px] w-full">
                <ResponsiveContainer width="100%" height="100%">
                  <BarChart
                    data={chartData}
                    margin={{ top: 8, right: 48, left: 0, bottom: 0 }}
                    barCategoryGap="24%"
                    maxBarSize={36}
                  >
                    <CartesianGrid
                      strokeDasharray="3 3"
                      vertical={false}
                      stroke="var(--border)"
                      strokeOpacity={0.8}
                    />
                    <XAxis
                      dataKey="label"
                      tick={{ fontSize: 12, fill: "var(--muted-foreground)" }}
                      tickLine={false}
                      axisLine={false}
                      tickMargin={8}
                    />
                    <YAxis
                      unit="h"
                      width={36}
                      tick={{ fontSize: 12, fill: "var(--muted-foreground)" }}
                      tickLine={false}
                      axisLine={false}
                    />
                    <ReferenceLine
                      y={7}
                      stroke="var(--muted-foreground)"
                      strokeDasharray="4 4"
                      strokeOpacity={0.65}
                      label={{
                        value: "参考 7h",
                        position: "right",
                        fill: "var(--muted-foreground)",
                        fontSize: 11,
                      }}
                    />
                    <Tooltip
                      cursor={{ fill: "var(--muted)", opacity: 0.45 }}
                      content={({ active, payload }) => {
                        if (!active || !payload || payload.length === 0) return null;
                        const point = payload[0]?.payload as SleepChartPoint | undefined;
                        return point ? <SleepTooltip point={point} /> : null;
                      }}
                    />
                    {STAGE_META.map((seg) => (
                      <Bar
                        key={seg.key}
                        dataKey={seg.key}
                        stackId="sleep"
                        fill={seg.color}
                        shape={<RoundedStageBar stage={seg.key} />}
                      />
                    ))}
                  </BarChart>
                </ResponsiveContainer>
              </div>
            </div>
          </>
        )}
      </CardContent>
    </Card>
  );
}
