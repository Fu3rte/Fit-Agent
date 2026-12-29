import { Fragment, useEffect, useRef, useState, type ReactNode } from "react";
import { Brain, Check, ChevronDown, ChevronRight, Copy, Loader2, Pencil, RefreshCw, Undo2 } from "lucide-react";
import { Bubble, BubbleContent } from "@/components/ui/bubble";
import { Button } from "@/components/ui/button";
import { Message, MessageContent } from "@/components/ui/message";
import { MessageScroller, MessageScrollerButton, MessageScrollerContent, MessageScrollerItem, MessageScrollerProvider, MessageScrollerViewport } from "@/components/ui/message-scroller";
import { Textarea } from "@/components/ui/textarea";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { cn } from "@/lib/utils";
import MarkdownContent from "./MarkdownContent";
import UserMessageBubble from "./UserMessageBubble";
import { AttachmentChips, AttachmentPicker, useAttachmentDrafts } from "./Attachments";
import ProfileFields from "@/features/profile/ProfileFields";
import PlanFields from "@/features/plans/PlanFields";
import { WorkoutProposalFields } from "@/features/workout/WorkoutFields";
import { canSubmitChatInput, type ConfirmationDisplay, type ReActEntry, type ReActRound } from "../utils/reactAgent";
import { CONFIRMATION_LABELS, confirmationAttemptDisplay, confirmationButtonState, type ConfirmationAttempt } from "../utils/confirmations";
import type { AttachmentDraft } from "../utils/attachments";
import type { ConfirmationBusinessKindWire, PendingProposalReferenceWire } from "@/lib/contract";

type EditState = { entryId: string; text: string } | null;
type DraftState = ReturnType<typeof useAttachmentDrafts>;
type ConfirmFn = (kind: ConfirmationBusinessKindWire, proposalId: string, displayEntryId: string) => void;

function IconAction({ label, tip, className, onClick, children }: {
  label: string; tip: string; className?: string; onClick: () => void; children: ReactNode;
}) {
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <Button type="button" variant="ghost" size="icon" aria-label={label} onClick={onClick}
          className={`size-7 text-muted-foreground hover:text-foreground ${className ?? ""}`}>{children}</Button>
      </TooltipTrigger>
      <TooltipContent>{tip}</TooltipContent>
    </Tooltip>
  );
}

function ConfirmButton({ kind, proposalId, displayEntryId, proposals, attempts, open, onConfirm }: {
  kind: ConfirmationBusinessKindWire; proposalId: string; displayEntryId?: string;
  proposals: PendingProposalReferenceWire[]; attempts: ConfirmationAttempt[]; open: boolean; onConfirm: ConfirmFn;
}) {
  if (displayEntryId === undefined) return null;
  const state = confirmationButtonState(kind, proposalId, displayEntryId, proposals, attempts, open);
  if (state === "unavailable") return null;
  return (
    <Button type="button" size="sm" variant="default" className="self-end" disabled={state !== "available"}
      onClick={() => onConfirm(kind, proposalId, displayEntryId)}>
      {CONFIRMATION_LABELS[kind]}
    </Button>
  );
}

const ConfirmationResult = ({ display }: { display: ConfirmationDisplay }) => (
  <p role={display.status === "failed" ? "alert" : "status"} className={display.status === "failed" ? "text-sm text-destructive" : "text-sm text-muted-foreground"}>
    {`${CONFIRMATION_LABELS[display.business_kind]} · ${display.text}${display.detail === undefined ? "" : `：${display.detail}`}`}
  </p>
);

function formatRelativeTime(timestampMs: number, nowMs: number): string {
  const diffSec = Math.max(0, Math.floor((nowMs - timestampMs) / 1000));
  if (diffSec < 60) return "just now";
  const diffMin = Math.floor(diffSec / 60);
  if (diffMin < 60) return `${diffMin}m ago`;
  const diffHr = Math.floor(diffMin / 60);
  if (diffHr < 24) return `${diffHr}h ago`;
  return `${Math.floor(diffHr / 24)}d ago`;
}

