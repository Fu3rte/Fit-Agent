import {
  createSession, getOperation, getRun, getSaveConfirmation, postClientAttempt,
  postSaveConfirmation, readSessionHistory, runReActStream, submitSteering, withdrawSteering,
} from "@/lib/api";
import {
  PLAN_QUERY_KEY, PROVIDER_QUERY_KEY, WORKOUT_QUERY_KEY, queryClient,
} from "@/lib/query";
import { invalidateSessionObservability, type OverviewRoundSummary } from "../overview/format";
import { NO_VALID_MODEL_CONFIG, hasValidProviderConfig } from "@/features/provider/providerConfig";
import type {
  AttachmentWire, ConfirmationBusinessKindWire, DiscardReasonWire, EditRunBody,
  PendingProposalReferenceWire, ProviderStatusWire, ReActRunBody, RegenerateRunBody,
  RunStatusWire, RunStopReasonWire, SaveConfirmationOperationWire, SaveConfirmationRequestWire,
  SendRunRepeatWire, SessionHistoryWire, SteeringReceiveStatusWire,
} from "@/lib/contract";
import { attachmentInputs, draftSessionTitle, retainedAttachmentDrafts, type AttachmentDraft } from "./attachments";
import {
  clientAttemptBody, isPermanentAttemptRejection, observeFirstText, settleClientAttempt,
  startClientAttempt, streamFailureAction, type ClientAttempt,
} from "./clientAttempt";
import {
  applyConfirmationOperation, attemptFromLedger, confirmationOccupying, forgetConfirmationLedger,
  newConfirmationRequest, readConfirmationLedger, removeConfirmationAttempt,
  updateConfirmationLedger, upsertConfirmationAttempt, type ConfirmationAttempt,
} from "./confirmations";
import {
  ReActHttpError, SESSION_DELETED_EVENT, applyReActEvent, applySteeringStatus, attachOperationRun,
  attachmentDisplay, canSubmitChatInput, concludeReActRound, confirmDraftCreated, failureMessage,
  failureOutcome, finishReActRound, forgetOperation, forgetRunOperations, isConfirmationNotFound,
  isExpiredOperation, pendingExecOperation, readLedger, rememberOperation, resolveReActPending,
  resumeReActRound, retainDraftTitle, runErrorMessage, selectSession, unknownSteeringKeys,
  updateLedger, withPending, type PendingOperation, type ReActEntry, type ReActRound,
} from "./reactAgent";
import { mergeHistoryRounds, mergeRunTimes, operationRound, pruneFrom, reconcileLedger } from "./sessionHistory";

type SessionOutcome = { state: "created" } | { state: "unknown" | "rejected"; message: string };
type RunSnapshot = { run_id: string; request_entry_id: string; status: RunStatusWire; error_message?: string | null; stop_reason?: RunStopReasonWire | null; started_at?: number; finished_at?: number | null };
type SteeringSnapshot = { run_id: string; steering_id: string; status: SteeringReceiveStatusWire; entry_id: string | null; reason: DiscardReasonWire | null; attachments?: AttachmentWire[] };
type WatchHandle = { timer?: ReturnType<typeof setTimeout>; delay: number };

interface SessionRunView {
  persistent: boolean; history: "loading" | "loaded" | "failed"; rounds: ReActRound[];
  operations: PendingOperation[]; busy: boolean; ready: boolean;
  confirmations: ConfirmationAttempt[]; proposals: PendingProposalReferenceWire[];
  confirming: boolean; stoppingRoundId: string | null; error?: string; retrying?: string;
}

const OBSERVABILITY_EVENTS = new Set([
  "turn_start", "turn_end", "tool_start", "tool_execution_end", "tool_result",
  "compaction_start", "compaction_end", "done", "error",
]);

export function summarizeRounds(rounds: ReActRound[]): OverviewRoundSummary[] {
  return rounds.filter((r) => r.confirmation === undefined).map((r) => ({
    id: r.id,
    run_id: r.run_id,
    request_entry_id: r.request_entry_id,
    status: r.status,
    started_at: r.started_at,
    finished_at: r.finished_at,
    error: r.error,
    compacting: r.compaction_id !== undefined,
    compaction_count: r.compaction_count ?? 0,
    tool_count: r.entries.filter((e) => e.kind === "tool").length,
    live_turns: r.live_turns ?? [],
  }));
}

const OPERATION_POLL_MAX_MS = 30_000;
const RUN_POLL_MS = 1000;
const EXEC_ENDPOINT: Record<"send" | "edit" | "regenerate", string> = {
  send: "/api/agent/run", edit: "/api/agent/edit", regenerate: "/api/agent/regenerate",
};
const isRoundActive = (r: ReActRound | undefined) => r !== undefined && (r.status === "running" || r.status === "unknown");
const clearWatch = (w: WatchHandle | null | undefined) => { if (w?.timer !== undefined) clearTimeout(w.timer); };

class SessionRunRecord {
  readonly sessionId: string;
  private readonly listeners = new Set<() => void>();
  private readonly obsListeners = new Set<() => void>();
  private obsCache: OverviewRoundSummary[] = [];
  private readonly inquiry = new AbortController();
  private readonly appliedDeletions = new Set<string>();
  private readonly operationWatches = new Map<string, WatchHandle & { roundId: string }>();
  private readonly attempts = new Map<string, ClientAttempt>();
  private view: SessionRunView;
  private exec: { controller: AbortController; operation: PendingOperation; run_id?: string; attempt?: ClientAttempt } | null = null;
  private steering: AbortController | null = null;
  private confirm: AbortController | null = null;
  private confirmWatch: WatchHandle | null = null;
  private confirmDelay = RUN_POLL_MS;
  private watch: (WatchHandle & { roundId?: string }) | null = null;
  private generation = 0;
  private initialized = false;
  private removed = false;

