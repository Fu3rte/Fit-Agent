import { Badge } from "@/components/ui/badge";
import { Field, FieldTitle } from "@/components/ui/field";
import type { ProfileContentWire } from "@/lib/contract";

const TEXT_FIELDS = [
  ["goal", "训练目标"], ["experience", "训练经验"], ["environment", "训练环境"],
  ["availability", "可用时间与频率"], ["health_notes", "伤病与不适"], ["movement_restrictions", "动作限制"],
] as const;
const LIST_FIELDS = [
  ["unavailable_equipment", "不可用器械"], ["forbidden_exercise_ids", "禁用动作"],
] as const;

export default function ProfileFields({ content }: { content: ProfileContentWire }) {
  const numFields = [
    ["身高", `${content.height_cm} cm`],
    ["体重", `${content.body_weight_kg} kg`],
    ["体重测量日期", content.body_weight_measured_on ?? "未知"],
    ["性别", content.gender === "male" ? "男性" : content.gender === "female" ? "女性" : "未知"],
  ] as const;
  return (
    <div className="grid gap-x-6 gap-y-4 sm:grid-cols-2">
      {TEXT_FIELDS.map(([key, label]) => (
        <Field key={key} className="gap-2">
          <FieldTitle>{label}</FieldTitle>
          <p className="text-sm whitespace-pre-wrap">{content[key] ?? "未知"}</p>
        </Field>
      ))}
      {numFields.map(([label, value]) => (
        <Field key={label} className="gap-2">
          <FieldTitle>{label}</FieldTitle>
          <p className="text-sm">{value}</p>
        </Field>
      ))}
      {LIST_FIELDS.map(([key, label]) => {
        const items = content[key];
        return (
          <Field key={key} className="gap-2 sm:col-span-2">
            <FieldTitle>{label}</FieldTitle>
            {items === null ? <p className="text-sm">未知</p> : items.length === 0 ? <p className="text-sm">无</p> : (
              <div className="flex flex-wrap gap-2">
                {items.map((item) => <Badge key={item} variant="secondary">{item}</Badge>)}
              </div>
            )}
          </Field>
        );
      })}
    </div>
  );
}
