import { type ReactNode, useCallback, useMemo, useState } from "react";
import { keepPreviousData, useMutation, useQuery } from "@tanstack/react-query";
import { Activity, AlertTriangle, Droplets, Flame, Footprints, Gauge, HeartPulse, Info, MoonStar, RefreshCw, Scale, Settings2 } from "lucide-react";
import { toast } from "sonner";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { fetchHealthConfig, fetchHealthDashboard, fetchHealthTrends, normalizeTrendResponse, triggerHealthSync } from "@/lib/healthApi";
import { HealthApiError, type HealthMeta, type HealthPerfSnapshot, type HealthTrendMetric } from "@/lib/healthContract";
import { HEALTH_CONFIG_QUERY_KEY, HEALTH_QUERY_KEY, queryClient } from "@/lib/query";
import { cn } from "@/lib/utils";
import { HealthConfigDialog } from "./HealthConfigDialog";
import { MetricTrendChart } from "./components/MetricTrendChart";

type DateRangeDays = 7 | 14 | 30;
type UnknownRecord = Record<string, unknown>;
const RANGE_OPTIONS: readonly DateRangeDays[] = [7, 14, 30];
const AMBER_BADGE = "border-amber-500/40 bg-amber-500/10 text-amber-700 dark:text-amber-300";

const isRecord = (v: unknown): v is UnknownRecord => typeof v === "object" && v !== null && !Array.isArray(v);
const unwrap = (p: UnknownRecord | null | undefined): UnknownRecord | null => (p ? (isRecord(p.data) ? p.data : p) : null);

function pick<T>(src: UnknownRecord | null, keys: readonly string[], guard: (v: unknown) => v is T): T | null {
  if (!src) return null;
  for (const k of keys) if (guard(src[k])) return src[k];
  return null;
}
const pickRec = (src: UnknownRecord | null, keys: readonly string[]) => pick(src, keys, isRecord);
const pickNum = (src: UnknownRecord | null, keys: readonly string[]) =>
  pick(src, keys, (v): v is number => typeof v === "number" && Number.isFinite(v));
const pickStr = (src: UnknownRecord | null, keys: readonly string[]) => {
  const s = pick(src, keys, (v): v is string => typeof v === "string" && v.trim() !== "");
  return s === null ? null : s.trim();
};
function pickArr(src: UnknownRecord | null, keys: readonly string[]): UnknownRecord[] {
  const arr = pick(src, keys, Array.isArray);
  return arr ? arr.filter(isRecord) : [];
}

function fmtTime(raw: string | null | undefined): string | null {
  if (!raw) return null;
  const d = new Date(raw);
  if (Number.isNaN(d.getTime())) return raw;
  const p = (n: number) => String(n).padStart(2, "0");
  return `${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
}
function fmtDur(minutes: number | null): string {
  if (minutes === null || minutes <= 0) return "—";
  const h = Math.floor(minutes / 60), m = Math.round(minutes % 60);
  return h === 0 ? `${m} 分钟` : `${h} 小时 ${m} 分钟`;
}
function fmtDist(meters: number | null, km: number | null): string {
  if (km !== null) return `${km.toFixed(2)} km`;
  if (meters !== null) return `${(meters / 1000).toFixed(2)} km`;
  return "—";
}
function isoDaysAgo(daysAgo: number): string {
  const d = new Date();
  d.setDate(d.getDate() - daysAgo);
  const p = (n: number) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`;
}
function cacheBadge(meta: HealthMeta): { label: string; className: string } {
  if (meta.cache_fallback) return { label: "FALLBACK", className: AMBER_BADGE };
  if (meta.cache_stale_served) return { label: "SWR", className: "border-sky-500/40 bg-sky-500/10 text-sky-700 dark:text-sky-300" };
  if (meta.cache_hit) return { label: "HIT", className: "border-emerald-500/40 bg-emerald-500/10 text-emerald-700 dark:text-emerald-300" };
  return { label: "LIVE", className: "border-border bg-secondary text-secondary-foreground" };
}
const fmtP95 = (perf: HealthPerfSnapshot | null) =>
  perf && (perf.upstream_calls !== 0 || perf.p95_ms > 0) ? `p95 ${Math.round(perf.p95_ms)} ms` : null;
