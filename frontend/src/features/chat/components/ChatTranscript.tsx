import { Fragment, useRef, useState, type ReactNode } from "react";
import { ChevronDown, Loader2, Pencil, RefreshCw, Undo2 } from "lucide-react";
import { Bubble, BubbleContent } from "@/components/ui/bubble";
import { Button } from "@/components/ui/button";
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from "@/components/ui/collapsible";
import { Message, MessageContent } from "@/components/ui/message";
import { MessageScroller, MessageScrollerButton, MessageScrollerContent, MessageScrollerItem, MessageScrollerProvider, MessageScrollerViewport } from "@/components/ui/message-scroller";
import { Textarea } from "@/components/ui/textarea";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import ToolCallCard from "./ToolCallCard";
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

const RunDuration = ({ round }: { round: ReActRound }) =>
  round.status === "running" || round.started_at == null || round.finished_at == null ? null : (
    <MessageScrollerItem messageId={`${round.id}:duration`}>
      <Message align="start"><MessageContent>
        <p className="text-sm text-muted-foreground">{`用时 ${((round.finished_at - round.started_at) / 1000).toFixed(1)} 秒`}</p>
      </MessageContent></Message>
    </MessageScrollerItem>
  );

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
    if (prepared === null) return <ToolCallCard {...entry} />;
    return (
      <Message align="start"><MessageContent>
        <Bubble variant="secondary" align="start" className="w-full max-w-full"><BubbleContent className="w-full">{prepared.body}</BubbleContent></Bubble>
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
          <Bubble key={block.content_index} variant="secondary" align="start">
            <BubbleContent><MarkdownContent text={block.text} streaming={!entry.stop_reason} /></BubbleContent>
          </Bubble>
        ) : null;
        if (block.type === "thinking") return block.thinking ? (
          <Collapsible key={block.content_index} defaultOpen={false} className="order-first text-sm">
            <CollapsibleTrigger asChild>
              <Button type="button" variant="ghost" size="sm" aria-label="思考内容" className="group">
                思考<ChevronDown aria-hidden className="size-4 transition-transform group-data-[state=open]:rotate-180" />
              </Button>
            </CollapsibleTrigger>
            <CollapsibleContent className="whitespace-pre-wrap break-words px-3 py-2 text-muted-foreground">{block.thinking}</CollapsibleContent>
          </Collapsible>
        ) : null;
        const truncated = entry.stop_reason === "length";
        const state = truncated ? "未执行" : "生成中";
        return !entry.stop_reason || truncated ? (
          <Collapsible key={block.content_index} defaultOpen={false} className="text-sm">
            <CollapsibleTrigger asChild>
              <Button type="button" variant="ghost" size="sm" aria-label={`${block.name} ${state}的调用参数`}>
                {`${block.name} · ${state}`}<ChevronDown aria-hidden className="size-4" />
              </Button>
            </CollapsibleTrigger>
            <CollapsibleContent><pre className="whitespace-pre-wrap break-all">{JSON.stringify(block.arguments, null, 2)}</pre></CollapsibleContent>
          </Collapsible>
        ) : null;
      })}
      {entry.stop_reason === "length" && <p role="status" className="text-sm text-muted-foreground">回答达到输出上限，内容未完成</p>}
      {entry.stop_reason === "aborted" && <p role="status" className="text-sm text-muted-foreground">已取消</p>}
    </MessageContent></Message>
  );
}

const isVisibleEntry = (entry: ReActEntry): boolean =>
  entry.kind === "tool" ||
  (entry.kind === "user" ? !!entry.request || (entry.attachments?.length ?? 0) > 0
    : entry.content.some((b) => b.type === "text" ? !!b.text : b.type === "thinking" ? !!b.thinking : !entry.stop_reason) ||
      entry.stop_reason === "length" || entry.stop_reason === "aborted");

export default function ChatTranscript(props: {
  sessionId: string; rounds: ReActRound[]; stoppingRoundId: string | null;
  onRetry: (roundId: string, operationId: string) => void;
  onWithdraw: (roundId: string, steeringId: string) => void;
  retrying?: string; canEdit: boolean; canConfirm: boolean;
  proposals: PendingProposalReferenceWire[]; confirmations: ConfirmationAttempt[];
  onConfirm: ConfirmFn; onRetryConfirmation: (operationId: string) => void;
  onEdit: (entryId: string, text: string, attachments: AttachmentDraft[]) => Promise<boolean>;
  onRegenerate: (entryId: string) => void;
}) {
  const { sessionId, rounds, stoppingRoundId, onRetry, onWithdraw, retrying, canEdit, canConfirm, proposals, confirmations, onConfirm, onRetryConfirmation, onEdit, onRegenerate } = props;
  const [editing, setEditing] = useState<EditState>(null);
  const [editSubmitting, setEditSubmitting] = useState(false);
  const drafts = useAttachmentDrafts();
  const editInstanceRef = useRef(0);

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
    <MessageScrollerProvider autoScroll defaultScrollPosition="end" scrollPreviousItemPeek={64}>
      <MessageScroller className="min-h-0 flex-1">
        <MessageScrollerViewport className="pt-10 pb-10">
          <MessageScrollerContent aria-busy={rounds.some((r) => r.status === "running")} className="mx-auto w-full max-w-4xl gap-10 px-6">
            {rounds.map((round) => {
              const suppressLengthError = round.status === "failed" && round.error === "回答达到输出上限，内容未完成" &&
                round.entries.some((e) => e.kind === "assistant" && e.stop_reason === "length");
              return (
                <Fragment key={round.id}>
                  {round.entries.filter(isVisibleEntry).map((entry) => (
                    <MessageScrollerItem key={entry.id} messageId={entry.id}>
                      <Entry entry={entry} roundId={round.id} sessionId={sessionId} onWithdraw={onWithdraw}
                        canEdit={canEdit} canRegenerate={round.confirmation === undefined} editing={editing} editSubmitting={editSubmitting}
                        drafts={drafts} proposals={proposals} attempts={confirmations} confirmOpen={canConfirm} onConfirm={onConfirm}
                        onStartEdit={startEdit} onEditTextChange={(text) => setEditing((cur) => (cur === null ? null : { ...cur, text }))}
                        onCloseEdit={closeEdit} onEdit={submitEdit} onRegenerate={onRegenerate} />
                    </MessageScrollerItem>
                  ))}
                  <RunDuration round={round} />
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
                          <Loader2 role="status" aria-label="正在停止" className="size-4 animate-spin text-muted-foreground" />
                          <p role="status" className="text-sm text-muted-foreground">正在停止</p>
                        </div>
                      )}
                      {round.status === "running" && stoppingRoundId !== round.id && (
                        <div className="flex items-center gap-2">
                          <Loader2 role="status" aria-label="执行中" className="size-4 animate-spin text-muted-foreground" />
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
        </MessageScrollerViewport>
        <MessageScrollerButton />
      </MessageScroller>
    </MessageScrollerProvider>
  );
}