  constructor(sessionId: string, isDraft: boolean) {
    this.sessionId = sessionId;
    this.view = {
      persistent: !isDraft, history: isDraft ? "loaded" : "loading", rounds: [], operations: [],
      busy: false, ready: isDraft && pendingExecOperation(readLedger(sessionId)) === undefined,
      confirmations: [], proposals: [], confirming: false, stoppingRoundId: null,
    };
  }

  subscribe = (listener: () => void): (() => void) => {
    this.listeners.add(listener);
    return () => this.listeners.delete(listener);
  };
  snapshot = (): SessionRunView => this.view;

  // Low-frequency observability subscription (skips message_update chunks)
  subscribeObservability = (listener: () => void): (() => void) => {
    this.obsListeners.add(listener);
    return () => this.obsListeners.delete(listener);
  };
  observabilitySnapshot = (): OverviewRoundSummary[] => this.obsCache;

  private emitObservability(): void {
    this.obsCache = summarizeRounds(this.view.rounds);
    for (const l of [...this.obsListeners]) l();
  }

  mount = (isDraft: boolean): void => {
    if (!isDraft) selectSession(this.sessionId);
    if (this.initialized) return;
    this.initialized = true;
    this.setOperations(readLedger(this.sessionId));
    if (isDraft) this.applyHistory(null, "initial");
    else this.loadHistory(this.inquiry.signal, "initial");
  };

  dispose(): void {
    this.removed = true;
    this.stopWatch(); this.stopOperationWatches(); this.stopConfirmWatch();
    this.exec?.controller.abort(); this.exec = null;
    this.steering?.abort(); this.steering = null;
    this.confirm?.abort(); this.confirm = null;
    this.inquiry.abort(); this.attempts.clear();
    forgetConfirmationLedger(this.sessionId);
    this.listeners.clear();
    this.obsListeners.clear();
  }

  private emit(): void { for (const l of [...this.listeners]) l(); }
  private patch(change: Partial<SessionRunView>): void { this.view = { ...this.view, ...change }; this.emit(); }
  private setRounds(rounds: ReActRound[]): void { this.patch({ rounds }); this.settleStopping(); }
  private setOperations(operations: PendingOperation[]): void { this.patch({ operations }); }
  private update(id: string, change: (r: ReActRound) => ReActRound): void {
    this.setRounds(this.view.rounds.map((r) => (r.id === id ? change(r) : r)));
  }
  private makeOp(kind: PendingOperation["kind"], request: string, attachments: AttachmentDraft[], run_id: string | null = null, target_entry_id?: string): PendingOperation {
    return {
      operation_id: crypto.randomUUID(), session_id: this.sessionId, kind, run_id, request, attachments,
      created_at: Date.now(), ...(target_entry_id !== undefined ? { target_entry_id } : {}),
    };
  }
  private forgetConfirmationOp(opId: string): void {
    updateConfirmationLedger(this.sessionId, (list) => list.filter((x) => x.request.operation_id !== opId));
  }

  private trackAttempt(a: ClientAttempt): void { this.attempts.set(a.client_attempt_id, a); }
  private reportAttempt(attempt: ClientAttempt, keepalive = false): void {
    if (attempt.terminal_kind === null || this.removed) return;
    if (attempt.reporting) { attempt.pending_report = true; return; }
    const body = clientAttemptBody(attempt);
    if (body === null) return;
    attempt.reporting = true;
    void postClientAttempt(body, keepalive).then(
      () => this.attempts.delete(attempt.client_attempt_id),
      (failure: unknown) => {
        attempt.reporting = false;
        if (isPermanentAttemptRejection(failure)) { this.attempts.delete(attempt.client_attempt_id); return; }
        if (attempt.pending_report) { attempt.pending_report = false; this.reportAttempt(attempt, keepalive); }
      },
    );
  }
  private flushAttempts(operationId?: string): void {
    for (const a of this.attempts.values())
      if (a.terminal_kind !== null && (operationId === undefined || a.operation_id === operationId)) this.reportAttempt(a);
  }
  private confirmAttempts(runId: string, operationId?: string): void {
    for (const a of this.attempts.values()) {
      if (a.run_id !== runId && (operationId === undefined || a.operation_id !== operationId)) continue;
      if (a.run_id === null) a.run_id = runId;
      if (a.terminal_kind === null) settleClientAttempt(a, "unknown", performance.now(), false);
    }
    this.flushAttempts();
  }
  settleForUnload(): void {
    for (const a of this.attempts.values()) { settleClientAttempt(a, "unknown", performance.now(), false); this.reportAttempt(a, true); }
  }

  private settleStopping(): void {
    const id = this.view.stoppingRoundId;
    if (id !== null && !isRoundActive(this.view.rounds.find((r) => r.id === id))) this.patch({ stoppingRoundId: null });
  }
  private stopWatch(): void { clearWatch(this.watch); this.watch = null; }
  private stopConfirmWatch(): void { clearWatch(this.confirmWatch); this.confirmWatch = null; }
  private stopOperationWatch(opId: string): void { clearWatch(this.operationWatches.get(opId)); this.operationWatches.delete(opId); }
  private stopOperationWatches(): void { for (const id of [...this.operationWatches.keys()]) this.stopOperationWatch(id); }
  private stopOperationWatchesForRound(roundId: string): void {
    for (const [id, w] of [...this.operationWatches]) if (w.roundId === roundId) this.stopOperationWatch(id);
  }

