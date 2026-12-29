import { useEffect, useRef, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { ArrowUp, Maximize2, Minimize2, Square } from "lucide-react";
import { canSubmitChatInput } from "../utils/reactAgent";
import { getSessionContext } from "@/lib/api";
import { Button } from "@/components/ui/button";
import { Textarea } from "@/components/ui/textarea";
import { cn } from "@/lib/utils";
import { ContextWindowBadge } from "../ContextWindowBadge";
import { observabilityContextKey } from "../overview/format";
import { AttachmentChips, AttachmentPicker, useAttachmentDrafts } from "./Attachments";
import type { AttachmentDraft } from "../utils/attachments";

export default function ChatComposer({ busy, ready, error, unknownKeys, onSend, onStop, centered, sessionId, contextActive, overviewOpen = false }: {
  busy: boolean; ready: boolean; error?: string; unknownKeys: string[];
  onSend: (text: string, attachments: AttachmentDraft[]) => Promise<boolean>;
  onStop: () => void; centered: boolean;
  sessionId?: string; contextActive?: boolean;
  overviewOpen?: boolean;
}) {
  const contextQuery = useQuery({
    queryKey: observabilityContextKey(sessionId ?? ""),
    queryFn: ({ signal }) => getSessionContext(sessionId!, signal),
    enabled: Boolean(sessionId) && Boolean(contextActive),
    staleTime: 10_000,
  });
  const breakdown = contextQuery.data?.breakdown;
  const usage = contextQuery.data?.usage;
  const [request, setRequest] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const files = useAttachmentDrafts();
  const pending = useRef(false);
  const requestRevision = useRef(0);
  const requestRef = useRef<HTMLTextAreaElement>(null);
  const [expanded, setExpanded] = useState(false);
  const [atMaxHeight, setAtMaxHeight] = useState(false);

  useEffect(() => {
    const el = requestRef.current;
    if (el === null) return;
    const maxHeight = Number.parseFloat(window.getComputedStyle(el).maxHeight);
    setAtMaxHeight(request.trim() !== "" && Number.isFinite(maxHeight) && el.scrollHeight >= maxHeight - 1);
  }, [request, expanded]);

  const hasContent = request.trim() !== "" || files.drafts.length > 0;
  const showExpand = expanded || (hasContent && atMaxHeight);
  const canSubmit = ready && !submitting && !files.pending && canSubmitChatInput(request, files.drafts, unknownKeys);

  const send = () => {
    if (!canSubmit || pending.current) return;
    const rev = requestRevision.current;
    const submitted = files.drafts;
    pending.current = true;
    setSubmitting(true);
    void onSend(request, submitted).then((accepted) => {
      pending.current = false; setSubmitting(false);
      if (!accepted) return;
      files.discard(submitted);
      if (requestRevision.current === rev) setRequest("");
    });
  };

  return (
    <div className="shrink-0 bg-background">
      <div
        className={cn(
          "w-full transition-[padding-right] motion-reduce:transition-none",
          overviewOpen
            ? "pr-(--overview-inset) duration-[240ms] ease-out"
            : "pr-0 duration-[460ms] ease-in-out",
        )}
      >
      <div className="mx-auto w-full max-w-4xl px-6 pt-4 pb-8">
        {error && <p role="alert" className="mb-2 text-sm text-destructive">{error}</p>}
        <form
          onSubmit={(e) => { e.preventDefault(); send(); }}
          onDragOver={(e) => { if (e.dataTransfer.types.includes("Files")) e.preventDefault(); }}
          onDrop={(e) => {
            const dropped = Array.from(e.dataTransfer.files);
            if (dropped.length > 0) { e.preventDefault(); files.pick(dropped); }
          }}
          className="relative rounded-2xl border border-input bg-background p-2 shadow-sm focus-within:outline-2 focus-within:outline-offset-2 focus-within:outline-ring"
        >
          {showExpand && (
            <button type="button" aria-label={expanded ? "收起输入框" : "展开输入框"} onClick={() => setExpanded((v) => !v)}
              className="absolute top-2 right-2 z-10 grid size-8 place-items-center rounded-full text-muted-foreground hover:bg-secondary hover:text-foreground focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring">
              {expanded ? <Minimize2 aria-hidden className="size-4" /> : <Maximize2 aria-hidden className="size-4" />}
            </button>
          )}
          <AttachmentChips drafts={files.drafts} error={files.error} onRemove={files.remove} />
          <Textarea
            ref={requestRef} value={request} rows={1} aria-label="消息"
            placeholder={centered ? "说说你的训练目标、当前计划或今天完成的训练" : undefined}
            onChange={(e) => { requestRevision.current += 1; setRequest(e.target.value); }}
            onKeyDown={(e) => {
              if (e.key !== "Enter" || e.shiftKey || e.nativeEvent.isComposing || e.nativeEvent.keyCode === 229) return;
              e.preventDefault(); send();
            }}
            className={cn(
              "w-full resize-none overflow-y-auto border-0 bg-transparent px-2 text-sm shadow-none focus-visible:outline-none focus-visible:ring-0 field-sizing-content",
              expanded ? "min-h-32 max-h-[min(40vh,20rem)]" : "min-h-[44px] max-h-[200px]",
            )}
          />
          <div className="flex items-center justify-between px-1 pt-1">
            <AttachmentPicker onPick={files.pick} />
            <div className="flex items-center gap-1">
              <ContextWindowBadge
                instructionsAndToolsTokens={breakdown?.instructions_and_tools_tokens ?? 0}
                conversationTokens={breakdown?.conversation_tokens ?? 0}
                contextWindow={breakdown?.context_window ?? 0}
                usage={usage}
              />
              {busy && (
                <Button type="button" size="icon" variant="secondary" aria-label="停止" onClick={onStop} className="h-8 w-8 rounded-full">
                  <Square aria-hidden className="h-4 w-4" />
                </Button>
              )}
              {hasContent && (
                <Button type="submit" size="icon" aria-label="发送" disabled={!canSubmit} className="h-8 w-8 rounded-full">
                  <ArrowUp aria-hidden className="h-4 w-4" />
                </Button>
              )}
            </div>
          </div>
        </form>
      </div>
      </div>
    </div>
  );
}
