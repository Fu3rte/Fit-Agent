import { Field, FieldTitle } from "@/components/ui/field";
import type { ProfileContentWire } from "@/lib/contract";

const TEXT_FIELDS = [
  ["goal", "训练目标"],
  ["experience", "训练经验"],
] as const;

export default function ProfileFields({ content }: { content: ProfileContentWire }) {
  const numFields = [
    ["身高", `${content.height_cm} cm`],
    ["体重", `${content.body_weight_kg} kg`],
    ["体重测量日期", content.body_weight_measured_on ?? "未知"],
    ["性别", content.gender === "male" ? "男性" : content.gender === "female" ? "女性" : "未知"],
  ] as const;
  return (
    <div className="grid gap-x-6 gap-y-4 @sm:grid-cols-2">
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
    </div>
  );
}
