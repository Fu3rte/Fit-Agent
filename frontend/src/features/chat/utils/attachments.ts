import type { AttachmentInputWire, AttachmentWire } from "@/lib/contract";
import { ATTACHMENT_TOTAL_BYTES, hasAttachmentExtension, isObject, parseAttachmentInputWire, requireAttachmentName, requireNonNegativeInt, requireUuid } from "@/lib/business";

export interface AttachmentDraft { attachment_id: string; file_name: string; size_bytes: number; input: AttachmentInputWire; }

const BINARY_CHUNK = 8192;
function bytesToBase64(bytes: Uint8Array): string {
  let binary = "";
  for (let at = 0; at < bytes.length; at += BINARY_CHUNK) binary += String.fromCharCode(...bytes.subarray(at, Math.min(at + BINARY_CHUNK, bytes.length)));
  return btoa(binary);
}
function requireUtf8(bytes: Uint8Array, fileName: string): void {
  try { new TextDecoder("utf-8", { fatal: true }).decode(bytes); }
  catch { throw new Error(`${fileName} 不是 UTF-8 编码的文本。`); }
}

export const attachmentBytes = (drafts: readonly AttachmentDraft[]): number => drafts.reduce((total, item) => total + item.size_bytes, 0);

export async function readAttachmentFiles(files: readonly File[]): Promise<AttachmentDraft[]> {
  const names: string[] = [];
  let batchBytes = 0;
  for (const file of files) {
    const fileName = requireAttachmentName(file.name, "文件名");
    if (!hasAttachmentExtension(fileName)) throw new Error(`${fileName} 仅支持 .md 与 .txt 文件。`);
    names.push(fileName); batchBytes += file.size;
  }
  if (batchBytes > ATTACHMENT_TOTAL_BYTES) throw new Error(`附件合计 ${batchBytes} 字节，超过 ${ATTACHMENT_TOTAL_BYTES} 字节上限。`);
  const prepared: AttachmentDraft[] = [];
  for (let at = 0; at < files.length; at += 1) {
    const fileName = names[at];
    const bytes = new Uint8Array(await files[at].arrayBuffer());
    requireUtf8(bytes, fileName);
    const attachment_id = crypto.randomUUID();
    prepared.push({ attachment_id, file_name: fileName, size_bytes: bytes.length, input: { kind: "upload", attachment_id, file_name: fileName, data_base64: bytesToBase64(bytes) } });
  }
  return prepared;
}

export function mergeAttachmentDrafts(current: readonly AttachmentDraft[], batch: readonly AttachmentDraft[]): AttachmentDraft[] {
  const total = attachmentBytes(current) + attachmentBytes(batch);
  if (total > ATTACHMENT_TOTAL_BYTES) throw new Error(`附件合计 ${total} 字节，超过 ${ATTACHMENT_TOTAL_BYTES} 字节上限。`);
  return [...current, ...batch];
}
export const appendAttachmentFiles = async (drafts: readonly AttachmentDraft[], files: readonly File[]) =>
  mergeAttachmentDrafts(drafts, await readAttachmentFiles(files));
export const retainedAttachmentDrafts = (attachments: readonly AttachmentWire[]): AttachmentDraft[] =>
  attachments.map((item) => ({ attachment_id: item.attachment_id, file_name: item.file_name, size_bytes: item.size_bytes, input: { kind: "reference", attachment_id: item.attachment_id } }));
export const attachmentInputs = (drafts: readonly AttachmentDraft[]): AttachmentInputWire[] => drafts.map((item) => item.input);
export function fromAttachmentDraft(value: unknown): AttachmentDraft {
  if (!isObject(value)) throw new Error("附件账本无效。");
  const input = parseAttachmentInputWire(value.input);
  const attachment_id = requireUuid(value.attachment_id, "attachment_id");
  if (input.attachment_id !== attachment_id) throw new Error("附件账本身份不一致。");
  return { attachment_id, file_name: requireAttachmentName(value.file_name, "文件名"), size_bytes: requireNonNegativeInt(value.size_bytes, "size_bytes"), input };
}
export const draftSessionTitle = (request: string, drafts: readonly AttachmentDraft[]): string =>
  request.trim() !== "" ? request : drafts.map((item) => item.file_name).join("\n");
