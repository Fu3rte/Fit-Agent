import { ChevronLeft, ChevronRight } from "lucide-react";
import { cn } from "@/lib/utils";
import type { WorkoutRecordWire } from "@/lib/contract";
import MonthPicker from "./MonthPicker";
import { buildMonthGrid, monthParts, shiftMonth, weekdayCN } from "./workoutBrowse";

interface TrainingCalendarProps {
  monthKey: string;
  minMonth: string;
  maxMonth: string;
  onMonthChange: (monthKey: string) => void;
  byDate: Map<string, WorkoutRecordWire[]>;
  recordCount: number | null;
  fetching: boolean;
  selectedDate: string | null;
  onSelect: (date: string) => void;
}

const WEEKDAYS = ["一", "二", "三", "四", "五", "六", "日"] as const;

export default function TrainingCalendar({
  monthKey,
  minMonth,
  maxMonth,
  onMonthChange,
  byDate,
  recordCount,
  fetching,
  selectedDate,
  onSelect,
}: TrainingCalendarProps) {
  const { year, month } = monthParts(monthKey);
  const cells = buildMonthGrid(monthKey);
  const prevKey = shiftMonth(monthKey, -1);
  const nextKey = shiftMonth(monthKey, 1);

  return (
    <section
      aria-labelledby="calendarTitle"
      aria-busy={fetching}
      className="flex flex-col gap-6 rounded-xl border border-border bg-card px-3.5 pt-5 pb-4 text-card-foreground min-[720px]:px-5 min-[720px]:pt-6 min-[720px]:pb-5 min-[900px]:px-[22px] min-[900px]:pt-7 min-[900px]:pb-[22px]"
    >
      <header className="flex flex-wrap items-center justify-between gap-x-3 gap-y-1 border-b border-border px-1.5 pb-3">
        <div className="flex min-w-0 items-center gap-1.5">
          <MonthPicker value={monthKey} min={minMonth} max={maxMonth} onChange={onMonthChange} />
          <div className="flex items-center gap-1">
            <button
              type="button"
              aria-label="上一月"
              disabled={prevKey < minMonth}
              onClick={() => onMonthChange(prevKey)}
              className="relative inline-flex size-9 items-center justify-center rounded-full text-muted-foreground transition-colors after:absolute after:-inset-1 after:rounded-full hover:bg-accent hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:cursor-default disabled:opacity-40"
            >
              <ChevronLeft aria-hidden className="size-4" />
            </button>
            <button
              type="button"
              aria-label="下一月"
              disabled={nextKey > maxMonth}
              onClick={() => onMonthChange(nextKey)}
              className="relative inline-flex size-9 items-center justify-center rounded-full text-muted-foreground transition-colors after:absolute after:-inset-1 after:rounded-full hover:bg-accent hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:cursor-default disabled:opacity-40"
            >
              <ChevronRight aria-hidden className="size-4" />
            </button>
          </div>
        </div>
        {recordCount !== null && (
          <p className="ml-auto shrink-0 whitespace-nowrap text-[12.5px] leading-snug tabular-nums text-muted-foreground">
            {`${recordCount} 次训练`}
          </p>
        )}
      </header>

      <div className="grid grid-cols-7 pt-1" aria-hidden="true">
        {WEEKDAYS.map((w) => (
          <span key={w} className="text-center text-[11.5px] leading-relaxed text-muted-foreground">
            {w}
          </span>
        ))}
      </div>

      <div className="grid grid-cols-7" role="group" aria-label={`${year} 年 ${month} 月训练日历`}>
        {cells.map((date, idx) => {
          if (date === null) return <div key={`blank-${idx}`} className="flex min-h-11 items-center justify-center" />;
          const day = Number(date.slice(8, 10));
          const hasRecord = byDate.has(date);
          const pressed = selectedDate === date;
          return (
            <div key={date} className="flex min-h-11 items-center justify-center">
              {hasRecord ? (
                <button
                  type="button"
                  aria-pressed={pressed}
                  aria-label={`${month} 月 ${day} 日 ${weekdayCN(date)}，有训练记录`}
                  onClick={() => onSelect(date)}
                  className={cn(
                    "inline-flex size-11 max-w-full items-center justify-center rounded-full text-[14.5px] font-semibold tabular-nums transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 focus-visible:ring-offset-card",
                    pressed
                      ? "bg-primary text-primary-foreground"
                      : "bg-secondary text-foreground ring-1 ring-inset ring-border hover:bg-accent",
                  )}
                >
                  {day}
                </button>
              ) : (
                <span
                  aria-hidden="true"
                  className="inline-flex size-11 max-w-full items-center justify-center rounded-full text-[14.5px] font-normal tabular-nums text-muted-foreground"
                >
                  {day}
                </span>
              )}
            </div>
          );
        })}
      </div>
    </section>
  );
}
