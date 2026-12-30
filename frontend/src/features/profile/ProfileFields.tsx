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
    ["性别", content.gender === "male" ? "男性" : "女性"],
  ] as const;
  return (
    <div className="grid gap-x-6 gap-y-4 @sm:grid-cols-2">
      {TEXT_FIELDS.map(([key, label]) => (
        <Field key={key} className="gap-2">
          <FieldTitle>{label}</FieldTitle>
          <p className="text-sm whitespace-pre-wrap">{content[key]}</p>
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
