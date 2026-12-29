import { cn } from "@/lib/utils";
import type { WorkoutRecordWire } from "@/lib/contract";
import { describeDayRecords, formatDayLabel } from "./workoutBrowse";
import WorkoutFields from "./WorkoutFields";

interface WorkoutRecordDetailProps {
  date: string | null;
  records: readonly WorkoutRecordWire[];
  fetching: boolean;
  error?: string | null;
  emptyText?: string;
}

export default function WorkoutRecordDetail({
  date,
  records,
  fetching,
  error = null,
  emptyText,
}: WorkoutRecordDetailProps) {
  const hasRecords = date !== null && records.length > 0;

  return (
    <section
      aria-labelledby={hasRecords ? "dayTitle" : undefined}
      aria-label={hasRecords ? undefined : "训练记录详情"}
      aria-busy={fetching}
      className="flex flex-col gap-6 self-start rounded-xl border border-border bg-card p-5 text-card-foreground min-[720px]:p-6 min-[900px]:p-7"
    >
      {error !== null ? (
        <p role="alert" className="text-sm leading-relaxed text-destructive">
          {error}
        </p>
      ) : hasRecords ? (
        <>
          <header className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-1 border-b border-border pb-3">
            <h2 id="dayTitle" className="text-[19px] font-semibold leading-snug tracking-tight tabular-nums">
              {formatDayLabel(date)}
            </h2>
            <p className="shrink-0 text-[12.5px] leading-normal tabular-nums text-muted-foreground">
              {describeDayRecords(date, records)}
            </p>
          </header>

          <div className="flex flex-col gap-6">
            {records.map((record, idx) => (
              <div
                key={record.id}
                className={cn("flex flex-col gap-3", idx > 0 && "border-t border-border pt-6")}
              >
                {records.length > 1 && (
                  <p className="text-xs font-medium tabular-nums text-muted-foreground">
                    {`第 ${idx + 1} 条记录`}
                  </p>
                )}
                <WorkoutFields content={record.content} />
              </div>
            ))}
          </div>
        </>
      ) : emptyText !== undefined ? (
        <p className="text-[13.5px] leading-relaxed text-muted-foreground">{emptyText}</p>
      ) : (
        <div className="space-y-4 animate-pulse motion-reduce:animate-none" aria-hidden>
          <div className="flex items-baseline justify-between border-b border-border pb-3">
            <span className="h-6 w-28 rounded bg-muted" />
            <span className="h-4 w-32 rounded bg-muted" />
          </div>
          <div className="h-28 rounded-lg bg-muted" />
          <div className="h-20 rounded-lg bg-muted" />
        </div>
      )}
    </section>
  );
}