  private applyHistory(history: SessionHistoryWire | null, mode: "initial" | "refresh"): void {
    const recovery = reconcileLedger(history, readLedger(this.sessionId));
    const confirmed = new Set(recovery.accepted);
    this.setRounds(mode === "refresh" ? mergeHistoryRounds(this.view.rounds, recovery.rounds, confirmed) : recovery.rounds);
    if (confirmed.size > 0) this.setOperations(updateLedger(this.sessionId, (list) => list.filter((x) => !confirmed.has(x.operation_id))));
    this.patch({ ready: !(recovery.watch.length > 0 || recovery.query.some((x) => x.operation.kind !== "steering")) });
    for (const item of recovery.watch) this.watchRun(item.roundId, item.runId);
    for (const item of recovery.query) this.confirmOperation(item.roundId, item.operation);
    this.applyConfirmations(history);
    this.flushAttempts();
  }

  private loadHistory(signal: AbortSignal, mode: "initial" | "refresh"): void {
    if (this.exec !== null) return;
    const generation = ++this.generation;
    if (mode === "initial") this.patch({ history: "loading" });
    void readSessionHistory(this.sessionId, signal).then(
      (history) => {
        if (this.removed || signal.aborted || generation !== this.generation) return;
        this.applyHistory(history, mode);
        this.patch({ history: "loaded", error: undefined });
        this.emitObservability();
        if (mode === "refresh") {
          void queryClient.invalidateQueries({ queryKey: ["sessions"] });
          invalidateSessionObservability(this.sessionId);
        }
      },
      (failure: unknown) => {
        if (this.removed || signal.aborted || generation !== this.generation) return;
        this.patch({ history: "failed", ready: false, error: failure instanceof Error ? failure.message : "会话历史读取失败。" });
      },
    );
  }

  private attachRun(roundId: string, run: RunSnapshot): void {
    this.update(roundId, (r) => ({ ...r, run_id: run.run_id, request_entry_id: run.request_entry_id, ...mergeRunTimes(r, run) }));
  }
  private roundSettled(roundId: string): boolean {
    const r = this.view.rounds.find((x) => x.id === roundId);
    return r !== undefined && !isRoundActive(r);
  }

  private watchRun(roundId: string, runId: string): void {
    this.stopWatch();
    this.patch({ ready: false });
    const signal = this.inquiry.signal;
    const watch: WatchHandle & { roundId: string } = { roundId, delay: RUN_POLL_MS };
    this.watch = watch;
    const active = () => !this.removed && !signal.aborted && this.watch === watch;
    const retryLater = (delay = RUN_POLL_MS) => {
      if (!active()) return;
      watch.delay = Math.min(delay, OPERATION_POLL_MAX_MS);
      watch.timer = setTimeout(poll, watch.delay);
    };
    const poll = (): void => {
      if (!active()) return;
      if (this.roundSettled(roundId)) { this.stopWatch(); this.stopOperationWatchesForRound(roundId); return; }
      void getRun(this.sessionId, runId, signal).then(
        (run) => {
          if (!active()) return;
          this.attachRun(roundId, run);
          if (run.status === "running") { retryLater(); return; }
          this.update(roundId, (r) => concludeReActRound(r, run.status, runErrorMessage(run)));
          this.stopWatch(); this.stopOperationWatchesForRound(roundId);
          this.patch({ stoppingRoundId: null });
          this.confirmAttempts(run.run_id);
          invalidateSessionObservability(this.sessionId);
          this.loadHistory(signal, "refresh");
        },
        (failure: unknown) => {
          if (!active()) return;
          const op = failure instanceof ReActHttpError && failure.http_status === 404
            ? this.view.operations.find((x) => x.run_id === runId && x.kind !== "steering") : undefined;
          if (op === undefined) { retryLater(watch.delay * 2); return; }
          void getOperation(this.sessionId, op.operation_id, signal).then(
            (probe) => {
              if (!active()) return;
              if (!probe.accepted || probe.run === null) { retryLater(watch.delay * 2); return; }
              if (probe.run.status === "running" && probe.run.run_id === runId) {
                this.settleRun(roundId, op.operation_id, probe.run);
                retryLater(watch.delay * 2); return;
              }
              this.stopWatch();
              this.resolveRun(roundId, op, probe.run);
            },
            (probe: unknown) => {
              if (!active()) return;
              if (isExpiredOperation(probe)) this.expireOperation(roundId, op);
              else retryLater(watch.delay * 2);
            },
          );
        },
      );
    };
    poll();
  }

  private confirmOperation(roundId: string, operation: PendingOperation): void {
    const signal = this.inquiry.signal;
    const opId = operation.operation_id;
    if (this.removed || signal.aborted || this.exec?.operation.operation_id === opId || this.operationWatches.has(opId)) return;
    const watch: WatchHandle & { roundId: string } = { roundId, delay: RUN_POLL_MS };
    this.operationWatches.set(opId, watch);
    const active = () => !this.removed && !signal.aborted && this.operationWatches.get(opId) === watch;
    const schedule = () => {
      if (!active()) return;
      watch.delay = Math.min(watch.delay * 2, OPERATION_POLL_MAX_MS);
      watch.timer = setTimeout(poll, watch.delay);
    };
    const poll = (): void => {
      if (!active()) return;
      if (this.exec?.operation.operation_id === opId || !this.view.operations.some((x) => x.operation_id === opId)) {
        this.stopOperationWatch(opId); return;
      }
      void getOperation(this.sessionId, opId, signal).then(
        (result) => {
          if (!active()) return;
          if (!result.accepted) { schedule(); return; }
          this.stopOperationWatch(opId);
          if (result.kind === "steering") { if (result.steering !== null) this.applySteering(watch.roundId, operation, result.steering); return; }
          if (result.run !== null) this.resolveRun(watch.roundId, operation, result.run);
        },
        (failure: unknown) => {
          if (!active()) return;
          if (isExpiredOperation(failure)) { this.stopOperationWatch(opId); this.expireOperation(watch.roundId, operation); return; }
          schedule();
        },
      );
    };
    poll();
  }

