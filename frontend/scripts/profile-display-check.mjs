import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { loadSrc, makeProfile } from "./_harness.mjs";

const [{ default: ProfileFields }, { Field, FieldTitle }, { Badge }] = await loadSrc([
  "/src/features/profile/ProfileFields.tsx", "/src/components/ui/field.tsx", "/src/components/ui/badge.tsx",
]);

const flatten = (nodes) => nodes.flatMap((item) => (Array.isArray(item) ? flatten(item) : [item]));
const childNodes = (node) => flatten([node.props?.children]).filter((item) => item !== null && item !== undefined && item !== false && item !== "");
const textOf = (node) => (typeof node === "string" || typeof node === "number" ? String(node) : childNodes(node).map(textOf).join(""));
const fieldsOf = (content) =>
  childNodes(ProfileFields({ content })).filter((node) => node.type === Field).map((node) => ({ node, title: childNodes(node).find((item) => item.type === FieldTitle) }));
const fieldOf = (content, label) => {
  const found = fieldsOf(content).filter((item) => item.title !== undefined && textOf(item.title) === label);
  assert.equal(found.length, 1, `字段 ${label} 按标题节点唯一命中`);
  return found[0];
};
const valueNodes = (content, label) => {
  const { node, title } = fieldOf(content, label);
  return childNodes(node).filter((item) => item !== title);
};
const fieldValue = (content, label) => valueNodes(content, label).map(textOf).join("");
const badgeItems = (content, label) => {
  const value = valueNodes(content, label);
  assert.equal(value.length, 1, `${label} 的条目由单一节点承载`);
  return childNodes(value[0]).map((item) => {
    assert.equal(item.type, Badge, `${label} 的每个条目渲染为 Badge 节点`);
    return textOf(item);
  });
};

const LABELS = ["训练目标", "训练经验", "训练环境", "可用时间与频率", "伤病与不适", "动作限制", "身高", "体重", "体重测量日期", "性别", "不可用器械", "禁用动作"];
const content = makeProfile({
  experience: "力量训练新手", environment: "户外", availability: "每周三次",
  health_notes: "右肩旧伤", movement_restrictions: "避免过顶推举",
  unavailable_equipment: ["barbell"], forbidden_exercise_ids: ["0001"],
  height_cm: 175.5, body_weight_kg: 70.25, body_weight_measured_on: "2024-02-29",
});

assert.deepEqual(fieldsOf(content).map((item) => textOf(item.title)), LABELS, "画像字段集合与顺序固定为十二");
for (const [label, value] of [
  ["训练目标", "增肌"], ["训练经验", "力量训练新手"], ["训练环境", "户外"], ["可用时间与频率", "每周三次"],
  ["伤病与不适", "右肩旧伤"], ["动作限制", "避免过顶推举"], ["身高", "175.5 cm"], ["体重", "70.25 kg"], ["体重测量日期", "2024-02-29"], ["性别", "未知"],
])
  assert.equal(fieldValue(content, label), value, `${label} 未展示取值`);

assert.equal(fieldValue({ ...content, movement_restrictions: null }, "动作限制"), "未知");
assert.equal(fieldValue({ ...content, body_weight_measured_on: null }, "体重测量日期"), "未知");
assert.equal(fieldValue({ ...content, gender: "male" }, "性别"), "男性");
assert.equal(fieldValue({ ...content, gender: "female" }, "性别"), "女性");
assert.equal(fieldValue({ ...content, gender: null }, "性别"), "未知");
assert.equal(fieldValue({ ...content, unavailable_equipment: null }, "不可用器械"), "未知");
assert.equal(fieldValue({ ...content, unavailable_equipment: [] }, "不可用器械"), "无");
assert.deepEqual(badgeItems({ ...content, unavailable_equipment: ["barbell"] }, "不可用器械"), ["barbell"]);
assert.deepEqual(badgeItems({ ...content, unavailable_equipment: ["barbell", "dumbbell"] }, "不可用器械"), ["barbell", "dumbbell"]);
assert.equal(fieldValue({ ...content, unavailable_equipment: ["barbell", "dumbbell"] }, "不可用器械"), "barbelldumbbell");
assert.deepEqual(badgeItems({ ...content, unavailable_equipment: ["不可用器械", "barbell"] }, "不可用器械"), ["不可用器械", "barbell"]);

assert.equal(fieldValue({ ...content, forbidden_exercise_ids: null }, "禁用动作"), "未知");
assert.equal(fieldValue({ ...content, forbidden_exercise_ids: [] }, "禁用动作"), "无");
assert.deepEqual(badgeItems({ ...content, forbidden_exercise_ids: ["0001", "0002"] }, "禁用动作"), ["0001", "0002"]);
assert.deepEqual(badgeItems(content, "不可用器械"), ["barbell"]);
assert.deepEqual(badgeItems({ ...content, unavailable_equipment: ["dumbbell"] }, "不可用器械"), ["dumbbell"]);
assert.ok(renderToStaticMarkup(createElement(ProfileFields, { content })).length > 0, "真实组件完成 SSR 渲染");

const source = (p) => readFileSync(new URL(p, import.meta.url), "utf8");
for (const p of ["../src/features/profile/ProfilePage.tsx", "../src/features/chat/components/ChatTranscript.tsx"]) {
  const txt = source(p);
  assert.match(txt, /import ProfileFields from ["'][^"']*ProfileFields["']/);
  assert.match(txt, /<ProfileFields content=/);
}
console.log("PASS: 画像字段集合与顺序、不可用器械三种状态（null/空/非空）、禁用动作未退化、两处展示位点共用");
