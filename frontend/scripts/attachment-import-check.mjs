import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { createServer } from "vite";

const server = await createServer({ appType: "custom", logLevel: "silent", server: { middlewareMode: true } });
const {
  ATTACHMENT_TOTAL_BYTES,
  hasAttachmentExtension,
  parseAttachmentInputWire,
} = await server.ssrLoadModule("/src/lib/business.ts");
const {
  fromAttachmentDraft,
  mergeAttachmentDrafts,
  readAttachmentFiles,
  retainedAttachmentDrafts,
} = await server.ssrLoadModule("/src/features/chat/utils/attachments.ts");
await server.close();

assert.equal(ATTACHMENT_TOTAL_BYTES, 100_000);

// 1. Extension whitelist & picker accept attribute
for (const name of ["plan.md", "notes.txt", "export.html", "plan.json", "PLAN.HTML", "DATA.JSON"]) {
  assert.equal(hasAttachmentExtension(name), true, `${name} should be accepted`);
}
for (const name of ["plan.pdf", "plan.docx", "tool.exe", "README", ".md", "plan.csv", "plan.html.exe"]) {
  assert.equal(hasAttachmentExtension(name), false, `${name} should be rejected`);
}

const attachmentsSource = readFileSync(new URL("../src/features/chat/components/Attachments.tsx", import.meta.url), "utf8");
assert.ok(
  attachmentsSource.includes('accept=".md,.txt,.html,.json,text/markdown,text/plain,text/html,application/json"'),
  "AttachmentPicker accept attribute must include .md/.txt/.html/.json and matching MIME types",
);

const makeFile = (name, bytes) => new File([bytes], name);

// 2. Read .md / .txt / .html / .json through readAttachmentFiles
const validDrafts = await readAttachmentFiles([
  makeFile("plan.md", new TextEncoder().encode("# 计划")),
  makeFile("log.txt", new TextEncoder().encode("卧推 80kg x 5")),
  makeFile("export.html", new TextEncoder().encode("<table><tr><td>深蹲</td></tr></table>")),
  makeFile("plan.json", new TextEncoder().encode('{"repeat":true}')),
]);
assert.equal(validDrafts.length, 4);
assert.deepEqual(validDrafts.map((d) => d.file_name), ["plan.md", "log.txt", "export.html", "plan.json"]);
for (const draft of validDrafts) {
  assert.equal(draft.input.kind, "upload");
  assert.deepEqual(parseAttachmentInputWire(draft.input), draft.input);
  assert.deepEqual(fromAttachmentDraft(draft), draft);
}

// 3. Reject disallowed extensions and path-like filenames
for (const bad of ["plan.pdf", "plan.docx", "run.exe"]) {
  await assert.rejects(
    () => readAttachmentFiles([makeFile(bad, new Uint8Array([65]))]),
    /\.md、\.txt、\.html、\.json/,
  );
}
await assert.rejects(
  () => readAttachmentFiles([makeFile("../plan.md", new Uint8Array([65]))]),
  /路径形式/,
);

// 4. Non-UTF-8 GB18030 bytes pass through as raw bytes -> base64 without throwing
const gb18030Bytes = new Uint8Array([0xd1, 0xb5, 0xc1, 0xb7, 0xbc, 0xc6, 0xbb, 0xae]); // "训练计划" in GB18030
assert.throws(() => new TextDecoder("utf-8", { fatal: true }).decode(gb18030Bytes));
const [gbDraft] = await readAttachmentFiles([makeFile("legacy.html", gb18030Bytes)]);
assert.equal(gbDraft.file_name, "legacy.html");
assert.equal(gbDraft.size_bytes, gb18030Bytes.length);
assert.equal(gbDraft.input.kind, "upload");
assert.equal(gbDraft.input.data_base64, Buffer.from(gb18030Bytes).toString("base64"));
assert.deepEqual(parseAttachmentInputWire(gbDraft.input), gbDraft.input);

// 5. Raw single-file & total byte cap (100_000 B)
const [atLimit] = await readAttachmentFiles([makeFile("limit.json", new Uint8Array(ATTACHMENT_TOTAL_BYTES).fill(0x61))]);
assert.equal(atLimit.size_bytes, ATTACHMENT_TOTAL_BYTES);
await assert.rejects(
  () => readAttachmentFiles([makeFile("over.json", new Uint8Array(ATTACHMENT_TOTAL_BYTES + 1).fill(0x61))]),
  /100000 字节上限/,
);
await assert.rejects(
  () => readAttachmentFiles([
    makeFile("a.md", new Uint8Array(60_000).fill(0x61)),
    makeFile("b.txt", new Uint8Array(40_001).fill(0x62)),
  ]),
  /100000 字节上限/,
);
assert.throws(
  () => mergeAttachmentDrafts([atLimit], validDrafts.slice(0, 1)),
  /100000 字节上限/,
);

// 6. Persisted references keep backend normalized size_bytes
const [persisted] = retainedAttachmentDrafts([
  { attachment_id: gbDraft.attachment_id, file_name: "legacy.html", size_bytes: 12 },
]);
assert.equal(persisted.size_bytes, 12);
assert.deepEqual(persisted.input, { kind: "reference", attachment_id: gbDraft.attachment_id });

console.log("PASS: 附件导入白名单、accept 属性、非 UTF-8 GB18030 透传 base64、100000 字节上限与持久化 size_bytes 校验");