  private setConfirmations(confirmations: ConfirmationAttempt[]): void {
    this.patch({ confirmations, confirming: confirmationOccupying(confirmations) });
  }
  private scheduleConfirmPoll(): void {
    if (this.removed) return;
    this.stopConfirmWatch();
    const watch: WatchHandle = { delay: this.confirmDelay };
    this.confirmWatch = watch;
    watch.timer = setTimeout(() => { if (!this.removed && this.confirmWatch === watch) this.verifyConfirmations(); }, watch.delay);
    this.confirmDelay = Math.min(this.confirmDelay * 2, OPERATION_POLL_MAX_MS);
  }
  private probeOriginal(operationId: string, onMissing?: () => void): void {
    if (this.removed) return;
    const watch = this.confirmWatch ?? { delay: this.confirmDelay };
    this.confirmWatch = watch;
    const signal = this.inquiry.signal;
    void getSaveConfirmation(this.sessionId, operationId, signal).then(
      (op) => { if (!this.removed && this.confirmWatch === watch && !signal.aborted) this.settleConfirmation(op); },
      (failure: unknown) => {
        if (this.removed || this.confirmWatch !== watch || signal.aborted) return;
        if (isConfirmationNotFound(failure)) { onMissing?.(); return; }
        this.scheduleConfirmPoll();
      },
    );
  }
  private verifyConfirmations(): void {
    const attempt = this.view.confirmations.find((x) => x.phase === "pending" || x.phase === "processing");
    this.stopConfirmWatch();
    if (attempt !== undefined) this.probeOriginal(attempt.request.operation_id, () => this.scheduleConfirmPoll());
  }
  private settleConfirmation(operation: SaveConfirmationOperationWire): void {
    this.stopConfirmWatch();
    this.setConfirmations(applyConfirmationOperation(this.view.confirmations, operation));
    if (operation.status === "processing") { this.confirmDelay = RUN_POLL_MS; this.scheduleConfirmPoll(); return; }
    this.forgetConfirmationOp(operation.operation_id);
    if (operation.status === "saved") {
      const key = operation.business_kind === "profile" ? ["profile"] : operation.business_kind === "plan" ? PLAN_QUERY_KEY : WORKOUT_QUERY_KEY;
      void queryClient.invalidateQueries({ queryKey: key });
      void queryClient.invalidateQueries({ queryKey: ["sessions"] });
    }
    if (this.view.persistent) this.loadHistory(this.inquiry.signal, "refresh");
  }
  private dropConfirmation(operationId: string): void {
    this.stopConfirmWatch();
    this.forgetConfirmationOp(operationId);
    this.setConfirmations(removeConfirmationAttempt(this.view.confirmations, operationId));
  }
  private keepConfirmationUnknown(request: SaveConfirmationRequestWire, notice: string): void {
    this.setConfirmations(upsertConfirmationAttempt(this.view.confirmations, { session_id: this.sessionId, request, phase: "pending", operation: null, notice }));
  }
  private dispatchConfirmation(request: SaveConfirmationRequestWire): void {
    const controller = new AbortController();
    this.confirm = controller; this.confirmDelay = RUN_POLL_MS; this.stopConfirmWatch();
    this.patch({ ready: false, error: undefined });
    void postSaveConfirmation(this.sessionId, request, controller.signal).then(
      (op) => {
        if (this.removed || this.confirm !== controller || controller.signal.aborted) return;
        this.confirm = null; this.settleConfirmation(op);
      },
      (failure: unknown) => {
        if (this.removed || this.confirm !== controller) return;
        this.confirm = null; this.rejectConfirmation(request, failure);
      },
    );
  }
  private rejectConfirmation(request: SaveConfirmationRequestWire, failure: unknown): void {
    const message = failure instanceof Error ? failure.message : "确认保存结果未知。";
    if (isExpiredOperation(failure)) {
      this.dropConfirmation(request.operation_id);
      if (this.view.persistent) this.loadHistory(this.inquiry.signal, "refresh");
      return;
    }
    this.keepConfirmationUnknown(request, message);
    if (failureOutcome(failure) !== "rejected") { this.verifyConfirmations(); return; }
    this.probeOriginal(request.operation_id, () => {
      this.dropConfirmation(request.operation_id);
      this.patch({ error: message, ready: true });
    });
  }
  private applyConfirmations(history: SessionHistoryWire | null): void {
    const covered = new Set((history?.confirmations ?? []).map((x) => x.operation_id));
    const stored = readConfirmationLedger(this.sessionId);
    const unresolved = stored.filter((x) => !covered.has(x.request.operation_id));
    if (unresolved.length !== stored.length) updateConfirmationLedger(this.sessionId, () => unresolved);
    let list = this.view.confirmations.filter((x) => !covered.has(x.request.operation_id));
    for (const item of unresolved) {
      if (!list.some((x) => x.request.operation_id === item.request.operation_id)) list = upsertConfirmationAttempt(list, attemptFromLedger(item));
    }
    this.patch({ proposals: history?.pending_proposals ?? [], confirmations: list, confirming: confirmationOccupying(list) });
    if (list.some((x) => x.phase === "pending" || x.phase === "processing")) this.verifyConfirmations();
  }