function extractRoundThinkingText(round: ReActRound): string {
  return round.entries
    .flatMap((entry) =>
      entry.kind === "assistant"
        ? entry.content
            .filter((b): b is Extract<typeof b, { type: "thinking" }> => b.type === "thinking" && b.thinking.length > 0)
            .map((b) => b.thinking)
        : [],
    )
    .join("\n\n");
}

function roundHasResponseText(round: ReActRound): boolean {
  return round.entries.some(
    (entry) =>
      entry.kind === "assistant" &&
      entry.content.some((b) => b.type === "text" && b.text.length > 0),
  );
}

function useTicker(active: boolean, intervalMs: number): void {
  const [, setTick] = useState(0);
  useEffect(() => {
    if (!active) return;
    const timer = window.setInterval(() => setTick((n) => n + 1), intervalMs);
    return () => window.clearInterval(timer);
  }, [active, intervalMs]);
}

function getThinkingTitle(streaming: boolean, hasResponse: boolean, durationMs: number | null): string {
  if (streaming && !hasResponse) return "正在思考";
  if (durationMs !== null) {
    const seconds = Math.max(1, Math.round(durationMs / 1000));
    return `已思考（用时 ${seconds} 秒）`;
  }
  return "已思考";
}

function RoundThinkingArea({
  text,
  streaming,
  hasResponse,
  startedAt,
  durationMs,
}: {
  text: string;
  streaming: boolean;
  hasResponse: boolean;
  startedAt?: number;
  durationMs?: number;
}) {
  const [open, setOpen] = useState(false);
  const titleActive = streaming && !hasResponse;
  useTicker(titleActive, 1000);
  const resolvedDuration = durationMs ?? (startedAt !== undefined && !titleActive ? Math.max(0, Date.now() - startedAt) : null);
  const title = getThinkingTitle(streaming, hasResponse, resolvedDuration);
  const stopped = !streaming && !hasResponse;

  return (
    <div className="min-w-0">
      <button
        type="button"
        aria-expanded={open}
        onClick={() => setOpen((value) => !value)}
        className="flex h-[34px] w-full items-center gap-1.5 text-left text-sm text-muted-foreground transition-colors hover:text-foreground"
      >
        <span className={cn("inline-flex shrink-0", stopped && "opacity-60")}>
          <Brain aria-hidden className="size-4" />
        </span>
        <span className={cn(titleActive && "thinking-shimmer")}>{title}</span>
        {open ? <ChevronDown aria-hidden className="size-3.5 shrink-0" /> : <ChevronRight aria-hidden className="size-3.5 shrink-0" />}
      </button>
      {open ? (
        <div className="mt-1 whitespace-pre-wrap break-words border-l border-border pl-3.5 text-sm leading-relaxed text-muted-foreground">
          {text}
        </div>
      ) : null}
    </div>
  );
}

function extractRoundReplyText(round: ReActRound): string {
  return round.entries
    .flatMap((entry) =>
      entry.kind === "assistant"
        ? entry.content
            .filter((b): b is Extract<typeof b, { type: "text" }> => b.type === "text" && b.text.length > 0)
            .map((b) => b.text)
        : [],
    )
    .join("\n\n");
}

function CopyReplyButton({ text }: { text: string }) {
  const [copied, setCopied] = useState(false);
  const timerRef = useRef<number | null>(null);

  useEffect(() => () => {
    if (timerRef.current !== null) window.clearTimeout(timerRef.current);
  }, []);

  const handleCopy = () => {
    const clip = globalThis.navigator?.clipboard;
    if (!clip?.writeText) return;
    void clip.writeText(text).then(() => {
      setCopied(true);
      if (timerRef.current !== null) window.clearTimeout(timerRef.current);
      timerRef.current = window.setTimeout(() => setCopied(false), 1500);
    }).catch(() => {});
  };

  return (
    <Button
      type="button"
      variant="ghost"
      size="icon"
      aria-label="复制回复"
      onClick={handleCopy}
      className="size-7 text-muted-foreground hover:text-foreground"
    >
      {copied ? <Check className="size-3.5" /> : <Copy className="size-3.5" />}
    </Button>
  );
}

