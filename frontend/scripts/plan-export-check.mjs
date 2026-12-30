import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { createServer } from "vite";

const catalog = JSON.parse(readFileSync(new URL("../../backend/dataset/actions.agent.json", import.meta.url), "utf8"));
const equipment = Object.fromEntries(catalog.map((exercise) => [exercise.id, exercise.equipment]));
const bodyWeight = catalog.find((exercise) => exercise.equipment === "body weight");
const dumbbell = catalog.find((exercise) => exercise.equipment === "dumbbell" && exercise.load_convention === "per_implement");
assert.ok(bodyWeight && dumbbell);

const server = await createServer({ appType: "custom", logLevel: "silent", server: { middlewareMode: true } });
const {
  buildPlanExportFilename,
  exportPlanContent,
  sanitizeFilenamePart,
  serializePlanHtml,
  serializePlanJson,
  serializePlanMarkdown,
} = await server.ssrLoadModule("/src/features/plans/planExport.ts");
const { parsePlanContent } = await server.ssrLoadModule("/src/lib/business.ts");
const { formatTimestamp } = await server.ssrLoadModule("/src/lib/utils.ts");
await server.close();

const PLAN_ID = "12345678-1111-4111-8111-111111111111";
const CREATED_AT = Date.UTC(2026, 4, 2, 12, 0, 0);
const EXPECTED_DATE = formatTimestamp(CREATED_AT).slice(0, 10);

const makeExercise = (record, values = {}) => ({
  exercise_id: record.id,
  name: record.name,
  sets: 4,
  reps: 8,
  duration_seconds: null,
  weight_kg: null,
  load_convention: record.load_convention,
  rest_seconds: null,
  ...values,
});

const fullPlan = parsePlanContent({
  repeat: true,
  days: [
    {
      kind: "training",
      focus: "上肢推",
      exercises: [
        makeExercise(dumbbell, { weight_kg: 12.5, rest_seconds: 0 }),
        makeExercise(bodyWeight, { weight_kg: 10, load_convention: "per_implement", rest_seconds: 90.5 }),
        makeExercise(bodyWeight, { weight_kg: 15, load_convention: "added_weight", rest_seconds: 120 }),
        makeExercise(dumbbell, { exercise_id: null, name: "自拟动作", weight_kg: 5.5, rest_seconds: null }),
      ],
      notes: "训练说明\n保持规范",
    },
    {
      kind: "rest",
      focus: null,
      exercises: [],
      notes: "主动恢复",
    },
  ],
  notes: "整体备注内容",
  suggested_fields: ["/repeat", "/days/0/focus", "/days/0/exercises/0/rest_seconds"],
});

// 1. JSON exact PlanContent shape & round-trip (no wrapper envelope)
const jsonText = serializePlanJson(fullPlan);
const parsedJson = JSON.parse(jsonText);
assert.deepEqual(Object.keys(parsedJson).sort(), ["days", "notes", "repeat", "suggested_fields"]);
assert.deepEqual(parsePlanContent(parsedJson), fullPlan);
assert.equal("id" in parsedJson, false);
assert.equal("created_at" in parsedJson, false);
assert.equal("is_current" in parsedJson, false);
const jsonExport = exportPlanContent("json", { planId: PLAN_ID, createdAt: CREATED_AT, content: fullPlan });
assert.equal(jsonExport.data, jsonText);
assert.equal(jsonExport.filename, `训练计划-${EXPECTED_DATE}-12345678.json`);

// 2. HTML XSS escaping, CSP, zero JS, light-mode static markup & full fields
const xssPayload = `<script>alert(1)</script>"><img src=x onerror=x>&'quoted'`;
const xssPlan = parsePlanContent({
  repeat: false,
  days: [
    {
      kind: "training",
      focus: xssPayload,
      exercises: [
        makeExercise(dumbbell, { exercise_id: null, name: xssPayload, rest_seconds: 0 }),
      ],
      notes: xssPayload,
    },
  ],
  notes: xssPayload,
  suggested_fields: [`/days/0/notes/${xssPayload}`],
});
const html = serializePlanHtml(xssPlan, equipment);
assert.ok(html.includes('<meta name="color-scheme" content="light">'));
assert.ok(html.includes('<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; style-src \'unsafe-inline\'">'));
assert.ok(!/<script\b/i.test(html), "HTML must not contain script tags");
assert.ok(!/<img\b/i.test(html), "HTML must escape injected img tags");
assert.ok(!html.includes(xssPayload), "HTML must not contain raw XSS payload");
assert.ok(html.includes("&lt;script&gt;alert(1)&lt;/script&gt;&quot;&gt;&lt;img src=x onerror=x&gt;&amp;&#39;quoted&#39;"));
assert.ok(html.includes("循环：否"));
assert.ok(html.includes("未在动作数据集内核实"));
assert.ok(html.includes("0s"));
assert.ok(!html.includes("http://") && !html.includes("https://"), "HTML must have no external URLs");