  confirmProposal = (kind: ConfirmationBusinessKindWire, proposalId: string, displayEntryId: string): void => {
    if (!this.view.persistent || !this.view.ready || this.view.busy || this.view.confirming || this.view.stoppingRoundId !== null || this.exec !== null || this.confirm !== null) return;
    if (!this.view.proposals.some((x) => x.business_kind === kind && x.proposal_id === proposalId && x.display_entry_id === displayEntryId && x.status === "pending")) return;
    const displayed = this.view.rounds.some((r) => r.entries.some((e) =>
      e.kind === "tool" && e.entry_id === displayEntryId &&
      (kind === "profile" ? e.profile?.proposal_id === proposalId : kind === "workout" ? e.workout?.proposal_id === proposalId : e.plan?.proposal_id === proposalId)));
    if (!displayed) return;
    const request = newConfirmationRequest(kind, proposalId, displayEntryId);
    updateConfirmationLedger(this.sessionId, (list) => [...list, { session_id: this.sessionId, request }]);
    this.setConfirmations(upsertConfirmationAttempt(this.view.confirmations, { session_id: this.sessionId, request, phase: "pending", operation: null }));
    this.dispatchConfirmation(request);
  };

  retryConfirmation = (operationId: string): void => {
    const attempt = this.view.confirmations.find((x) => x.request.operation_id === operationId);
    if (!attempt || this.exec !== null || this.confirm !== null || this.view.stoppingRoundId !== null || !this.view.persistent) return;
    this.stopConfirmWatch();
    this.keepConfirmationUnknown(attempt.request, "正在重试原确认请求。");
    this.dispatchConfirmation(attempt.request);
  };

  private settleRun(roundId: string, operationId: string, run: RunSnapshot): void {
    this.attachRun(roundId, run);
    if (run.status === "running") return;
    this.stopOperationWatch(operationId); this.stopOperationWatchesForRound(roundId);
    this.setOperations(forgetOperation(this.sessionId, operationId));
    this.update(roundId, (r) => concludeReActRound(r, run.status, runErrorMessage(run)));
    if (this.view.stoppingRoundId === roundId) this.patch({ stoppingRoundId: null });
    this.stopWatch();
    this.confirmAttempts(run.run_id, operationId);
    this.emitObservability();
    invalidateSessionObservability(this.sessionId);
  }
  private resolveRun(roundId: string, operation: PendingOperation, run: RunSnapshot): void {
    this.stopOperationWatch(operation.operation_id);
    if (operation.kind === "edit" || operation.kind === "regenerate") this.acceptExec(operation, run.run_id, run.request_entry_id);
    if (run.status === "running") {
      this.setOperations(attachOperationRun(this.sessionId, operation.operation_id, run.run_id, run.request_entry_id));
      this.settleRun(roundId, operation.operation_id, run);
      this.watchRun(roundId, run.run_id); return;
    }
    this.settleRun(roundId, operation.operation_id, run);
    if (this.view.persistent) this.loadHistory(this.inquiry.signal, "refresh");
  }

  private applySteering(roundId: string, operation: PendingOperation | undefined, snapshot: SteeringSnapshot): void {
    const opId = operation?.operation_id;
    let settled = false;
    this.setRounds(this.view.rounds.map((round) => {
      if (round.id !== roundId) return round;
      const pruned = opId === undefined || snapshot.steering_id === opId ? round : {
        ...round, entries: round.entries.filter((e) => !(e.kind === "user" && e.id === opId)),
      };
      const next = applySteeringStatus(
        pruned, { ...snapshot, operation_id: opId }, operation?.request,
        snapshot.attachments !== undefined ? retainedAttachmentDrafts(snapshot.attachments) : operation?.attachments,
      );
      const entry = next.entries.find((e) => e.kind === "user" && e.id === snapshot.steering_id);
      settled = entry !== undefined && entry.kind === "user" && entry.steering !== undefined && entry.steering.status !== "pending";
      return opId === undefined ? next : resolveReActPending(next, opId);
    }));
    if (opId === undefined) return;
    if (settled) { this.stopOperationWatch(opId); this.setOperations(forgetOperation(this.sessionId, opId)); }
    else this.setOperations(updateLedger(this.sessionId, (list) => list.map((x) => x.operation_id === opId ? { ...x, steering_id: snapshot.steering_id } : x)));
  }

  private querySteering(roundId: string, steeringId: string, operation: PendingOperation | undefined): void {
    if (operation !== undefined) { this.confirmOperation(roundId, operation); return; }
    void readSessionHistory(this.sessionId, this.inquiry.signal).then(
      (history) => {
        if (this.removed) return;
        const record = history.steering.find((x) => x.steering_id === steeringId);
        if (record === undefined) { this.patch({ error: "未能确认 Steering 状态。" }); return; }
        this.patch({ error: undefined });
        this.applySteering(roundId, undefined, record);
      },
      () => { if (!this.removed) this.patch({ error: "Steering 状态查询失败，保持未确认。" }); },
    );
  }

  private ensureSession(title: string): Promise<SessionOutcome> {
    if (this.view.persistent) return Promise.resolve({ state: "created" });
    return createSession({ session_id: this.sessionId, title }, this.inquiry.signal).then(
      (): SessionOutcome => {
        if (!this.removed) {
          confirmDraftCreated(this.sessionId);
          this.patch({ persistent: true, history: "loaded" });
          void queryClient.cancelQueries({ queryKey: ["sessions"] }, { revert: false })
            .then(() => queryClient.invalidateQueries({ queryKey: ["sessions"] }));
        }
        return { state: "created" };
      },
      (failure: unknown): SessionOutcome => ({
        state: failureOutcome(failure) === "rejected" ? "rejected" : "unknown",
        message: failureMessage(failure, "创建会话结果未知。"),
      }),
    );
  }

