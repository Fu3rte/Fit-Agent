import { Fragment } from "react";
import { useQuery } from "@tanstack/react-query";
import { Badge } from "@/components/ui/badge";
import { Card, CardContent, CardFooter, CardHeader } from "@/components/ui/card";
import { Separator } from "@/components/ui/separator";
import { getExerciseEquipment } from "@/lib/api";
import { WORKOUT_LOAD_CONVENTION_LABELS } from "@/lib/business";
import type { PlanContentWire, PlanExerciseWire } from "@/lib/contract";
import { EXERCISE_EQUIPMENT_QUERY_KEY } from "@/lib/query";

export function exerciseParameters(ex: PlanExerciseWire, equipment: Readonly<Record<string, string>>): string[] {
  const parts: string[] = [];
  const { sets, reps, duration_seconds: dur, weight_kg: wt, load_convention: lc, exercise_id: id } = ex;
  if (reps !== null) parts.push(sets === null ? `${reps}次` : `${sets}×${reps}`);
  if (dur !== null) parts.push(sets === null ? `${dur}s` : `${sets}×${dur}s`);
  if (reps === null && dur === null) parts.push(sets === null ? "自由安排" : `${sets}组`);
  if (id !== null && !Object.hasOwn(equipment, id)) throw new Error(`动作器械目录缺少 ${id}。`);
  const bodyWeight = id !== null && equipment[id] === "body weight";
  if (wt !== null && (!bodyWeight || lc === "added_weight" || lc === "assistance_weight")) {
    if (lc === null) throw new Error("计划动作缺少重量口径。");
    parts.push(`${wt}kg（${WORKOUT_LOAD_CONVENTION_LABELS[lc]}）`);
  }
  return parts;
}

export function PlanBoard({ content, equipment }: { content: PlanContentWire; equipment: Readonly<Record<string, string>> }) {
  return (
    <div className="flex min-w-0 flex-col gap-3 whitespace-normal wrap-anywhere">
      <div className="grid grid-cols-[repeat(auto-fit,minmax(min(100%,17rem),1fr))] gap-3">
        {content.days.map((day, index) => (
          <Card key={index} className="min-w-0">
            <CardHeader className="flex-row items-start justify-between gap-2 p-3">
              <span className="min-w-0 text-xs font-semibold">{`Day ${index + 1}${day.focus === null ? "" : ` · ${day.focus}`}`}</span>
              <Badge variant="secondary" className="px-1.5 py-0 text-[10px]">{day.kind === "training" ? "训练日" : "休息日"}</Badge>
            </CardHeader>
            {day.kind === "training" ? day.exercises.length > 0 && (
              <CardContent className="px-3 pb-3 pt-0">
                <ul className="flex flex-col gap-2">
                  {day.exercises.map((ex, at) => (
                    <li key={at} className="flex min-w-0 items-start justify-between gap-2 text-xs">
                      <div className="flex min-w-0 flex-1 flex-wrap items-center gap-1">
                        <span>{ex.name}</span>
                        {ex.exercise_id === null && (
                          <Badge variant="outline" className="max-w-full whitespace-normal px-1 py-0 text-[10px]">未在动作数据集内核实</Badge>
                        )}
                      </div>
                      <div className="flex min-w-0 flex-1 flex-wrap justify-end gap-x-1.5 gap-y-1 text-right tabular-nums">
                        {exerciseParameters(ex, equipment).map((part, pi) => (
                          <Fragment key={pi}>
                            {pi > 0 && <span aria-hidden>·</span>}
                            <span className={part === "自由安排" ? "text-muted-foreground" : undefined}>{part}</span>
                          </Fragment>
                        ))}
                      </div>
                    </li>
                  ))}
                </ul>
              </CardContent>
            ) : day.notes !== null && (
              <CardContent className="px-3 pb-3 pt-0">
                <p className="max-w-full whitespace-pre-wrap text-xs text-muted-foreground">{day.notes}</p>
              </CardContent>
            )}
            {day.kind === "training" && day.notes !== null && (
              <CardFooter className="mt-auto items-start gap-2 px-3 pb-3 pt-0">
                <Separator />
                <p className="max-w-full whitespace-pre-wrap text-xs text-muted-foreground">{day.notes}</p>
              </CardFooter>
            )}
          </Card>
        ))}
      </div>
      {content.notes !== null && (
        <div className="border-l-2 pl-3 text-xs text-muted-foreground"><p className="whitespace-pre-wrap">{content.notes}</p></div>
      )}
    </div>
  );
}

export default function PlanFields({ content }: { content: PlanContentWire }) {
  const equipment = useQuery({ queryKey: EXERCISE_EQUIPMENT_QUERY_KEY, queryFn: ({ signal }) => getExerciseEquipment(signal), retry: false });
  if (equipment.isError) throw equipment.error;
  if (equipment.data === undefined) return null;
  return <PlanBoard content={content} equipment={equipment.data} />;
}
