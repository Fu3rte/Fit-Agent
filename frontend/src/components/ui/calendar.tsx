import { useEffect, useRef } from "react";
import { DayPicker, getDefaultClassNames, type DayButton } from "react-day-picker";
import { zhCN } from "react-day-picker/locale";
import { Button, buttonVariants } from "@/components/ui/button";
import { cn } from "@/lib/utils";

function CalendarDayButton({ className, day, modifiers, ...props }: React.ComponentProps<typeof DayButton>) {
  const dc = getDefaultClassNames();
  const ref = useRef<HTMLButtonElement>(null);
  useEffect(() => { if (modifiers.focused) ref.current?.focus(); }, [modifiers.focused]);
  return (
    <Button ref={ref} variant="ghost" size="icon" data-day={day.date.toLocaleDateString()} data-selected-single={modifiers.selected} className={cn(
      "flex aspect-square size-auto w-full min-w-(--cell-size) flex-col gap-1 leading-none font-normal group-data-[focused=true]/day:relative group-data-[focused=true]/day:z-10 group-data-[focused=true]/day:border-ring group-data-[focused=true]/day:ring-[3px] group-data-[focused=true]/day:ring-ring/50 data-[selected-single=true]:bg-primary data-[selected-single=true]:text-primary-foreground dark:hover:text-accent-foreground [&>span]:text-xs [&>span]:opacity-70",
      dc.day, className,
    )} {...props} />
  );
}

function Calendar({ className, classNames, components, ...props }: React.ComponentProps<typeof DayPicker>) {
  const dc = getDefaultClassNames();
  const navBtn = "size-(--cell-size) p-0 select-none aria-disabled:opacity-50";
  return (
    <DayPicker showOutsideDays locale={zhCN} weekStartsOn={1} className={cn("group/calendar bg-transparent p-3 [--cell-size:--spacing(8)]", className)}
      classNames={{
        root: cn("w-fit", dc.root),
        months: cn("relative flex flex-col gap-4", dc.months),
        month: cn("flex w-full flex-col gap-4", dc.month),
        nav: cn("absolute inset-x-0 top-0 flex w-full items-center justify-between gap-1", dc.nav),
        button_previous: cn(buttonVariants({ variant: "ghost" }), navBtn, dc.button_previous),
        button_next: cn(buttonVariants({ variant: "ghost" }), navBtn, dc.button_next),
        month_caption: cn("flex h-(--cell-size) w-full items-center justify-center px-(--cell-size)", dc.month_caption),
        caption_label: cn("text-sm font-medium select-none", dc.caption_label),
        month_grid: cn("w-full border-collapse", dc.month_grid),
        weekdays: cn("flex", dc.weekdays),
        weekday: cn("flex-1 rounded-md text-[0.8rem] font-normal text-muted-foreground select-none", dc.weekday),
        week: cn("mt-2 flex w-full", dc.week),
        day: cn("group/day relative aspect-square h-full w-full p-0 text-center select-none", dc.day),
        today: cn("rounded-md bg-accent text-accent-foreground data-[selected=true]:rounded-none", dc.today),
        outside: cn("text-muted-foreground aria-selected:text-muted-foreground", dc.outside),
        disabled: cn("text-muted-foreground opacity-50", dc.disabled),
        hidden: cn("invisible", dc.hidden),
        ...classNames,
      }}
      components={{ DayButton: CalendarDayButton, ...components }} {...props}
    />
  );
}

export { Calendar };