const stressLabel = (v: number | null, raw: string | null) =>
  raw ?? (v === null ? "—" : v <= 29 ? "放松" : v <= 59 ? "正常" : v <= 79 ? "中等" : "偏高");
const fmtInt = (v: number | null, unit = "") => (v !== null ? `${Math.round(v)}${unit}` : "—");
const fmtFixed = (v: number | null, unit = "") => (v !== null ? `${v.toFixed(1)}${unit}` : "—");

function KpiCard({ title, icon, primary, primaryUnit, children }: {
  title: string; icon: ReactNode; primary: string; primaryUnit?: string; children: ReactNode;
}) {
  return (
    <Card className="h-full">
      <CardHeader className="flex-row items-center justify-between space-y-0 px-5 pt-5 pb-2">
        <span className="text-xs font-medium text-muted-foreground">{title}</span>
        <span className="text-muted-foreground">{icon}</span>
      </CardHeader>
      <CardContent className="flex flex-1 flex-col gap-3 px-5 pb-5">
        <div className="flex items-baseline gap-1.5">
          <span className="font-display text-2xl font-medium tracking-tight tabular-nums">{primary}</span>
          {primaryUnit && primary !== "—" && <span className="text-xs text-muted-foreground">{primaryUnit}</span>}
        </div>
        <div className="mt-auto space-y-1.5 text-xs text-muted-foreground">{children}</div>
      </CardContent>
    </Card>
  );
}

const StatRow = ({ label, value }: { label: string; value: string }) => (
  <div className="flex items-center justify-between gap-2">
    <span>{label}</span>
    <span className="font-medium text-foreground tabular-nums">{value}</span>
  </div>
);

function OnboardingView({ disabled, onOpenConfig }: { disabled: boolean; onOpenConfig: () => void }) {
  return (
    <div className="h-full overflow-y-auto">
      <div className="mx-auto flex w-full max-w-4xl flex-col gap-6 px-6 py-10">
        <header>
          <h1 className="font-display text-3xl leading-none font-light tracking-tight">健康数据</h1>
          <p className="mt-2 text-sm text-muted-foreground">只读同步小米运动健康（Mi Health Pro）穿戴设备遥测数据</p>
        </header>
        <Card>
          <CardHeader>
            <div className="flex items-center gap-2">
              <Activity className="size-5 text-primary" aria-hidden />
              <CardTitle>{disabled ? "Mi Health Pro 已禁用" : "尚未连接 Mi Health Pro"}</CardTitle>
            </div>
            <CardDescription className="max-w-2xl leading-relaxed">
              {disabled
                ? "当前配置已关闭健康数据同步开关。打开连接设置并重新启用后，即可恢复仪表盘与趋势展示。"
                : "连接本地或内网部署的 Mi Health Pro 只读服务（默认推荐端口 8001，避免与 Fit-Agent 后端端口 8000 冲突），即可查看步数、睡眠、心率、血氧、压力、体脂秤与穿戴运动记录。"}
            </CardDescription>
          </CardHeader>
          <CardContent className="space-y-4">
            <div className="rounded-lg border bg-muted/40 px-4 py-3 text-xs leading-relaxed text-muted-foreground">
              <p className="flex items-start gap-2">
                <Info className="mt-0.5 size-3.5 shrink-0" aria-hidden />
                <span>当前 Mi Health Pro 数据为穿戴设备只读遥测（不含 HRV），不会自动覆盖 Fit-Agent 个人画像或力量训练记录。</span>
              </p>
            </div>
            <Button onClick={onOpenConfig}>
              <Settings2 className="size-4" aria-hidden />
              配置 Mi Health Pro
            </Button>
          </CardContent>
        </Card>
      </div>
    </div>
  );
}

