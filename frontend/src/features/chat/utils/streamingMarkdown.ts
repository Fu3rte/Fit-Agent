const FENCE = /^ {0,3}(`{3,}|~{3,})/;
const UNESCAPED_PIPE = /(?<!\\)\|/;
const DELIMITER_BODY = /^[\s:|-]*-[\s:|-]*$/;

const isPipeRow = (line: string) => UNESCAPED_PIPE.test(line);
const isDelimiterRow = (line: string) => DELIMITER_BODY.test(line.trim());
const cells = (line: string): string[] => {
  let body = line.trim();
  if (body.startsWith("|")) body = body.slice(1);
  if (body.endsWith("|")) body = body.slice(0, -1);
  return body.split(UNESCAPED_PIPE).map((c) => c.trim());
};

function insideFence(lines: string[], index: number): boolean {
  let fence: string | null = null;
  for (let i = 0; i < index; i++) {
    const marker = FENCE.exec(lines[i] ?? "")?.[1];
    if (!marker) continue;
    if (fence === null) fence = marker;
    else if (marker[0] === fence[0] && marker.length >= fence.length) fence = null;
  }
  return fence !== null;
}

export function stabilizeStreamingTables(markdown: string): string {
  if (!markdown.includes("|")) return markdown;
  const lines = markdown.split("\n");
  const end = lines.at(-1) === "" ? lines.length - 1 : lines.length;
  let start = end;
  while (start > 0 && isPipeRow(lines[start - 1]!)) start--;
  const header = lines[start];
  const delimiter = lines[start + 1];
  if (start === end || !header || !delimiter || isDelimiterRow(header) || !isDelimiterRow(delimiter) || insideFence(lines, start)) return markdown;
  const columns = cells(header).length;
  if (columns === 0) return markdown;
  lines[start + 1] = `| ${Array.from({ length: columns }, () => "---").join(" | ")} |`;
  const lastIndex = end - 1;
  if (lastIndex > start + 1) {
    const row = cells(lines[lastIndex]!);
    if (row.length < columns) {
      while (row.length < columns) row.push("");
      lines[lastIndex] = `| ${row.join(" | ")} |`;
    }
  }
  return lines.join("\n");
}
