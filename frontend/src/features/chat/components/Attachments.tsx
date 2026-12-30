import { useRef, useState } from "react";
import { FileText, Paperclip, X } from "lucide-react";
import { Button } from "@/components/ui/button";
import { mergeAttachmentDrafts, readAttachmentFiles, type AttachmentDraft } from "../utils/attachments";

interface ImportTask { prepared?: AttachmentDraft[]; failure?: string; settled: boolean; }

export function useAttachmentDrafts() {
  const [state, setState] = useState<{ drafts: AttachmentDraft[]; error: string | null; pending: boolean }>({ drafts: [], error: null, pending: false });
  const draftsRef = useRef<AttachmentDraft[]>([]);
  const errorRef = useRef<string | null>(null);
  const importsRef = useRef<ImportTask[]>([]);

  const publish = () => setState({ drafts: draftsRef.current, error: errorRef.current, pending: importsRef.current.length > 0 });
  const flush = () => {
    const queue = importsRef.current;
    let drafts = draftsRef.current;
    let error = errorRef.current;
    while (queue.length > 0 && queue[0].settled) {
      const task = queue.shift()!;
      if (task.failure !== undefined) { error = task.failure; continue; }
      try { drafts = mergeAttachmentDrafts(drafts, task.prepared ?? []); }
      catch (failure) { error = failure instanceof Error ? failure.message : "附件读取失败。"; }
    }
    draftsRef.current = drafts; errorRef.current = error;
    publish();
  };
  const pick = (files: File[]) => {
    if (files.length === 0) return;
    if (importsRef.current.length === 0) errorRef.current = null;
    const task: ImportTask = { settled: false };
    importsRef.current.push(task);
    publish();
    void readAttachmentFiles(files).then(
      (prepared) => { task.prepared = prepared; task.settled = true; flush(); },
      (failure: unknown) => { task.failure = failure instanceof Error ? failure.message : "附件读取失败。"; task.settled = true; flush(); },
    );
  };
  const replace = (next: AttachmentDraft[]) => {
    importsRef.current = [];
    draftsRef.current = next;
    errorRef.current = null;
    publish();
  };

  return {
    drafts: state.drafts, error: state.error, pending: state.pending, pick,
    remove: (at: number) => { draftsRef.current = draftsRef.current.filter((_, i) => i !== at); publish(); },
    discard: (discarded: readonly AttachmentDraft[]) => {
      const removed = new Set(discarded.map((item) => item.attachment_id));
      draftsRef.current = draftsRef.current.filter((item) => !removed.has(item.attachment_id));
      publish();
    },
    reset: (next: AttachmentDraft[]) => replace([...next]),
    clear: () => replace([]),
  };
}

export function formatAttachmentBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / 1024 / 1024).toFixed(1)} MB`;
}

export function AttachmentPicker({ onPick, disabled }: { onPick: (files: File[]) => void; disabled?: boolean }) {
  const input = useRef<HTMLInputElement>(null);
  return (
    <>
      <Button type="button" variant="ghost" size="icon" aria-label="导入训练计划文件" disabled={disabled}
        onClick={() => input.current?.click()} className="h-8 w-8 rounded-lg text-muted-foreground hover:text-foreground">
        <Paperclip aria-hidden className="h-4 w-4" />
      </Button>
      <input ref={input} type="file" multiple accept=".md,.txt,.html,.json,text/markdown,text/plain,text/html,application/json" className="hidden"
        onChange={(e) => { onPick(Array.from(e.target.files ?? [])); e.target.value = ""; }} />
    </>
  );
}

export function AttachmentChips({ drafts, error, onRemove, disabled }: {
  drafts: AttachmentDraft[]; error: string | null; onRemove: (at: number) => void; disabled?: boolean;
}) {
  if (drafts.length === 0 && error === null) return null;
  return (
    <div className="flex flex-col gap-1">
      {drafts.length > 0 && (
        <div className="flex flex-wrap gap-2 px-2 pb-2">
          {drafts.map((item, at) => (
            <div key={item.attachment_id} className="flex items-center gap-2 rounded-lg border bg-muted/50 px-2.5 py-1.5 text-xs text-foreground">
              <FileText aria-hidden className="h-3.5 w-3.5 shrink-0 text-muted-foreground" />
              <span className="max-w-[180px] truncate">{item.file_name}</span>
              <span className="shrink-0 text-muted-foreground">{formatAttachmentBytes(item.size_bytes)}</span>
              <Button type="button" variant="ghost" size="icon" aria-label={`移除 ${item.file_name}`} disabled={disabled}
                onClick={() => onRemove(at)} className="h-5 w-5 shrink-0 rounded-md text-muted-foreground hover:bg-muted hover:text-foreground">
                <X aria-hidden className="h-3 w-3" />
              </Button>
            </div>
          ))}
        </div>
      )}
      {error !== null && <p role="alert" className="px-2 text-sm text-destructive">{error}</p>}
    </div>
  );
}