export default function HealthPage() {
  const [days, setDays] = useState<DateRangeDays>(7);
  const [trendMetric, setTrendMetric] = useState<HealthTrendMetric>("steps");
  const [configOpen, setConfigOpen] = useState(false);
  const handleMetricChange = useCallback((m: HealthTrendMetric) => setTrendMetric(m), []);

  const configQuery = useQuery({ queryKey: HEALTH_CONFIG_QUERY_KEY, queryFn: ({ signal }) => fetchHealthConfig(signal), staleTime: 30_000 });
  const enabled = configQuery.data?.configured === true && configQuery.data?.enabled === true;

  const dashboardQuery = useQuery({
    queryKey: [...HEALTH_QUERY_KEY, "dashboard", days],
    queryFn: ({ signal }) => fetchHealthDashboard({ days }, signal),
    enabled, placeholderData: keepPreviousData, staleTime: 30_000,
    retry: (n, err) => !(err instanceof HealthApiError && err.status === 409) && n < 1,
  });

  const trendRange = useMemo(
    () => ({ start: isoDaysAgo(Math.max(0, days - 1)), end: dashboardQuery.data?.date ?? isoDaysAgo(0) }),
    [dashboardQuery.data?.date, days],
  );
  const trendsQuery = useQuery({
    queryKey: [...HEALTH_QUERY_KEY, "trends", trendMetric, days, trendRange.end],
    queryFn: ({ signal }) => fetchHealthTrends({ metric: trendMetric, start: trendRange.start, end: trendRange.end, granularity: "day" }, signal),
    enabled, placeholderData: keepPreviousData, staleTime: 30_000,
  });

  const syncMutation = useMutation({
    mutationFn: () => triggerHealthSync({ mode: "incremental" }),
    onSuccess: async () => {
      await queryClient.invalidateQueries({ queryKey: HEALTH_QUERY_KEY });
      toast.success("已触发增量同步并刷新健康数据");
    },
    onError: (err) => toast.error(err instanceof Error ? err.message : "同步失败"),
  });

  const dashboard = dashboardQuery.data;
  const overview = useMemo(() => unwrap(dashboard?.overview), [dashboard?.overview]);
  const sleepRoot = useMemo(() => unwrap(dashboard?.sleep), [dashboard?.sleep]);
  const bodyRoot = useMemo(() => unwrap(dashboard?.body), [dashboard?.body]);
  const workoutsRoot = useMemo(() => unwrap(dashboard?.workouts), [dashboard?.workouts]);

  const metrics = useMemo(() => {
    const actNode = pickRec(overview, ["activity", "activity_today", "today"]) ?? overview;
    const sleepNode = pickRec(sleepRoot, ["latest", "sleep_latest"]) ?? pickRec(overview, ["sleep", "sleep_latest"]) ?? pickRec(sleepRoot, ["summary", "sleep_summary"]);
    const deep = pickNum(sleepNode, ["deep_minutes", "deep_sleep_minutes", "deep"]);
    const light = pickNum(sleepNode, ["light_minutes", "light_sleep_minutes", "light"]);
    const rem = pickNum(sleepNode, ["rem_minutes", "rem_sleep_minutes", "rem"]);
    const hrNode = pickRec(overview, ["heart_rate", "heart", "heart_today"]);
    const spo2Node = pickRec(overview, ["spo2", "spo2_today"]);
    const stressNode = pickRec(overview, ["stress", "stress_today"]);
    const bodyNode = pickRec(bodyRoot, ["latest", "body_latest"]) ?? pickRec(overview, ["body", "body_latest"]) ?? bodyRoot;
    const weight = pickNum(bodyNode, ["weight_kg", "weight"]);
    const bodyFat = pickNum(bodyNode, ["body_fat_pct", "body_fat", "fat_pct"]);
    const bmi = pickNum(bodyNode, ["bmi"]);
    return {
      activity: {
        steps: pickNum(actNode, ["steps", "step_count", "total_steps"]),
        distanceM: pickNum(actNode, ["distance_m", "distance_meters", "distance"]),
        distanceKm: pickNum(actNode, ["distance_km"]),
        activeKcal: pickNum(actNode, ["active_kcal", "calories", "active_calories", "kcal"]),
      },
      sleep: {
        totalMinutes: pickNum(sleepNode, ["duration_minutes", "total_minutes", "sleep_minutes", "avg_duration_minutes"]),
        efficiency: pickNum(sleepNode, ["efficiency", "sleep_efficiency", "efficiency_pct"]),
        score: pickNum(sleepNode, ["score", "sleep_score"]),
        deep, light, rem, stageTotal: (deep ?? 0) + (light ?? 0) + (rem ?? 0),
      },
      heart: {
        latest: pickNum(hrNode, ["latest", "latest_bpm", "current", "bpm"]),
        resting: pickNum(hrNode, ["resting", "resting_hr", "rhr"]),
        min: pickNum(hrNode, ["min", "min_bpm"]),
        max: pickNum(hrNode, ["max", "max_bpm"]),
      },
      spo2: {
        latest: pickNum(spo2Node, ["latest", "latest_pct", "value"]),
        avg: pickNum(spo2Node, ["avg", "mean", "average"]),
        min: pickNum(spo2Node, ["min", "min_pct"]),
      },
      stress: {
        latest: pickNum(stressNode, ["latest", "value", "score"]),
        avg: pickNum(stressNode, ["avg", "mean", "average"]),
        level: pickStr(stressNode, ["level", "category", "label"]),
      },
      body: { weight, bodyFat, bmi, empty: weight === null && bodyFat === null && bmi === null },
    };
  }, [overview, sleepRoot, bodyRoot]);

  const workoutItems = useMemo(() => {
    const list = pickArr(workoutsRoot, ["items", "workouts", "records", "list"]);
    if (list.length > 0) return list.slice(0, 12);
    return Array.isArray(dashboard?.workouts) ? dashboard.workouts.filter(isRecord) : [];
  }, [workoutsRoot, dashboard?.workouts]);

  const trendData = useMemo(() => {
    if (trendsQuery.data !== undefined) return normalizeTrendResponse(trendsQuery.data, trendMetric);
    if (dashboard && dashboard.trends !== null && dashboard.trend_metric === trendMetric) return normalizeTrendResponse(dashboard.trends, trendMetric);
    return normalizeTrendResponse(null, trendMetric);
  }, [trendsQuery.data, dashboard, trendMetric]);

  if (configQuery.isLoading) {
    return <div className="flex h-full items-center justify-center text-sm text-muted-foreground">加载健康数据配置…</div>;
  }
  if (configQuery.isError) {
    return (
      <div className="h-full overflow-y-auto">
        <div className="mx-auto flex w-full max-w-4xl flex-col gap-4 px-6 py-10">
          <h1 className="font-display text-3xl leading-none font-light tracking-tight">健康数据</h1>
          <Card className="border-destructive/40">
            <CardHeader>
              <CardTitle>无法读取连接配置</CardTitle>
              <CardDescription className="text-destructive">{configQuery.error.message}</CardDescription>
            </CardHeader>
            <CardContent className="flex gap-3">
              <Button onClick={() => configQuery.refetch()}>重试</Button>
              <Button variant="outline" onClick={() => setConfigOpen(true)}>打开连接设置</Button>
            </CardContent>
          </Card>
          {configOpen && <HealthConfigDialog onClose={() => setConfigOpen(false)} />}
        </div>
      </div>
    );
  }

  const notConfiguredError = dashboardQuery.error instanceof HealthApiError && dashboardQuery.error.status === 409;
  if (!enabled || notConfiguredError) {
    const isDisabled = configQuery.data !== undefined && configQuery.data.configured && !configQuery.data.enabled;
    return (
      <>
        <OnboardingView disabled={isDisabled} onOpenConfig={() => setConfigOpen(true)} />
        {configOpen && <HealthConfigDialog onClose={() => setConfigOpen(false)} />}
      </>
    );
  }

  const { activity, sleep, heart, spo2, stress, body } = metrics;
  const meta = dashboard?.meta ?? null;
  const cacheInfo = meta ? cacheBadge(meta) : null;
  const p95Text = fmtP95(dashboard?.perf ?? null);
  const sleepStages = [
    ["深睡", sleep.deep, "bg-indigo-600 dark:bg-indigo-400", "深"],
    ["浅睡", sleep.light, "bg-sky-400 dark:bg-sky-500", "浅"],
    ["REM", sleep.rem, "bg-violet-400 dark:bg-violet-300", "REM"],
  ] as const;

  const kpiCards: Array<{ title: string; icon: ReactNode; primary: string; primaryUnit?: string; body: ReactNode }> = [
    {
      title: "活动", icon: <Footprints className="size-4" aria-hidden />,
      primary: activity.steps !== null ? Math.round(activity.steps).toLocaleString("zh-CN") : "—", primaryUnit: "步",
      body: (
        <>
          <StatRow label="距离" value={fmtDist(activity.distanceM, activity.distanceKm)} />
          <StatRow label="活动消耗" value={fmtInt(activity.activeKcal, " kcal")} />
        </>
      ),
    },
    {
      title: "睡眠", icon: <MoonStar className="size-4" aria-hidden />, primary: fmtDur(sleep.totalMinutes),
      body: (
        <>
          <StatRow label="效率 / 评分" value={`${fmtInt(sleep.efficiency, "%")} / ${fmtInt(sleep.score)}`} />
          {sleep.stageTotal > 0 ? (
            <div className="space-y-1 pt-0.5">
              <div className="flex h-2 w-full overflow-hidden rounded-full bg-muted">
                {sleepStages.map(([name, val, cls]) => val !== null && val > 0 && (
                  <div key={name} className={cls} style={{ width: `${(val / sleep.stageTotal) * 100}%` }} title={`${name} ${Math.round(val)} 分钟`} />
                ))}
              </div>
              <p className="flex flex-wrap gap-x-2 text-[11px] tabular-nums">
                {sleepStages.map(([, val, , short]) => <span key={short}>{short} {val !== null ? `${Math.round(val)}m` : "—"}</span>)}
              </p>
            </div>
          ) : <p className="text-[11px]">暂无睡眠阶段明细</p>}
        </>
      ),
    },
    {
      title: "心率", icon: <HeartPulse className="size-4" aria-hidden />, primary: fmtInt(heart.latest), primaryUnit: "bpm",
      body: (
        <>
          <StatRow label="静息心率" value={fmtInt(heart.resting, " bpm")} />
          <StatRow label="区间" value={heart.min !== null || heart.max !== null ? `${fmtInt(heart.min)}–${fmtInt(heart.max)} bpm` : "—"} />
        </>
      ),
    },
    {
      title: "血氧", icon: <Droplets className="size-4" aria-hidden />, primary: fmtInt(spo2.latest), primaryUnit: "%",
      body: (<><StatRow label="平均" value={fmtFixed(spo2.avg, "%")} /><StatRow label="最低" value={fmtInt(spo2.min, "%")} /></>),
    },
    {
      title: "压力", icon: <Gauge className="size-4" aria-hidden />, primary: fmtInt(stress.latest), primaryUnit: "分",
      body: (<><StatRow label="平均" value={fmtInt(stress.avg, " 分")} /><StatRow label="等级" value={stressLabel(stress.latest, stress.level)} /></>),
    },
    {
      title: "身体成分", icon: <Scale className="size-4" aria-hidden />, primary: fmtFixed(body.weight), primaryUnit: "kg",
      body: body.empty
        ? <p className="text-xs text-muted-foreground">暂无体脂秤数据</p>
        : (<><StatRow label="体脂率" value={fmtFixed(body.bodyFat, "%")} /><StatRow label="BMI" value={fmtFixed(body.bmi)} /></>),
    },
  ];

  return (
    <div className="h-full overflow-y-auto">
      <div className="mx-auto flex w-full max-w-5xl flex-col gap-6 px-6 py-8">
        <header className="flex flex-col gap-4">
          <div className="flex flex-wrap items-start justify-between gap-4">
            <div className="space-y-2">
              <h1 className="font-display text-3xl leading-none font-light tracking-tight">健康数据</h1>
              <div className="flex flex-wrap items-center gap-2 text-xs">
                {meta?.last_synced_at != null && <Badge variant="outline" className="font-normal tabular-nums">同步：{fmtTime(meta.last_synced_at)}</Badge>}
                {meta?.data_as_of != null && <Badge variant="outline" className="font-normal tabular-nums">数据截至：{meta.data_as_of}</Badge>}
                {meta?.stale && <Badge variant="outline" className={AMBER_BADGE}>数据可能过期</Badge>}
                {cacheInfo && <Badge variant="outline" className={cn("font-mono text-[11px]", cacheInfo.className)}>{cacheInfo.label}</Badge>}
                {p95Text && <Badge variant="secondary" className="font-mono text-[11px] font-normal tabular-nums">{p95Text}</Badge>}
              </div>
            </div>
            <div className="flex flex-wrap items-center gap-2">
              <div className="inline-flex rounded-full border bg-card p-0.5" role="group" aria-label="日期范围">
                {RANGE_OPTIONS.map((opt) => (
                  <button key={opt} type="button" onClick={() => setDays(opt)} className={cn(
                    "rounded-full px-3 py-1 text-xs font-medium transition-colors",
                    days === opt ? "bg-primary text-primary-foreground" : "text-muted-foreground hover:text-foreground",
                  )}>{opt}天</button>
                ))}
              </div>
              <Button variant="secondary" size="sm" onClick={() => syncMutation.mutate()} disabled={syncMutation.isPending}>
                <RefreshCw className={cn("size-3.5", syncMutation.isPending && "animate-spin")} aria-hidden />
                {syncMutation.isPending ? "同步中…" : "立即同步"}
              </Button>
              <Button variant="outline" size="sm" onClick={() => setConfigOpen(true)}>
                <Settings2 className="size-3.5" aria-hidden />
                连接设置
              </Button>
            </div>
          </div>
          <p className="flex items-center gap-2 rounded-lg border bg-muted/40 px-3 py-2 text-xs text-muted-foreground">
            <Info className="size-3.5 shrink-0" aria-hidden />
            <span>当前 Mi Health Pro 数据为穿戴设备只读遥测（不含 HRV），不会自动覆盖 Fit-Agent 个人画像或训练记录。</span>
          </p>
        </header>

        {dashboardQuery.isError && (
          <div role="alert" className="flex items-start gap-2 rounded-lg border border-destructive/30 bg-destructive/10 px-4 py-3 text-xs text-destructive">
            <AlertTriangle className="mt-0.5 size-4 shrink-0" aria-hidden />
            <div className="space-y-1">
              <p className="font-medium">健康数据加载失败</p>
              <p>{dashboardQuery.error.message}</p>
            </div>
          </div>
        )}
        {dashboard && dashboard.warnings.length > 0 && (
          <div role="status" className="flex items-start gap-2 rounded-lg border border-amber-500/30 bg-amber-500/10 px-4 py-3 text-xs text-amber-800 dark:text-amber-200">
            <AlertTriangle className="mt-0.5 size-4 shrink-0" aria-hidden />
            <ul className="space-y-0.5">
              {dashboard.warnings.map((w, i) => <li key={`${i}-${w}`}>{w}</li>)}
            </ul>
          </div>
        )}

        <section aria-label="核心健康指标" className="grid grid-cols-1 gap-4 sm:grid-cols-2 lg:grid-cols-3">
          {kpiCards.map(({ body: content, ...rest }) => <KpiCard key={rest.title} {...rest}>{content}</KpiCard>)}
        </section>

        <MetricTrendChart
          metric={trendMetric} onMetricChange={handleMetricChange} points={trendData.points} summary={trendData.summary}
          days={days} isLoading={trendsQuery.isLoading && trendData.points.length === 0} isFetching={trendsQuery.isFetching}
          error={trendsQuery.isError ? trendsQuery.error.message : null}
        />

        <Card>
          <CardHeader className="flex-row flex-wrap items-center justify-between gap-2 pb-4">
            <div className="space-y-1">
              <div className="flex items-center gap-2">
                <CardTitle>近期穿戴运动记录</CardTitle>
                <Badge variant="outline" className="text-[11px] font-normal">小米运动健康只读记录</Badge>
              </div>
              <CardDescription>独立于 Fit-Agent 力量训练记录，仅供恢复与体能参考。</CardDescription>
            </div>
          </CardHeader>
          <CardContent>
            {dashboardQuery.isLoading ? (
              <p className="py-6 text-center text-sm text-muted-foreground">加载运动记录…</p>
            ) : workoutItems.length === 0 ? (
              <div className="rounded-lg border border-dashed py-8 text-center text-sm text-muted-foreground">当前时间范围内暂无穿戴设备运动记录</div>
            ) : (
              <ul className="divide-y divide-border">
                {workoutItems.map((item, idx) => {
                  const id = pickStr(item, ["id", "workout_id"]) ?? `w-${idx}`;
                  const type = pickStr(item, ["sport_name", "sport_type", "type", "title"]) ?? "运动";
                  const startAt = pickStr(item, ["start_time", "started_at", "date"]);
                  const dMin = pickNum(item, ["duration_minutes"]);
                  const dSec = pickNum(item, ["duration_seconds", "duration"]);
                  const resolvedMin = dMin ?? (dSec !== null && dSec > 0 ? dSec / 60 : null);
                  const cal = pickNum(item, ["calories", "active_kcal", "kcal"]);
                  const dM = pickNum(item, ["distance_m", "distance_meters"]);
                  const dKm = pickNum(item, ["distance_km"]);
                  const avgHr = pickNum(item, ["avg_hr", "avg_heart_rate"]);
                  return (
                    <li key={id} className="flex flex-wrap items-center justify-between gap-3 py-3 text-sm first:pt-0 last:pb-0">
                      <div className="min-w-0 space-y-0.5">
                        <p className="font-medium text-foreground">{type}</p>
                        <p className="text-xs text-muted-foreground tabular-nums">{fmtTime(startAt) ?? "时间未知"}</p>
                      </div>
                      <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-xs text-muted-foreground tabular-nums">
                        <span>{fmtDur(resolvedMin)}</span>
                        {(dKm !== null || dM !== null) && <span>{fmtDist(dM, dKm)}</span>}
                        {cal !== null && <span className="inline-flex items-center gap-1"><Flame className="size-3" aria-hidden />{Math.round(cal)} kcal</span>}
                        {avgHr !== null && <span className="inline-flex items-center gap-1"><HeartPulse className="size-3" aria-hidden />{Math.round(avgHr)} bpm</span>}
                      </div>
                    </li>
                  );
                })}
              </ul>
            )}
          </CardContent>
        </Card>
      </div>
      {configOpen && <HealthConfigDialog onClose={() => setConfigOpen(false)} />}
    </div>
  );
}