function RoundFooter({ round, now }: { round: ReActRound; now: number }) {
  if (round.status === "running") return null;
  const timestamp = round.finished_at ?? round.started_at ?? null;
  const replyText = extractRoundReplyText(round);
  if (timestamp === null && replyText.length === 0) return null;
  return (
    <MessageScrollerItem messageId={`${round.id}:meta`} className="-mt-7">
      <Message align="start"><MessageContent>
        <div className="flex items-center gap-1.5 text-xs text-muted-foreground">
          {timestamp !== null && <span>{formatRelativeTime(timestamp, now)}</span>}
          {replyText.length > 0 && <CopyReplyButton text={replyText} />}
        </div>
      </MessageContent></Message>
    </MessageScrollerItem>
  );
}

function Entry(props: {
  entry: ReActEntry; roundId: string; sessionId: string; onWithdraw: (roundId: string, steeringId: string) => void;
  canEdit: boolean; canRegenerate: boolean; editing: EditState; editSubmitting: boolean; drafts: DraftState;
  proposals: PendingProposalReferenceWire[]; attempts: ConfirmationAttempt[]; confirmOpen: boolean;
  onConfirm: ConfirmFn; onStartEdit: (entry: ReActEntry) => void; onEditTextChange: (text: string) => void;
  onCloseEdit: () => void; onEdit: (entryId: string, text: string) => void; onRegenerate: (entryId: string) => void;
}) {
  const { entry, roundId, sessionId, onWithdraw, canEdit, canRegenerate, editing, editSubmitting, drafts, proposals, attempts, confirmOpen, onConfirm, onStartEdit, onEditTextChange, onCloseEdit, onEdit, onRegenerate } = props;
  if (entry.kind === "tool") {
    const prepared = entry.profile ? { kind: "profile" as const, proposalId: entry.profile.proposal_id, body: <ProfileFields content={entry.profile.payload} /> }
      : entry.workout ? { kind: "workout" as const, proposalId: entry.workout.proposal_id, body: <WorkoutProposalFields proposal={entry.workout} /> }
      : entry.plan ? { kind: "plan" as const, proposalId: entry.plan.proposal_id, body: <PlanFields content={entry.plan.payload} /> }
      : null;
    if (prepared === null) return null;
    return (
      <Message align="start"><MessageContent>
        <Bubble variant="secondary" align="start" className="w-full max-w-full"><BubbleContent className="w-full @container">{prepared.body}</BubbleContent></Bubble>
        <ConfirmButton kind={prepared.kind} proposalId={prepared.proposalId} displayEntryId={entry.entry_id} proposals={proposals} attempts={attempts} open={confirmOpen} onConfirm={onConfirm} />
      </MessageContent></Message>
    );
  }
  if (entry.kind === "user") {
    if (entry.request === undefined) return null;
    const nodeId = entry.entry_id;
    const activeEdit = editing !== null && nodeId !== undefined && editing.entryId === nodeId ? editing : null;
    return (
      <Message align="end"><MessageContent>
        {activeEdit !== null ? (
          <div className="flex w-full flex-col gap-2">
            <Textarea value={activeEdit.text} onChange={(e) => onEditTextChange(e.target.value)} disabled={editSubmitting} aria-label="编辑消息" rows={2} className="min-h-0 resize-none" />
            <AttachmentChips drafts={drafts.drafts} error={drafts.error} onRemove={drafts.remove} disabled={editSubmitting} />
            <div className="flex items-center justify-between gap-2">
              <AttachmentPicker onPick={drafts.pick} disabled={editSubmitting} />
              <div className="flex justify-end gap-2">
                <Button type="button" variant="secondary" size="sm" onClick={onCloseEdit}>取消</Button>
                <Button type="button" size="sm"
                  disabled={!canEdit || editSubmitting || drafts.pending || !canSubmitChatInput(activeEdit.text, drafts.drafts, [])}
                  onClick={() => onEdit(activeEdit.entryId, activeEdit.text)}>提交编辑</Button>
              </div>
            </div>
          </div>
        ) : (
          <UserMessageBubble sessionId={sessionId} request={entry.request} attachments={entry.attachments ?? []}
            actions={canEdit && nodeId !== undefined ? (
              <div className="absolute right-0 top-full z-10 hidden gap-1 pt-1 group-hover/bubble:flex group-focus-within/bubble:flex">
                <IconAction label="编辑消息" tip="编辑" onClick={() => onStartEdit(entry)}><Pencil /></IconAction>
                {canRegenerate && <IconAction label="重新生成" tip="重新生成" onClick={() => onRegenerate(nodeId)}><RefreshCw /></IconAction>}
              </div>
            ) : undefined} />
        )}
        {entry.steering?.status === "pending" && (
          <IconAction label="撤回" tip="撤回" className="self-end" onClick={() => onWithdraw(roundId, entry.id)}><Undo2 /></IconAction>
        )}
        {entry.steering?.status === "discarded" && <p role="status" className="self-end text-sm text-muted-foreground">未被本次执行消费</p>}
      </MessageContent></Message>
    );
  }
  return (
    <Message align="start"><MessageContent>
      {entry.content.map((block) => {
        if (block.type === "text") return block.text ? (
          <div
            key={block.content_index}
            className="min-w-0 max-w-full border-0 bg-transparent p-0 text-[16px] leading-[28px] text-foreground shadow-none wrap-break-word"
          >
            <MarkdownContent text={block.text} streaming={!entry.stop_reason} />
          </div>
        ) : null;
        return null;
      })}
      {entry.stop_reason === "length" && <p role="status" className="text-sm text-muted-foreground">回答达到输出上限，内容未完成</p>}
      {entry.stop_reason === "aborted" && <p role="status" className="text-sm text-muted-foreground">已取消</p>}
    </MessageContent></Message>
  );
}

