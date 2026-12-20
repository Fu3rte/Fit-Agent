import type { WorkoutContentWire, WorkoutRecordWire } from "@/lib/contract";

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
