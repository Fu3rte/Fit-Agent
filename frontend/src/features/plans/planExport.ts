import { exerciseParameters } from "@/features/plans/PlanFields";
import type { PlanContentWire } from "@/lib/contract";
import { formatTimestamp } from "@/lib/utils";

export type PlanExportFormat = "json" | "md" | "html";

const PLAN_EXPORT_MIME: Record<PlanExportFormat, string> = {
  json: "application/json;charset=utf-8",
  md: "text/markdown;charset=utf-8",
  html: "text/html;charset=utf-8",
};

const HTML_ESCAPE_MAP: Readonly<Record<string, string>> = {
  "&": "&amp;",
  "<": "&lt;",
  ">": "&gt;",
  '"': "&quot;",
  "'": "&#39;",
};

const WINDOWS_INVALID_FILE_CHARS = /[\\/:*?"<>|\u0000-\u001f]/g;
const MARKDOWN_ESCAPE_CHARS = /[\\`*_{}[\]<>|#~]/g;
const UNVERIFIED_LABEL = "未在动作数据集内核实";
const HTML_CSP = "default-src 'none'; style-src 'unsafe-inline'";

const repeatLabel = (repeat: boolean | null): string =>
  repeat === true ? "是" : repeat === false ? "否" : "未指定";

const dayKindLabel = (kind: PlanContentWire["days"][number]["kind"]): string =>
  kind === "training" ? "训练日" : "休息日";

const restLabel = (restSeconds: number | null): string | null =>
  restSeconds === null ? null : `${restSeconds}s`;

export function escapeHtml(value: string): string {
  return value.replace(/[&<>"']/g, (ch) => HTML_ESCAPE_MAP[ch]);
}

function escapeMarkdownText(value: string): string {
  return value.replace(/\r\n?/g, "\n").replace(MARKDOWN_ESCAPE_CHARS, (ch) => `\\${ch}`);
}

function escapeMarkdownInlineCode(value: string): string {
  const normalized = value.replace(/\r?\n/g, " ");
  let maxTicks = 0;
  for (const match of normalized.matchAll(/`+/g)) {
    if (match[0].length > maxTicks) maxTicks = match[0].length;
  }
  const fence = "`".repeat(maxTicks + 1);
  const pad = normalized.startsWith("`") || normalized.endsWith("`") ? " " : "";
  return `${fence}${pad}${normalized}${pad}${fence}`;
}

export function sanitizeFilenamePart(value: string): string {
  return value.replace(WINDOWS_INVALID_FILE_CHARS, "").trim().replace(/[. ]+$/g, "");
}

export function buildPlanExportFilename(
  planId: string,
  createdAt: number | null | undefined,
  format: PlanExportFormat,
): string {
  const idPart = sanitizeFilenamePart(planId.slice(0, 8)) || "plan";
  const datePart =
    createdAt !== null && createdAt !== undefined && Number.isFinite(createdAt)
      ? sanitizeFilenamePart(formatTimestamp(createdAt).slice(0, 10))
      : "";
  return datePart ? `训练计划-${datePart}-${idPart}.${format}` : `训练计划-${idPart}.${format}`;
}

export function serializePlanJson(content: PlanContentWire): string {
  return JSON.stringify(content, null, 2);
}

export function serializePlanMarkdown(
  content: PlanContentWire,
  equipment: Readonly<Record<string, string>>,
): string {
  const lines: string[] = ["# 训练计划", "", `- 循环：${repeatLabel(content.repeat)}`];

  content.days.forEach((day, index) => {
    const title = `Day ${index + 1}${day.focus === null ? "" : ` · ${escapeMarkdownText(day.focus)}`}`;
    lines.push("", `## ${title}（${dayKindLabel(day.kind)}）`);

    if (day.kind === "training" && day.exercises.length > 0) {
      lines.push("", "| 动作 | 参数 | 组间休息 |", "| --- | --- | --- |");
      for (const ex of day.exercises) {
        const name = `${escapeMarkdownText(ex.name)}${ex.exercise_id === null ? `（${UNVERIFIED_LABEL}）` : ""}`;
        const params = exerciseParameters(ex, equipment).map(escapeMarkdownText).join(" · ");
        const rest = restLabel(ex.rest_seconds) ?? "—";
        lines.push(`| ${name} | ${params} | ${rest} |`);
      }
    }

    if (day.notes !== null) {
      lines.push("", escapeMarkdownText(day.notes));
    }
  });

  if (content.notes !== null) {
    lines.push("", "## 整体说明", "", escapeMarkdownText(content.notes));
  }

  lines.push("", "## 建议字段", "");
  if (content.suggested_fields.length === 0) {
    lines.push("- 无");
  } else {
    for (const field of content.suggested_fields) {
      lines.push(`- ${escapeMarkdownInlineCode(field)}`);
    }
  }

  return `${lines.join("\n")}\n`;
}