const isVisibleEntry = (entry: ReActEntry): boolean =>
  entry.kind === "tool"
    ? Boolean(entry.profile || entry.workout || entry.plan)
    : entry.kind === "user"
      ? !!entry.request || (entry.attachments?.length ?? 0) > 0
      : entry.content.some((b) => b.type === "text" && !!b.text) ||
        entry.stop_reason === "length" ||
        entry.stop_reason === "aborted";

export default function ChatTranscript(props: {
  sessionId: string; rounds: ReActRound[]; stoppingRoundId: string | null;
  onRetry: (roundId: string, operationId: string) => void;
  onWithdraw: (roundId: string, steeringId: string) => void;
  retrying?: string; canEdit: boolean; canConfirm: boolean;
  proposals: PendingProposalReferenceWire[]; confirmations: ConfirmationAttempt[];
  onConfirm: ConfirmFn; onRetryConfirmation: (operationId: string) => void;
  onEdit: (entryId: string, text: string, attachments: AttachmentDraft[]) => Promise<boolean>;
  onRegenerate: (entryId: string) => void;
  scrollTarget?: { token: number; runId?: string; entryId?: string } | null;
  overviewOpen?: boolean;
}) {
  const { sessionId, rounds, stoppingRoundId, onRetry, onWithdraw, retrying, canEdit, canConfirm, proposals, confirmations, onConfirm, onRetryConfirmation, onEdit, onRegenerate, scrollTarget, overviewOpen = false } = props;
  const [editing, setEditing] = useState<EditState>(null);
  const [editSubmitting, setEditSubmitting] = useState(false);
  const [now, setNow] = useState(() => Date.now());
  const drafts = useAttachmentDrafts();
  const editInstanceRef = useRef(0);
  const scrollerRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    const timer = window.setInterval(() => setNow(Date.now()), 30_000);
    return () => window.clearInterval(timer);
  }, []);

  useEffect(() => {
    if (!scrollTarget) return;
    const root = scrollerRef.current;
    if (!root) return;
    const byEntry = scrollTarget.entryId
      ? root.querySelector<HTMLElement>(`[data-entry-id="${CSS.escape(scrollTarget.entryId)}"]`)
      : null;
    const target = byEntry ?? (scrollTarget.runId
      ? root.querySelector<HTMLElement>(`[data-run-id="${CSS.escape(scrollTarget.runId)}"]`)
      : null);
    if (!target) return;
    target.scrollIntoView({ behavior: "smooth", block: "center" });
    target.classList.add("rounded-xl", "ring-2", "ring-ring/40");
    const timer = window.setTimeout(() => {
      target.classList.remove("rounded-xl", "ring-2", "ring-ring/40");
    }, 1500);
    return () => window.clearTimeout(timer);
  }, [scrollTarget]);

  const startEdit = (entry: ReActEntry) => {
    if (entry.kind !== "user" || entry.entry_id === undefined) return;
    editInstanceRef.current += 1; setEditSubmitting(false);
    setEditing({ entryId: entry.entry_id, text: entry.request ?? "" });
    drafts.reset(entry.attachments ?? []);
  };
  const closeEdit = () => {
    editInstanceRef.current += 1; setEditSubmitting(false); setEditing(null); drafts.clear();
  };
  const submitEdit = (entryId: string, text: string) => {
    const instance = editInstanceRef.current;
    setEditSubmitting(true);
    void onEdit(entryId, text, drafts.drafts).then((accepted) => {
      if (editInstanceRef.current !== instance) return;
      setEditSubmitting(false);
      if (accepted) closeEdit();
    });
  };

  return (
    <MessageScrollerProvider autoScroll defaultScrollPosition="end" scrollEdgeThreshold={40} scrollPreviousItemPeek={64}>
      <div ref={scrollerRef} className="flex min-h-0 flex-1 flex-col">
      <MessageScroller className="min-h-0 flex-1">
        <MessageScrollerViewport className="pt-10 pb-0">
          <div
            className={cn(
              "min-h-full w-full transition-[padding-right] motion-reduce:transition-none",
              overviewOpen
                ? "pr-(--overview-inset) duration-[240ms] ease-out"
                : "pr-0 duration-[460ms] ease-in-out",
            )}
          >
          <MessageScrollerContent aria-busy={rounds.some((r) => r.status === "running")} className="mx-auto w-full max-w-[min(840px,calc(100%-40px))] gap-10 px-[clamp(1rem,4cqi,2.75rem)] pb-6">
            {rounds.map((round) => {
              const suppressLengthError = round.status === "failed" && round.error === "回答达到输出上限，内容未完成" &&
                round.entries.some((e) => e.kind === "assistant" && e.stop_reason === "length");
              const visibleEntries = round.entries.filter(isVisibleEntry);
              const firstUserIndex = visibleEntries.findIndex((e) => e.kind === "user");
              const headEntries = firstUserIndex === 0 ? visibleEntries.slice(0, 1) : [];
              const bodyEntries = firstUserIndex === 0 ? visibleEntries.slice(1) : visibleEntries;
              const thinkingText = extractRoundThinkingText(round);
              const showThinking = thinkingText.length > 0;
              const hasResponse = roundHasResponseText(round);
              const renderEntry = (entry: ReActEntry) => (
                <MessageScrollerItem
                  key={entry.id}
                  messageId={entry.id}
                  data-run-id={round.run_id ?? undefined}
                  data-entry-id={entry.entry_id ?? undefined}
                >
                  <Entry entry={entry} roundId={round.id} sessionId={sessionId} onWithdraw={onWithdraw}
                    canEdit={canEdit} canRegenerate={round.confirmation === undefined} editing={editing} editSubmitting={editSubmitting}
                    drafts={drafts} proposals={proposals} attempts={confirmations} confirmOpen={canConfirm} onConfirm={onConfirm}
                    onStartEdit={startEdit} onEditTextChange={(text) => setEditing((cur) => (cur === null ? null : { ...cur, text }))}
                    onCloseEdit={closeEdit} onEdit={submitEdit} onRegenerate={onRegenerate} />
                </MessageScrollerItem>
              );
              return (
                <Fragment key={round.id}>
                  {headEntries.map(renderEntry)}
                  {showThinking && (
                    <MessageScrollerItem
                      messageId={`${round.id}:thinking`}
                      className={bodyEntries.length > 0 ? "-mb-6" : undefined}
                    >
                      <Message align="start"><MessageContent>
                        <RoundThinkingArea
                          text={thinkingText}
                          streaming={round.status === "running"}
                          hasResponse={hasResponse}
                          startedAt={round.thinking_started_at}
                          durationMs={round.thinking_duration_ms}
                        />
                      </MessageContent></Message>
                    </MessageScrollerItem>
                  )}
                  {bodyEntries.map(renderEntry)}
                  <RoundFooter round={round} now={now} />
                  {round.confirmation !== undefined && (
                    <MessageScrollerItem messageId={`${round.id}:confirmation`}><ConfirmationResult display={round.confirmation} /></MessageScrollerItem>
                  )}
                  {round.pending?.map((op) => (
                    <MessageScrollerItem key={`pending:${op.operation_id}`} messageId={`${round.id}:pending:${op.operation_id}`}>
                      <div className="flex items-center gap-2">
                        <p role="status" className="text-sm text-muted-foreground">提交结果未知</p>
                        <Button type="button" variant="secondary" size="sm" disabled={retrying === op.operation_id} onClick={() => onRetry(round.id, op.operation_id)}>重试</Button>
                      </div>
                    </MessageScrollerItem>
                  ))}
                  {(round.status !== "completed" || round.error) && !suppressLengthError && (
                    <MessageScrollerItem messageId={`${round.id}:status`}>
                      {stoppingRoundId === round.id && (
                        <div className="flex items-center gap-2">
                          <Loader2 role="status" aria-label="正在停止" className="size-4 animate-spin text-muted-foreground motion-reduce:animate-none" />
                          <p role="status" className="text-sm text-muted-foreground">正在停止</p>
                        </div>
                      )}
                      {round.status === "running" && stoppingRoundId !== round.id && (
                        <div className="flex items-center gap-2">
                          <Loader2 role="status" aria-label="执行中" className="size-4 animate-spin text-muted-foreground motion-reduce:animate-none" />
                          {round.compaction_id !== undefined && <p role="status" className="text-sm text-muted-foreground">压缩上下文</p>}
                        </div>
                      )}
                      {round.status === "cancelled" && <p role="status" className="text-sm text-muted-foreground">已取消</p>}
                      {round.status === "interrupted" && <p role="status" className="text-sm text-muted-foreground">已中断</p>}
                      {round.status === "failed" && !round.error && <p role="status" className="text-sm text-muted-foreground">本次运行失败</p>}
                      {round.error && round.status !== "interrupted" && <p role="alert" className="text-sm text-destructive">{round.error}</p>}
                    </MessageScrollerItem>
                  )}
                </Fragment>
              );
            })}
            {confirmations.map((attempt) => (
              <MessageScrollerItem key={`confirm:${attempt.request.operation_id}`} messageId={`confirm:${attempt.request.operation_id}`}>
                <div className="flex items-center gap-2">
                  <ConfirmationResult display={confirmationAttemptDisplay(attempt)} />
                  {attempt.operation === null && (
                    <Button type="button" variant="secondary" size="sm" onClick={() => onRetryConfirmation(attempt.request.operation_id)}>重试</Button>
                  )}
                </div>
              </MessageScrollerItem>
            ))}
          </MessageScrollerContent>
          </div>
        </MessageScrollerViewport>
        <MessageScrollerButton
          className={cn(
            "motion-reduce:transition-none",
            overviewOpen
              ? "right-[calc(var(--overview-inset)+1.25rem)] duration-[240ms] ease-out"
              : "right-5 duration-[460ms] ease-in-out",
          )}
        />
      </MessageScroller>
      </div>
    </MessageScrollerProvider>
  );
}
