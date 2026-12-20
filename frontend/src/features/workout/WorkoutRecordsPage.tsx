import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Button } from "@/components/ui/button";
import { DatePicker } from "@/components/ui/date-picker";
import { Field, FieldTitle } from "@/components/ui/field";
import { listWorkouts } from "@/lib/api";
import { WORKOUT_QUERY_KEY } from "@/lib/query";
import { cn } from "@/lib/utils";
import WorkoutRecordDetail from "./WorkoutRecordDetail";
import WorkoutRecordList from "./WorkoutRecordList";
import { isRejectedDateRange, resolveSelectedRecord } from "./workoutBrowse";

const PAGE_SIZE = 10;
interface RecordsFilter { date_from: string; date_to: string; page: number; }

export default function WorkoutRecordsPage() {
  const [filter, setFilter] = useState<RecordsFilter>({ date_from: "", date_to: "", page: 1 });
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [detailOpen, setDetailOpen] = useState(false);

  const query = { ...filter, page_size: PAGE_SIZE };
  const blocked = isRejectedDateRange(filter.date_from, filter.date_to);
  const records = useQuery({ queryKey: [...WORKOUT_QUERY_KEY, "list", query], queryFn: ({ signal }) => listWorkouts(query, signal), enabled: !blocked });
  const patch = (change: Partial<RecordsFilter>) => setFilter((c) => ({ ...c, ...change }));
  const list = records.data;
  const selected = list === undefined ? null : resolveSelectedRecord(list.items, selectedId);

  return (
    <div className="@container mx-auto flex h-full w-full max-w-4xl flex-col overflow-hidden">
      <header className="shrink-0 px-6 pt-8 pb-5">
        <h1 className="font-display text-3xl leading-none font-light tracking-tight">训练记录</h1>
        <div className="mt-4 flex flex-wrap items-end gap-x-4 gap-y-3">
          {([["date_from", "起始日期"], ["date_to", "结束日期"]] as const).map(([key, label]) => (
            <Field key={key} className="w-auto gap-1.5">
              <FieldTitle className="text-xs text-muted-foreground">{label}</FieldTitle>
              <DatePicker label={label} emptyText="不限" value={filter[key]} className="h-9 w-32 px-3" onChange={(date) => patch({ [key]: date, page: 1 })} />
            </Field>
          ))}
          <Button type="button" variant="ghost" size="sm" className="h-9 px-3"
            disabled={filter.date_from === "" && filter.date_to === ""} onClick={() => patch({ date_from: "", date_to: "", page: 1 })}>
            清空筛选
          </Button>
        </div>
        {blocked && <p role="alert" className="mt-3 text-sm text-destructive">起始日期晚于结束日期。</p>}
      </header>
      {!blocked && (
        <div className="flex min-h-0 flex-1 flex-col @3xl:flex-row">
          <WorkoutRecordList
            list={list} error={records.isError ? records.error.message : null} fetching={records.isFetching} selectedId={selected?.id ?? null}
            className={cn("h-full w-full min-w-0 @3xl:w-80 @3xl:shrink-0 @3xl:border-r @3xl:border-border @4xl:w-96", detailOpen ? "hidden @3xl:flex" : "flex")}
            onSelect={(id) => { setSelectedId(id); setDetailOpen(true); }} onPageChange={(page) => patch({ page })}
          />
          <WorkoutRecordDetail record={selected} fetching={records.isFetching} className={cn("h-full min-w-0 flex-1", detailOpen ? "flex" : "hidden @3xl:flex")} onBack={() => setDetailOpen(false)} />
        </div>
      )}
    </div>
  );
}