// 3. Markdown escaping & structural fields (repeat, rest_seconds including 0, notes; no suggested_fields)
const md = serializePlanMarkdown(fullPlan, equipment);
assert.ok(md.includes("循环：是"));
assert.ok(md.includes("| 0s |"));
assert.ok(md.includes("| 90.5s |"));
assert.ok(md.includes("| 120s |"));
assert.ok(md.includes("| — |"));
assert.ok(md.includes("12.5kg（单只器械重量）"));
assert.ok(!md.includes("10kg（单只器械重量）"), "普通自重动作重量应隐藏");
assert.ok(md.includes("15kg（外加负重（不含体重））"), "自重外加负重应保留");
assert.ok(md.includes("未在动作数据集内核实"));
assert.ok(md.includes("训练说明\n保持规范"));
assert.ok(md.includes("主动恢复"));
assert.ok(md.includes("整体备注内容"));
assert.ok(!md.includes("建议字段"));
for (const suggested_fields of [[], ["/notes"], ["/repeat", "/days/0/exercises/0/sets"], ["/days/0/`x`", "/notes\n- 注入"]]) {
  assert.equal(serializePlanMarkdown({ ...fullPlan, suggested_fields }, equipment), md);
}

const mdSpecial = serializePlanMarkdown(
  parsePlanContent({
    repeat: null,
    days: [
      {
        kind: "training",
        focus: "推|拉",
        exercises: [makeExercise(dumbbell, { exercise_id: null, name: "A|B<script>[x](y)`z`" })],
        notes: null,
      },
    ],
    notes: null,
    suggested_fields: [],
  }),
  equipment,
);
assert.ok(mdSpecial.includes("循环：未指定"));
assert.ok(mdSpecial.includes("推\\|拉"));
assert.ok(mdSpecial.includes("A\\|B\\<script\\>\\[x\\](y)\\`z\\`"));
assert.ok(!mdSpecial.includes("建议字段"));
assert.ok(!mdSpecial.includes("整体说明"));

// 4. HTML bodyweight rule matches PlanBoard & missing equipment throws
const fullHtml = serializePlanHtml(fullPlan, equipment);
for (const suggested_fields of [[], ["/notes"], ["/repeat", "/days/0/exercises/0/sets"], [`/days/0/notes/${xssPayload}`]]) {
  assert.equal(serializePlanHtml({ ...fullPlan, suggested_fields }, equipment), fullHtml);
}
assert.ok(!fullHtml.includes("建议字段"));
assert.ok(fullHtml.includes("12.5kg（单只器械重量）"));
assert.ok(!fullHtml.includes("10kg（单只器械重量）"));
assert.ok(fullHtml.includes("15kg（外加负重（不含体重））"));
assert.ok(fullHtml.includes("休息日"));
assert.throws(() => serializePlanMarkdown(fullPlan, {}), /目录缺少/);
assert.throws(() => serializePlanHtml(fullPlan, {}), /目录缺少/);
assert.throws(() => exportPlanContent("md", { planId: PLAN_ID, content: fullPlan }), /尚未加载/);
assert.throws(() => exportPlanContent("html", { planId: PLAN_ID, content: fullPlan }), /尚未加载/);

// 5. Filename format with/without created_at and Windows illegal char sanitization
assert.equal(buildPlanExportFilename(PLAN_ID, CREATED_AT, "md"), `训练计划-${EXPECTED_DATE}-12345678.md`);
assert.equal(buildPlanExportFilename(PLAN_ID, CREATED_AT, "html"), `训练计划-${EXPECTED_DATE}-12345678.html`);
assert.equal(buildPlanExportFilename(PLAN_ID, null, "json"), "训练计划-12345678.json");
assert.equal(buildPlanExportFilename(PLAN_ID, undefined, "md"), "训练计划-12345678.md");
assert.equal(buildPlanExportFilename("a\\b:c*d?e\"f<g>h|i", null, "html"), "训练计划-abcd.html");
assert.equal(sanitizeFilenamePart("a/\\:*?\"<>|\x00\x1f. "), "a");
assert.equal(buildPlanExportFilename(":::???", null, "json"), "训练计划-plan.json");

console.log("PASS: 计划导出 JSON 契约、HTML 转义/CSP/零脚本、Markdown 转义与完整字段、自重规则、缺目录抛错与文件名净化");