  private acceptExec(operation: PendingOperation, runId: string, requestEntryId: string): void {
    if (this.appliedDeletions.has(operation.operation_id)) return;
    this.appliedDeletions.add(operation.operation_id);
    this.generation += 1;
    const { kept, target } = pruneFrom(this.view.rounds.filter((r) => r.id !== operation.operation_id), operation.target_entry_id ?? "");
    const entries: ReActEntry[] = operation.kind === "edit"
      ? [{ kind: "user", id: operation.operation_id, request: operation.request, ...attachmentDisplay(operation.attachments) }]
      : target !== undefined ? [target] : [];
    this.setRounds([...kept, { id: operation.operation_id, entries, status: "running", run_id: runId, request_entry_id: requestEntryId }]);
  }

  private beginExec(operation: PendingOperation, endpoint: string, onSettle?: (accepted: boolean) => void, attempt?: ClientAttempt): void {
    const current = { controller: new AbortController(), operation, run_id: undefined as string | undefined, attempt };
    this.exec = current; this.generation += 1;
    this.stopWatch(); this.stopOperationWatch(operation.operation_id);
    this.update(operation.operation_id, resumeReActRound);
    this.patch({ busy: true, ready: false, stoppingRoundId: null, error: undefined });
    const attachments = attachmentInputs(operation.attachments);
    const body: ReActRunBody | EditRunBody | RegenerateRunBody =
      operation.kind === "edit" ? { session_id: operation.session_id, operation_id: operation.operation_id, target_entry_id: operation.target_entry_id ?? "", request: operation.request, ...(operation.legacy_edit ? {} : { attachments }) }
        : operation.kind === "regenerate" ? { session_id: operation.session_id, operation_id: operation.operation_id, target_entry_id: operation.target_entry_id ?? "" }
        : { session_id: operation.session_id, operation_id: operation.operation_id, request: operation.request, attachments };
    void runReActStream(
      body,
      (event) => {
        if (this.removed || this.exec !== current) return;
        try { this.update(operation.operation_id, (r) => applyReActEvent(r, event)); }
        catch (error) {
          if (current.attempt !== undefined) { settleClientAttempt(current.attempt, "unknown", performance.now()); this.reportAttempt(current.attempt); }
          throw error;
        }
        if (current.attempt !== undefined) {
          const now = performance.now();
          observeFirstText(current.attempt, event, now);
          if (event.event === "done") settleClientAttempt(current.attempt, "completed", now);
          else if (event.event === "error") settleClientAttempt(current.attempt, event.data.status, now);
          if (current.attempt.terminal_kind !== null) this.reportAttempt(current.attempt);
        }
        if (event.event === "done" || event.event === "error") {
          this.exec = null;
          this.stopOperationWatchesForRound(operation.operation_id);
          this.patch({ busy: false, ready: true, stoppingRoundId: null });
          this.setOperations(forgetRunOperations(this.sessionId, current.run_id ?? ""));
          this.emitObservability();
          invalidateSessionObservability(this.sessionId);
          if (this.view.persistent) this.loadHistory(this.inquiry.signal, "refresh");
        } else if (OBSERVABILITY_EVENTS.has(event.event)) {
          this.emitObservability();
          if (event.event === "compaction_end") invalidateSessionObservability(this.sessionId);
        }
      },
      current.controller.signal,
      (headers) => {
        if (this.removed || this.exec !== current) return;
        current.run_id = headers.run_id;
        if (current.attempt !== undefined) current.attempt.run_id = headers.run_id;
        if (operation.kind === "edit" || operation.kind === "regenerate") this.acceptExec(operation, headers.run_id, headers.request_entry_id);
        this.update(operation.operation_id, (r) => ({ ...r, run_id: headers.run_id, request_entry_id: headers.request_entry_id }));
        this.setOperations(attachOperationRun(this.sessionId, operation.operation_id, headers.run_id, headers.request_entry_id));
        void queryClient.invalidateQueries({ queryKey: ["sessions"] });
        this.emitObservability();
        this.patch({ ready: true });
        onSettle?.(true);
      },
      endpoint,
    ).then(
      (repeat) => {
        if (repeat === null || this.exec !== current) return;
        this.exec = null; this.patch({ busy: false });
        if (current.attempt !== undefined) {
          current.attempt.run_id = repeat.run_id;
          settleClientAttempt(current.attempt, "unknown", performance.now(), false);
          this.reportAttempt(current.attempt);
        }
        this.handleRepeat(operation, repeat);
        onSettle?.(true);
      },
      (failure: unknown) => {
        if (this.exec !== current) return;
        this.exec = null; this.patch({ busy: false });
        if (current.attempt !== undefined) {
          const action = streamFailureAction(failure);
          if (action.report && action.kind !== null) { settleClientAttempt(current.attempt, action.kind, performance.now()); this.reportAttempt(current.attempt); }
          else if (!action.report) this.attempts.delete(current.attempt.client_attempt_id);
        }
        const label = operation.kind === "edit" ? "编辑" : operation.kind === "regenerate" ? "重新生成" : "发送";
        this.handleFailure(operation.operation_id, operation, failure, label, current.run_id);
        onSettle?.(false);
      },
    );
  }

