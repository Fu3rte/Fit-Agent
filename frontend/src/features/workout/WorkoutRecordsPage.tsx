import { useMemo, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { listWorkouts } from "@/lib/api";
import type { WorkoutRecordWire } from "@/lib/contract";
import { WORKOUT_QUERY_KEY } from "@/lib/query";
import TrainingCalendar from "./TrainingCalendar";
import WorkoutRecordDetail from "./WorkoutRecordDetail";
import {
  clampMonth,
  computeMonthBounds,
  currentMonthKey,
  groupRecordsByDate,
  monthDateRange,
  monthParts,
  resolveSelectedDate,
} from "./workoutBrowse";

const MONTH_PAGE_SIZE = 100;
const EMPTY_MSG = "还没有训练记录。";

async function fetchWorkoutBounds(signal?: AbortSignal) {
  const latest = await listWorkouts({ page: 1, page_size: 1 }, signal);
  if (latest.total === 0) {
    return { total: 0, earliestDate: null as string | null, latestDate: null as string | null };
  }
  const latestDate = latest.items[0]?.performed_on ?? null;
  if (latest.total === 1) {
    return { total: 1, earliestDate: latestDate, latestDate };
  }
  const earliest = await listWorkouts({ page: latest.total, page_size: 1 }, signal);
  return {
    total: latest.total,
    earliestDate: earliest.items[0]?.performed_on ?? latestDate,
    latestDate,
  };
}

async function fetchMonthWorkouts(monthKey: string, signal?: AbortSignal): Promise<WorkoutRecordWire[]> {
  const range = monthDateRange(monthKey);
  const first = await listWorkouts({ ...range, page: 1, page_size: MONTH_PAGE_SIZE }, signal);
  const items = [...first.items];
  for (let page = 2; items.length < first.total && first.page_size > 0; page += 1) {
    const next = await listWorkouts({ ...range, page, page_size: MONTH_PAGE_SIZE }, signal);
    if (next.items.length === 0) break;
    items.push(...next.items);
  }
  return items;
}

const PageSkeleton = () => (
  <div
    aria-hidden
    className="grid grid-cols-1 items-start gap-4 @min-[840px]:min-h-0 @min-[840px]:flex-1 @min-[840px]:grid-cols-[minmax(0,1fr)_minmax(0,1.12fr)] @min-[840px]:grid-rows-[minmax(0,1fr)] @min-[840px]:items-stretch @min-[840px]:gap-5"
  >
    <div className="h-[396px] animate-pulse rounded-xl border border-border bg-card motion-reduce:animate-none" />
    <div className="h-[260px] animate-pulse rounded-xl border border-border bg-card motion-reduce:animate-none" />
  </div>
);

export default function WorkoutRecordsPage() {
  const [viewMonth, setViewMonth] = useState<string | null>(null);
  const [selectedDate, setSelectedDate] = useState<string | null>(null);

  const boundsQuery = useQuery({
    queryKey: [...WORKOUT_QUERY_KEY, "bounds"],
    queryFn: ({ signal }) => fetchWorkoutBounds(signal),
  });

  const bounds = useMemo(() => {
    if (boundsQuery.data === undefined || boundsQuery.data.total === 0) return null;
    return computeMonthBounds(boundsQuery.data.earliestDate, boundsQuery.data.latestDate, currentMonthKey());
  }, [boundsQuery.data]);

  const activeMonth = bounds === null ? null : clampMonth(viewMonth ?? bounds.initial, bounds.min, bounds.max);

  const monthQuery = useQuery({
    queryKey: [...WORKOUT_QUERY_KEY, "month", activeMonth],
    queryFn: ({ signal }) => fetchMonthWorkouts(activeMonth!, signal),
    enabled: activeMonth !== null,
  });

  const monthItems = monthQuery.data ?? [];
  const byDate = useMemo(() => groupRecordsByDate(monthItems), [monthItems]);
  const activeDate =
    activeMonth === null || monthQuery.data === undefined
      ? null
      : resolveSelectedDate(monthItems, selectedDate, activeMonth);
  const dayRecords = activeDate === null ? [] : byDate.get(activeDate) ?? [];

  const handleMonthChange = (nextMonth: string) => {
    setViewMonth(nextMonth);
    setSelectedDate(null);
  };

  return (
    <div className="@container h-full min-h-0">
      <div className="h-full overflow-y-auto overflow-x-hidden @min-[840px]:overflow-hidden">
        <div className="mx-auto flex w-full max-w-[960px] flex-col gap-6 px-4 pt-6 pb-10 min-[960px]:px-7 min-[960px]:pt-10 min-[960px]:pb-8 @min-[840px]:h-full">
          {boundsQuery.isError ? (
            <div role="alert" className="rounded-xl border border-border bg-card px-6 py-8 text-sm text-destructive">
              {boundsQuery.error.message}
            </div>
          ) : boundsQuery.data === undefined ? (
            <PageSkeleton />
          ) : bounds === null || activeMonth === null ? (
            <div className="rounded-xl border border-border bg-card px-6 py-10">
              <p className="text-[14.5px] leading-relaxed text-muted-foreground">{EMPTY_MSG}</p>
            </div>
          ) : (
            <div className="grid grid-cols-1 items-start gap-4 @min-[840px]:min-h-0 @min-[840px]:flex-1 @min-[840px]:grid-cols-[minmax(0,1fr)_minmax(0,1.12fr)] @min-[840px]:grid-rows-[minmax(0,1fr)] @min-[840px]:items-stretch @min-[840px]:gap-5">
              <div className="@min-[840px]:min-h-0 @min-[840px]:overflow-y-auto @min-[840px]:overflow-x-hidden">
                <TrainingCalendar
                  monthKey={activeMonth}
                  minMonth={bounds.min}
                  maxMonth={bounds.max}
                  onMonthChange={handleMonthChange}
                  byDate={byDate}
                  recordCount={monthQuery.data === undefined ? null : monthItems.length}
                  fetching={monthQuery.isFetching}
                  selectedDate={activeDate}
                  onSelect={setSelectedDate}
                />
              </div>
              <div className="@min-[840px]:min-h-0 @min-[840px]:overflow-y-auto @min-[840px]:overflow-x-hidden">
                <WorkoutRecordDetail
                  key={activeDate ?? `${activeMonth}-empty`}
                  date={activeDate}
                  records={dayRecords}
                  fetching={monthQuery.isFetching}
                  error={monthQuery.isError ? monthQuery.error.message : null}
                  emptyText={
                    monthQuery.data !== undefined && activeDate === null
                      ? `${monthParts(activeMonth).year} 年 ${monthParts(activeMonth).month} 月还没有训练记录。`
                      : undefined
                  }
                />
              </div>
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
