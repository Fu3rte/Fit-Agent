import type { WorkoutContentWire, WorkoutRecordWire } from "@/lib/contract";

const WEEKDAYS = ["周日", "周一", "周二", "周三", "周四", "周五", "周六"] as const;

export const isRejectedDateRange = (dateFrom: string, dateTo: string): boolean =>
  dateFrom !== "" && dateTo !== "" && dateFrom > dateTo;

export const resolveSelectedRecord = (items: readonly WorkoutRecordWire[], selectedId: string | null): WorkoutRecordWire | null =>
  items.find((item) => item.id === selectedId) ?? items[0] ?? null;

export function describeWorkoutContent(content: WorkoutContentWire): string {
  const unknown = content.exercises.filter((e) => e.sets.length === 0).length;
  const known = content.exercises.flatMap((e) => e.sets).length;
  const parts = [`${content.exercises.length} 个动作`];
  if (unknown === 0) parts.push(`${known} 组`);
  else if (known === 0) parts.push("组数未知");
  else parts.push(`已知 ${known} 组`, `${unknown} 个动作组数未知`);
  return parts.join(" · ");
}

const pad2 = (n: number): string => String(n).padStart(2, "0");

export function monthParts(monthKey: string): { year: number; month: number } {
  return {
    year: Number(monthKey.slice(0, 4)),
    month: Number(monthKey.slice(5, 7)),
  };
}

export function currentMonthKey(now: Date = new Date()): string {
  return `${now.getFullYear()}-${pad2(now.getMonth() + 1)}`;
}

export function shiftMonth(monthKey: string, delta: number): string {
  const { year, month } = monthParts(monthKey);
  const total = year * 12 + (month - 1) + delta;
  const y = Math.floor(total / 12);
  const m = ((total % 12) + 12) % 12 + 1;
  return `${String(y).padStart(4, "0")}-${pad2(m)}`;
}

export function monthDateRange(monthKey: string): { date_from: string; date_to: string } {
  const { year, month } = monthParts(monthKey);
  const daysInMonth = new Date(year, month, 0).getDate();
  const prefix = `${String(year).padStart(4, "0")}-${pad2(month)}`;
  return { date_from: `${prefix}-01`, date_to: `${prefix}-${pad2(daysInMonth)}` };
}

/** 周一为一周起点，前导空白用 null 占位 */
export function buildMonthGrid(monthKey: string): Array<string | null> {
  const { year, month } = monthParts(monthKey);
  const daysInMonth = new Date(year, month, 0).getDate();
  const blanks = (new Date(year, month - 1, 1).getDay() + 6) % 7;
  const prefix = `${String(year).padStart(4, "0")}-${pad2(month)}`;
  const cells: Array<string | null> = Array.from({ length: blanks }, () => null);
  for (let day = 1; day <= daysInMonth; day += 1) cells.push(`${prefix}-${pad2(day)}`);
  return cells;
}

export function computeMonthBounds(
  earliestDate: string | null,
  latestDate: string | null,
  nowKey: string = currentMonthKey(),
): { min: string; max: string; initial: string } {
  const first = earliestDate?.slice(0, 7) ?? null;
  const last = latestDate?.slice(0, 7) ?? null;
  const max = last !== null && last > nowKey ? last : nowKey;
  const min = first !== null && first < max ? first : max;
  return { min, max, initial: last ?? max };
}

export function clampMonth(monthKey: string, min: string, max: string): string {
  if (monthKey < min) return min;
  if (monthKey > max) return max;
  return monthKey;
}

export function groupRecordsByDate(items: readonly WorkoutRecordWire[]): Map<string, WorkoutRecordWire[]> {
  const grouped = new Map<string, WorkoutRecordWire[]>();
  for (const item of items) {
    const list = grouped.get(item.performed_on);
    if (list) list.push(item);
    else grouped.set(item.performed_on, [item]);
  }
  return grouped;
}

export function latestDateInMonth(items: readonly WorkoutRecordWire[], monthKey: string): string | null {
  let latest: string | null = null;
  for (const item of items) {
    if (!item.performed_on.startsWith(`${monthKey}-`)) continue;
    if (latest === null || item.performed_on > latest) latest = item.performed_on;
  }
  return latest;
}

export function resolveSelectedDate(
  items: readonly WorkoutRecordWire[],
  selectedDate: string | null,
  monthKey: string,
): string | null {
  if (
    selectedDate !== null &&
    selectedDate.startsWith(`${monthKey}-`) &&
    items.some((item) => item.performed_on === selectedDate)
  ) {
    return selectedDate;
  }
  return latestDateInMonth(items, monthKey);
}

export function formatDayLabel(date: string): string {
  return `${Number(date.slice(5, 7))} 月 ${Number(date.slice(8, 10))} 日`;
}

export function weekdayCN(date: string): string {
  return WEEKDAYS[new Date(`${date}T00:00:00`).getDay()];
}

export function describeDayRecords(date: string, records: readonly WorkoutRecordWire[]): string {
  const combined = describeWorkoutContent({
    exercises: records.flatMap((record) => record.content.exercises),
    notes: null,
  });
  const head = records.length > 1 ? `${weekdayCN(date)} · ${records.length} 条记录` : weekdayCN(date);
  return `${head} · ${combined}`;
}
