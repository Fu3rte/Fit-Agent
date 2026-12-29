import { useState } from "react";
import { ChevronDown, ChevronLeft, ChevronRight } from "lucide-react";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { cn } from "@/lib/utils";
import { monthParts } from "./workoutBrowse";

interface MonthPickerProps {
  value: string;
  min: string;
  max: string;
  onChange: (monthKey: string) => void;
}

const MONTHS = Array.from({ length: 12 }, (_, i) => i + 1);

export default function MonthPicker({ value, min, max, onChange }: MonthPickerProps) {
  const { year, month } = monthParts(value);
  const [open, setOpen] = useState(false);
  const [panelYear, setPanelYear] = useState(year);
  const minYear = Number(min.slice(0, 4));
  const maxYear = Number(max.slice(0, 4));

  return (
    <Popover
      open={open}
      onOpenChange={(next) => {
        setOpen(next);
        if (next) setPanelYear(year);
      }}
    >
      <PopoverTrigger
        id="calendarTitle"
        aria-label={`选择月份，当前显示 ${year} 年 ${month} 月`}
        className="group -ml-2 inline-flex items-center gap-1.5 whitespace-nowrap rounded-full py-1 pl-2 pr-2.5 text-[19px] font-semibold leading-tight tracking-tight text-foreground transition-colors hover:bg-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring data-[state=open]:bg-accent"
      >
        <span className="tabular-nums">{`${year} 年 ${month} 月`}</span>
        <ChevronDown
          aria-hidden
          className="size-3.5 text-muted-foreground transition-transform duration-150 group-data-[state=open]:rotate-180"
        />
      </PopoverTrigger>

      <PopoverContent className="w-[min(268px,calc(100vw-40px))] rounded-xl border border-border bg-popover p-4 text-popover-foreground shadow-md">
        <div className="flex items-center justify-between gap-2">
          <button
            type="button"
            aria-label="上一年"
            disabled={panelYear <= minYear}
            onClick={() => setPanelYear((y) => y - 1)}
            className="inline-flex size-9 items-center justify-center rounded-full text-muted-foreground transition-colors hover:bg-accent hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:cursor-default disabled:opacity-40"
          >
            <ChevronLeft aria-hidden className="size-4" />
          </button>

          <span className="text-[15px] font-semibold leading-tight tabular-nums">{panelYear}</span>

          <button
            type="button"
            aria-label="下一年"
            disabled={panelYear >= maxYear}
            onClick={() => setPanelYear((y) => y + 1)}
            className="inline-flex size-9 items-center justify-center rounded-full text-muted-foreground transition-colors hover:bg-accent hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:cursor-default disabled:opacity-40"
          >
            <ChevronRight aria-hidden className="size-4" />
          </button>
        </div>

        <div className="grid grid-cols-4 gap-1 pt-3" role="group" aria-label={`${panelYear} 年月份`}>
          {MONTHS.map((m) => {
            const key = `${String(panelYear).padStart(4, "0")}-${String(m).padStart(2, "0")}`;
            const disabled = key < min || key > max;
            const active = key === value;
            return (
              <button
                key={m}
                type="button"
                disabled={disabled}
                aria-pressed={active}
                onClick={() => {
                  onChange(key);
                  setOpen(false);
                }}
                className={cn(
                  "inline-flex h-10 items-center justify-center rounded-full text-[13.5px] transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring",
                  active
                    ? "bg-primary font-semibold text-primary-foreground"
                    : "text-foreground hover:bg-accent disabled:cursor-default disabled:text-muted-foreground/45 disabled:hover:bg-transparent",
                )}
              >
                {`${m} 月`}
              </button>
            );
          })}
        </div>
      </PopoverContent>
    </Popover>
  );
}