  private dispatchSend(operation: PendingOperation, startedAt = performance.now()): void {
    const attempt = startClientAttempt(this.sessionId, operation.operation_id, startedAt);
    this.trackAttempt(attempt);
    const title = draftSessionTitle(operation.request, operation.attachments);
    if (!this.view.persistent) retainDraftTitle(this.sessionId, title);
    void this.ensureSession(title).then((outcome) => {
      if (this.removed) return;
      if (outcome.state === "created") { this.beginExec(operation, EXEC_ENDPOINT.send, undefined, attempt); return; }
      this.attempts.delete(attempt.client_attempt_id);
      this.patch({ error: outcome.message });
      if (outcome.state === "rejected") {
        this.stopOperationWatch(operation.operation_id);
        this.setOperations(forgetOperation(this.sessionId, operation.operation_id));
        this.update(operation.operation_id, (r) => finishReActRound(resumeReActRound(r), "failed", outcome.message));
        this.patch({ ready: true, stoppingRoundId: null });
        return;
      }
      this.setOperations(rememberOperation(this.sessionId, operation));
      this.update(operation.operation_id, (r) => ({ ...withPending(r, operation), status: "unknown" }));
      this.patch({ ready: false });
      this.confirmOperation(operation.operation_id, operation);
    });
  }

  private dispatchSteering(roundId: string, operation: PendingOperation): Promise<boolean> {
    if (operation.run_id === null) { this.patch({ error: "缺少 Steering 目标运行。" }); return Promise.resolve(false); }
    const controller = new AbortController();
    this.steering = controller;
    return submitSteering(
      operation.run_id,
      { session_id: operation.session_id, operation_id: operation.operation_id, message: operation.request, attachments: attachmentInputs(operation.attachments) },
      controller.signal,
    ).then(
      (received) => {
        if (this.removed || this.steering !== controller) return true;
        this.steering = null; this.applySteering(roundId, operation, received); return true;
      },
      (failure: unknown) => {
        if (this.removed || this.steering !== controller) return true;
        this.steering = null; this.handleFailure(roundId, operation, failure, "Steering 提交");
        return failureOutcome(failure) !== "rejected";
      },
    );
  }

  private keepUnknown(roundId: string, operation: PendingOperation): void {
    this.setOperations(rememberOperation(this.sessionId, operation));
    if (this.view.rounds.some((r) => r.id === roundId)) {
      this.update(roundId, (r) => (operation.kind === "send" ? { ...withPending(r, operation), status: "unknown" } : withPending(r, operation)));
      return;
    }
    this.setRounds([...this.view.rounds, operationRound(operation)]);
  }
  private expireOperation(roundId: string, operation: PendingOperation): void {
    this.stopOperationWatch(operation.operation_id);
    this.setOperations(forgetOperation(this.sessionId, operation.operation_id));
    this.setRounds(this.view.rounds.filter((r) => r.id !== roundId));
    if (this.watch?.roundId === roundId) this.stopWatch();
    this.patch({ error: undefined, ready: false });
    if (this.view.persistent) this.loadHistory(this.inquiry.signal, "refresh");
  }
  private handleFailure(roundId: string, operation: PendingOperation, failure: unknown, label: string, runId?: string): void {
    if (this.removed) return;
    if (isExpiredOperation(failure)) { this.expireOperation(roundId, operation); return; }
    const message = failureMessage(failure, `${label}结果未知。`);
    if (failureOutcome(failure) === "rejected") {
      this.stopOperationWatch(operation.operation_id);
      this.setOperations(forgetOperation(this.sessionId, operation.operation_id));
      this.patch({ error: message });
      if (operation.kind === "send") this.update(roundId, (r) => finishReActRound(r.status === "unknown" ? resumeReActRound(r) : r, "failed", message));
      else if (operation.kind === "edit" || operation.kind === "regenerate") this.setRounds(this.view.rounds.filter((r) => r.id !== roundId));
      if (operation.kind !== "steering" || (this.exec === null && this.watch === null && this.view.stoppingRoundId === null)) {
        this.patch({ ready: true, stoppingRoundId: null });
      }
      return;
    }
    this.keepUnknown(roundId, operation);
    this.patch({ error: `${label}结果未知，可显式重试。`, ready: false });
    const knownRun = runId ?? (operation.kind === "steering" ? null : operation.run_id);
    if (knownRun !== null && knownRun !== undefined) this.watchRun(roundId, knownRun);
    else this.confirmOperation(roundId, operation);
  }
  private handleRepeat(operation: PendingOperation, repeat: SendRunRepeatWire): void {
    if (this.removed) return;
    if (operation.kind === "edit" || operation.kind === "regenerate") this.acceptExec(operation, repeat.run_id, repeat.request_entry_id);
    this.resolveRun(operation.operation_id, operation, repeat);
    if (repeat.status !== "running") return;
    this.update(operation.operation_id, (r) => ({ ...withPending(r, { ...operation, run_id: repeat.run_id }), status: "unknown" }));
    this.patch({ ready: false, error: "该操作已受理，运行仍在执行。" });
  }
  private canStartRun(): boolean {
    const ok = hasValidProviderConfig(queryClient.getQueryData<ProviderStatusWire>(PROVIDER_QUERY_KEY));
    if (!ok) this.patch({ error: NO_VALID_MODEL_CONFIG });
    return ok;
  }

