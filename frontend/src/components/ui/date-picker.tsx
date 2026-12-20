import { useState } from "react";
import { CalendarIcon } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Calendar } from "@/components/ui/calendar";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { cn, dateFromIso, isoFromDate } from "@/lib/utils";

function DatePicker({ value, onChange, label, emptyText, className }: {
  value: string; onChange: (iso: string) => void; label: string; emptyText?: string; className?: string;
}) {
  const [open, setOpen] = useState(false);
  const selected = value === "" ? undefined : dateFromIso(value);
  return (
    <Popover open={open} onOpenChange={setOpen}>
      <PopoverTrigger asChild>
        <Button variant="outline" aria-label={label} className={cn("w-44 justify-start gap-2 text-left font-normal tabular-nums", value === "" && "text-muted-foreground", className)}>
          <CalendarIcon className="text-muted-foreground" aria-hidden />
          {value === "" ? emptyText : value.replaceAll("-", "/")}
        </Button>
      </PopoverTrigger>
      <PopoverContent className="w-auto p-0">
        <Calendar mode="single" required={emptyText === undefined} selected={selected} defaultMonth={selected}
          onSelect={(next: Date | undefined) => { onChange(next === undefined ? "" : isoFromDate(next)); setOpen(false); }} />
      </PopoverContent>
    </Popover>
  );
}

export { DatePicker };