const HTML_STYLES = `
:root { color-scheme: light; }
* { box-sizing: border-box; }
body {
  margin: 0;
  padding: 24px;
  background: #f7f7f7;
  color: #1f1e1d;
  font-family: system-ui, -apple-system, "PingFang SC", "Microsoft YaHei", "Noto Sans SC", sans-serif;
  line-height: 1.5;
}
main { max-width: 960px; margin: 0 auto; display: flex; flex-direction: column; gap: 16px; }
h1 { margin: 0; font-size: 24px; font-weight: 600; }
h2 { margin: 0 0 8px; font-size: 16px; font-weight: 600; }
.meta { margin: 0; font-size: 14px; color: #5c5a57; }
.grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(280px, 1fr)); gap: 12px; }
.card { background: #ffffff; border: 1px solid #e5e4e2; border-radius: 10px; padding: 14px; }
.day-head { display: flex; align-items: flex-start; justify-content: space-between; gap: 8px; margin-bottom: 10px; }
.day-title { font-size: 14px; font-weight: 600; overflow-wrap: anywhere; }
.badge { flex-shrink: 0; font-size: 11px; padding: 1px 6px; border-radius: 6px; background: #f2f1ef; color: #1f1e1d; }
.badge-outline { display: inline-block; margin-left: 6px; font-size: 11px; padding: 0 5px; border: 1px solid #d7d5d1; border-radius: 4px; background: transparent; color: #5c5a57; }
table { width: 100%; border-collapse: collapse; font-size: 13px; }
th, td { padding: 6px 8px; border-top: 1px solid #efeeec; text-align: left; vertical-align: top; overflow-wrap: anywhere; }
th { border-top: 0; color: #5c5a57; font-weight: 500; }
.num { font-variant-numeric: tabular-nums; white-space: nowrap; }
.notes { margin: 10px 0 0; padding-top: 8px; border-top: 1px solid #efeeec; font-size: 13px; color: #5c5a57; white-space: pre-wrap; overflow-wrap: anywhere; }
.notes-first { margin: 0; font-size: 13px; color: #5c5a57; white-space: pre-wrap; overflow-wrap: anywhere; }
ul { margin: 0; padding-left: 20px; font-size: 13px; }
code { font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace; font-size: 12px; background: #f2f1ef; padding: 1px 4px; border-radius: 4px; overflow-wrap: anywhere; }
.empty { margin: 0; font-size: 13px; color: #5c5a57; }
`.trim();

export function serializePlanHtml(
  content: PlanContentWire,
  equipment: Readonly<Record<string, string>>,
): string {
  const daysHtml = content.days
    .map((day, index) => {
      const title = `Day ${index + 1}${day.focus === null ? "" : ` · ${escapeHtml(day.focus)}`}`;
      const exercisesHtml =
        day.kind === "training" && day.exercises.length > 0
          ? `<table><thead><tr><th>动作</th><th>参数</th><th>组间休息</th></tr></thead><tbody>${day.exercises
              .map((ex) => {
                const badge = ex.exercise_id === null ? `<span class="badge-outline">${UNVERIFIED_LABEL}</span>` : "";
                const params = exerciseParameters(ex, equipment).map(escapeHtml).join(" · ");
                const rest = escapeHtml(restLabel(ex.rest_seconds) ?? "—");
                return `<tr><td>${escapeHtml(ex.name)}${badge}</td><td class="num">${params}</td><td class="num">${rest}</td></tr>`;
              })
              .join("")}</tbody></table>`
          : "";
      const notesClass = exercisesHtml ? "notes" : "notes-first";
      const notesHtml = day.notes !== null ? `<p class="${notesClass}">${escapeHtml(day.notes)}</p>` : "";
      return `<article class="card"><div class="day-head"><span class="day-title">${title}</span><span class="badge">${dayKindLabel(day.kind)}</span></div>${exercisesHtml}${notesHtml}</article>`;
    })
    .join("");

  const overallNotesHtml =
    content.notes !== null
      ? `<section class="card"><h2>整体说明</h2><p class="notes-first">${escapeHtml(content.notes)}</p></section>`
      : "";

  const suggestedHtml =
    content.suggested_fields.length === 0
      ? `<p class="empty">无</p>`
      : `<ul>${content.suggested_fields.map((field) => `<li><code>${escapeHtml(field)}</code></li>`).join("")}</ul>`;

  return [
    "<!doctype html>",
    '<html lang="zh-CN">',
    "<head>",
    '<meta charset="utf-8">',
    '<meta name="viewport" content="width=device-width, initial-scale=1">',
    '<meta name="color-scheme" content="light">',
    `<meta http-equiv="Content-Security-Policy" content="${HTML_CSP}">`,
    "<title>训练计划</title>",
    `<style>${HTML_STYLES}</style>`,
    "</head>",
    "<body><main>",
    `<header><h1>训练计划</h1><p class="meta">循环：${repeatLabel(content.repeat)}</p></header>`,
    `<section class="grid">${daysHtml}</section>`,
    overallNotesHtml,
    `<section class="card"><h2>建议字段</h2>${suggestedHtml}</section>`,
    "</main></body>",
    "</html>",
    "",
  ].join("\n");
}

export function exportPlanContent(
  format: PlanExportFormat,
  input: {
    planId: string;
    createdAt?: number | null;
    content: PlanContentWire;
    equipment?: Readonly<Record<string, string>>;
  },
): { filename: string; data: string; mimeType: string } {
  const filename = buildPlanExportFilename(input.planId, input.createdAt, format);
  const mimeType = PLAN_EXPORT_MIME[format];
  if (format === "json") {
    return { filename, data: serializePlanJson(input.content), mimeType };
  }
  if (input.equipment === undefined) {
    throw new Error("动作器械目录尚未加载。");
  }
  const data =
    format === "md"
      ? serializePlanMarkdown(input.content, input.equipment)
      : serializePlanHtml(input.content, input.equipment);
  return { filename, data, mimeType };
}

export function downloadTextFile(filename: string, data: string, mimeType: string): void {
  const blob = new Blob([data], { type: mimeType });
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement("a");
  anchor.href = url;
  anchor.download = filename;
  anchor.style.display = "none";
  document.body.appendChild(anchor);
  anchor.click();
  anchor.remove();
  // Delay revoke so Safari/Firefox finish initiating the download.
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}