  editMessage = (entryId: string, text: string, attachments: AttachmentDraft[]): Promise<boolean> => {
    if (!this.view.ready || this.view.busy || this.view.confirming || !canSubmitChatInput(text, attachments, []) || !this.canStartRun()) return Promise.resolve(false);
    this.patch({ error: undefined });
    const op = this.makeOp("edit", text, attachments, null, entryId);
    this.setOperations(rememberOperation(this.sessionId, op));
    return new Promise<boolean>((resolve) => this.beginExec(op, EXEC_ENDPOINT.edit, resolve));
  };
  regenerateMessage = (entryId: string): void => {
    if (!this.view.ready || this.view.busy || this.view.confirming || !this.canStartRun()) return;
    this.patch({ error: undefined });
    const op = this.makeOp("regenerate", "", [], null, entryId);
    this.setOperations(rememberOperation(this.sessionId, op));
    this.beginExec(op, EXEC_ENDPOINT.regenerate);
  };
  withdraw = (roundId: string, steeringId: string): void => {
    const round = this.view.rounds.find((r) => r.id === roundId);
    const entry = round?.entries.find((e) => e.id === steeringId && e.kind === "user");
    if (!round?.run_id || entry?.kind !== "user" || entry.steering?.status !== "pending") return;
    const op = entry.operation_id === undefined ? undefined : this.view.operations.find((x) => x.operation_id === entry.operation_id);
    this.patch({ error: undefined });
    void withdrawSteering(round.run_id, steeringId, { session_id: this.sessionId }, this.inquiry.signal).then(
      (res) => { if (!this.removed) this.applySteering(roundId, op, res); },
      (failure: unknown) => {
        if (this.removed) return;
        const conflict = failure instanceof ReActHttpError && failure.code === "steering_consumption_conflict";
        if (conflict || failureOutcome(failure) === "unknown") {
          this.patch({ error: conflict ? "Steering 消费已开始。" : "撤回结果未知，正在补查状态。" });
          this.querySteering(roundId, steeringId, op);
          return;
        }
        this.patch({ error: failure instanceof Error ? failure.message : "撤回失败。" });
      },
    );
  };
  retry = (roundId: string, operationId: string): void => {
    const op = this.view.operations.find((x) => x.operation_id === operationId);
    if (!op || this.view.retrying !== undefined || this.view.stoppingRoundId !== null) return;
    const startedAt = performance.now();
    this.stopOperationWatch(operationId);
    this.patch({ error: undefined, retrying: operationId });
    void getOperation(this.sessionId, operationId, this.inquiry.signal).then(
      (result) => {
        if (this.removed) return;
        this.patch({ retrying: undefined });
        if (result.accepted) {
          if (result.kind === "steering") { if (result.steering !== null) this.applySteering(roundId, op, result.steering); }
          else if (result.run !== null) this.resolveRun(roundId, op, result.run);
          return;
        }
        if (op.kind === "steering") void this.dispatchSteering(roundId, op);
        else if (op.kind === "send") this.dispatchSend(op, startedAt);
        else this.beginExec(op, EXEC_ENDPOINT[op.kind]);
      },
      (failure: unknown) => {
        if (this.removed) return;
        this.patch({ retrying: undefined });
        if (isExpiredOperation(failure)) { this.expireOperation(roundId, op); return; }
        this.patch({ error: "重试查询结果未知，保持未确认。" });
        this.confirmOperation(roundId, op);
      },
    );
  };
  stop = (): void => {
    const run = this.exec;
    if (run === null) return;
    if (run.attempt !== undefined) { settleClientAttempt(run.attempt, "cancelled", performance.now()); this.reportAttempt(run.attempt); }
    this.exec = null; run.controller.abort();
    this.patch({ busy: false, ready: false, error: undefined, stoppingRoundId: run.operation.operation_id });
    if (run.run_id !== undefined) { this.watchRun(run.operation.operation_id, run.run_id); return; }
    this.keepUnknown(run.operation.operation_id, run.operation);
    this.confirmOperation(run.operation.operation_id, run.operation);
  };
  reload = (): void => {
    if (!this.view.persistent || this.view.history === "loading" || this.exec !== null || this.view.stoppingRoundId !== null) return;
    this.stopWatch(); this.patch({ error: undefined, ready: false });
    this.loadHistory(this.inquiry.signal, "initial");
  };
  send = (request: string, attachments: AttachmentDraft[]): Promise<boolean> => {
    if (this.steering !== null || this.watch !== null || this.view.stoppingRoundId !== null || !canSubmitChatInput(request, attachments, unknownSteeringKeys(this.view.operations)))
      return Promise.resolve(false);
    this.patch({ error: undefined });
    const run = this.exec;
    if (run !== null) {
      if (run.run_id === undefined) return Promise.resolve(false);
      const op = this.makeOp("steering", request, attachments, run.run_id);
      this.setOperations(rememberOperation(this.sessionId, op));
      return this.dispatchSteering(run.operation.operation_id, op);
    }
    if (!this.view.ready || this.view.confirming || pendingExecOperation(this.view.operations) !== undefined || !this.canStartRun()) return Promise.resolve(false);
    const startedAt = performance.now();
    const op = this.makeOp("send", request, attachments);
    this.generation += 1; this.patch({ ready: false });
    this.setOperations(rememberOperation(this.sessionId, op));
    this.setRounds([...this.view.rounds, { id: op.operation_id, entries: [{ kind: "user", id: op.operation_id, request, ...attachmentDisplay(op.attachments) }], status: "running" }]);
    this.dispatchSend(op, startedAt);
    return Promise.resolve(true);
  };
}

class SessionRunRegistry {
  private readonly records = new Map<string, SessionRunRecord>();
  open(sessionId: string, isDraft: boolean): SessionRunRecord {
    const existing = this.records.get(sessionId);
    if (existing !== undefined) return existing;
    const created = new SessionRunRecord(sessionId, isDraft);
    this.records.set(sessionId, created);
    return created;
  }
  discard(sessionId: string): void {
    const record = this.records.get(sessionId);
    if (record === undefined) return;
    this.records.delete(sessionId);
    record.dispose();
  }
  settleForUnload(): void { for (const r of this.records.values()) r.settleForUnload(); }
}

const sessionRuns = new SessionRunRegistry();
if (typeof window !== "undefined") {
  window.addEventListener(SESSION_DELETED_EVENT, (e) => sessionRuns.discard((e as CustomEvent<string>).detail));
  window.addEventListener("pagehide", (e) => { if (!e.persisted) sessionRuns.settleForUnload(); });
}

export { sessionRuns };
