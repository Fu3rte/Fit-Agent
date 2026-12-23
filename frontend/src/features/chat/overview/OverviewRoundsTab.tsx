import { memo, useMemo, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { ChevronDown, ChevronRight, LocateFixed } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from "@/components/ui/collapsible";
import { getRunTrace, getSpanDetail } from "@/lib/api";
import type { TraceSpanWire } from "@/lib/contract";
import {
  formatDurationMs,
  formatInt,
  observabilityRunTraceKey,
  observabilitySpanDetailKey,
  type OverviewRoundSummary,
} from "./format";

const NODE_COLORS = {
  agent_run: "#2fb39a",
  turn: "#4f95d1",
  model: "#8b72be",
  tool: "#c29b58",
  compaction: "#d97757",
} as const;

interface TimelineNode {
  span: TraceSpanWire;
  children: TimelineNode[];
}

function buildTree(spans: TraceSpanWire[]): TimelineNode[] {
  const byId = new Map<number, TimelineNode>();
  const roots: TimelineNode[] = [];
  const sorted = [...spans].sort((a, b) => a.started_at - b.started_at || a.span_id - b.span_id);
  for (const s of sorted) byId.set(s.span_id, { span: s, children: [] });
  for (const s of sorted) {
    const node = byId.get(s.span_id)!;
    if (s.parent_span_id !== null && byId.has(s.parent_span_id)) {
      byId.get(s.parent_span_id)!.children.push(node);
    } else {
      roots.push(node);
    }
  }
  return roots;
}

function nodeLabel(span: TraceSpanWire, fallbackTurnIndex?: number): string {
  if (span.name === "tool") return `tool: ${span.attributes.tool_name ?? "tool"}`;
  if (span.name === "model") return span.attributes.response_model ?? span.attributes.model ?? "model";
  if (span.name === "turn") {
    const idx = span.attributes.turn_index ?? fallbackTurnIndex;
    return `turn #${idx !== null && idx !== undefined ? idx + 1 : "?"}`;
  }
  if (span.name === "compaction") return "compaction";
  return "agent_run";
}

function nodeRatio(durationMs: number | null | undefined, totalMs: number): number {
  if (typeof durationMs !== "number" || !Number.isFinite(durationMs) || durationMs <= 0 || totalMs <= 0) return 0;
  return Math.max(2, Math.min(100, (durationMs / totalMs) * 100));
}

const preClass =
  "max-h-48 max-w-full overflow-auto whitespace-pre-wrap break-words font-mono text-[11px] leading-relaxed text-foreground/90";

const KvRow = ({ label, value, destructive }: { label: string; value: string; destructive?: boolean }) => (
  <div className="flex min-w-0 items-start justify-between gap-2 font-mono text-[11px] tabular-nums">
    <span className="shrink-0 text-muted-foreground">{label}</span>
    <span className={`min-w-0 break-all text-right ${destructive ? "text-destructive" : "text-foreground"}`}>
      {value}
    </span>
  </div>
);

const MiniBar = ({ ratio, color }: { ratio: number; color: string }) => (
  <div className="mt-1.5 h-[3px] w-full overflow-hidden rounded-full bg-muted/80">
    {ratio > 0 && (
      <div
        className="h-full rounded-full transition-[width] duration-200"
        style={{ width: `${ratio}%`, backgroundColor: color }}
      />
    )}
  </div>
);

const Dot = ({ color }: { color: string }) => (
  <span
    aria-hidden
    className="relative z-10 size-2.5 shrink-0 rounded-full ring-[3px] ring-card"
    style={{ backgroundColor: color }}
  />
);

const LeafDetail = ({
  sessionId,
  runId,
  span,
  enabled,
}: {
  sessionId: string;
  runId?: string;
  span: TraceSpanWire;
  enabled: boolean;
}) => {
  const detailSupported = span.name === "tool" || span.name === "compaction";
  const detailQuery = useQuery({
    queryKey: observabilitySpanDetailKey(sessionId, runId ?? "", span.span_id),
    queryFn: ({ signal }) => getSpanDetail(sessionId, runId!, span.span_id, signal),
    enabled: enabled && detailSupported && Boolean(sessionId && runId),
    staleTime: 60_000,
  });

  const detail = detailQuery.data;

  if (span.name === "tool") {
    const a = span.attributes;
    const d = detail?.span_name === "tool" ? detail : undefined;
    const toolName = d?.tool_name ?? a.tool_name;
    const toolCallId = d?.tool_call_id ?? a.tool_call_id;
    const executionMs = d?.execution_ms ?? a.execution_ms;
    const postprocessMs = d?.postprocess_ms ?? a.postprocess_ms;
    const errorCode = d?.error_code ?? a.error_code ?? span.error_code;

    return (
      <div className="mt-2 min-w-0 space-y-2">
        <div className="space-y-1">
          {toolName && <KvRow label="tool_name" value={toolName} />}
          {toolCallId && <KvRow label="tool_call_id" value={toolCallId} />}
          {executionMs != null && <KvRow label="execution_ms" value={formatDurationMs(executionMs) ?? "-"} />}
          {postprocessMs != null && <KvRow label="postprocess_ms" value={formatDurationMs(postprocessMs) ?? "-"} />}
          {errorCode && <KvRow label="error_code" value={errorCode} destructive />}
        </div>

        {detailQuery.isLoading && <div className="font-mono text-[11px] text-muted-foreground">…</div>}
        {detailQuery.isError && <div role="alert" className="text-xs text-destructive">{detailQuery.error.message}</div>}

        {d && (
          <>
            {d.arguments != null && (
              <div className="min-w-0 space-y-1 border-t border-border/50 pt-1.5">
                <div className="font-mono text-[10px] text-muted-foreground">arguments</div>
                <pre className={preClass}>{JSON.stringify(d.arguments, null, 2)}</pre>
              </div>
            )}
            {d.output != null && (
              <div className="min-w-0 space-y-1 border-t border-border/50 pt-1.5">
                <div className="font-mono text-[10px] text-muted-foreground">output</div>
                <pre className={`${preClass} ${d.is_error ? "text-destructive" : ""}`}>
                  {d.output}
                </pre>
              </div>
            )}
          </>
        )}
      </div>
    );
  }

  if (span.name === "model") {
    const a = span.attributes;
    const stopReason = a.stop_reason;
    const firstTextMs = a.first_text_ms;
    const inputTokens = a.input_tokens;
    const outputTokens = a.output_tokens;

    return (
      <div className="mt-2 min-w-0 space-y-1">
        {stopReason && <KvRow label="stop_reason" value={stopReason} />}
        {firstTextMs != null && <KvRow label="model first_text_ms" value={formatDurationMs(firstTextMs) ?? "-"} />}
        {(inputTokens != null || outputTokens != null) && (
          <KvRow label="tokens" value={`${formatInt(inputTokens)} / ${formatInt(outputTokens)}`} />
        )}
      </div>
    );
  }

  if (span.name === "compaction") {
    const a = span.attributes;
    const d = detail?.span_name === "compaction" ? detail : undefined;
    const reason = d?.reason ?? a.reason;
    const tokensBefore = d?.tokens_before ?? a.tokens_before;
    const tokensAfter = d?.tokens_after ?? a.tokens_after;
    const summarizedCount = d?.summarized_entry_count;

    return (
      <div className="mt-2 min-w-0 space-y-2">
        <div className="space-y-1">
          {reason && <KvRow label="reason" value={reason} />}
          {(tokensBefore != null || tokensAfter != null) && (
            <KvRow label="tokens" value={`${formatInt(tokensBefore)} → ${formatInt(tokensAfter)}`} />
          )}
          {summarizedCount != null && (
            <KvRow label="summarized_entry_count" value={formatInt(summarizedCount)} />
          )}
        </div>

        {detailQuery.isLoading && <div className="font-mono text-[11px] text-muted-foreground">…</div>}
        {detailQuery.isError && <div role="alert" className="text-xs text-destructive">{detailQuery.error.message}</div>}

        {d?.summary && (
          <Collapsible defaultOpen={false} className="min-w-0 border-t border-border/50 pt-1.5">
            <CollapsibleTrigger asChild>
              <button
                type="button"
                className="group flex w-full min-w-0 items-center gap-1 text-left font-mono text-[10px] text-muted-foreground hover:text-foreground"
              >
                <ChevronRight aria-hidden className="size-3 shrink-0 transition-transform group-data-[state=open]:rotate-90" />
                <span>summary</span>
              </button>
            </CollapsibleTrigger>
            <CollapsibleContent className="pt-1.5">
              <pre className={preClass}>{d.summary}</pre>
            </CollapsibleContent>
          </Collapsible>
        )}
      </div>
    );
  }

  return null;
};

const StepItem = ({
  sessionId,
  runId,
  node,
  totalMs,
  enabled,
}: {
  sessionId: string;
  runId?: string;
  node: TimelineNode;
  totalMs: number;
  enabled: boolean;
}) => {
  const [open, setOpen] = useState(false);
  const { span } = node;
  const color = span.status === "failed" ? "var(--destructive)" : NODE_COLORS[span.name];
  const label = nodeLabel(span);
  const dur = formatDurationMs(span.duration_ms);
  const ratio = nodeRatio(span.duration_ms, totalMs);

  return (
    <div className="relative flex gap-2.5 pb-3 last:pb-0">
      <div className="flex w-2.5 shrink-0 flex-col items-center pt-[5px]">
        <Dot color={color} />
      </div>
      <div className="min-w-0 flex-1">
        <button
          type="button"
          onClick={() => setOpen((v) => !v)}
          className="flex w-full min-w-0 items-center justify-between gap-2 text-left hover:opacity-80"
        >
          <div className="flex min-w-0 items-center gap-1.5">
            <span className="truncate font-mono text-[12px] text-foreground">{label}</span>
            {span.name === "model" && (
              <span className="shrink-0 rounded bg-muted px-1.5 py-px font-mono text-[10px] leading-tight text-muted-foreground">
                LLM
              </span>
            )}
          </div>
          {dur && <span className="shrink-0 font-mono text-[11px] tabular-nums text-muted-foreground">{dur}</span>}
        </button>
        <MiniBar ratio={ratio} color={color} />
        {open && (
          <LeafDetail
            sessionId={sessionId}
            runId={runId}
            span={span}
            enabled={enabled}
          />
        )}
      </div>
    </div>
  );
};

const TurnItem = ({
  sessionId,
  runId,
  node,
  turnFallbackIndex,
  totalMs,
  enabled,
}: {
  sessionId: string;
  runId?: string;
  node: TimelineNode;
  turnFallbackIndex: number;
  totalMs: number;
  enabled: boolean;
}) => {
  const [open, setOpen] = useState(false);
  const { span, children } = node;
  const color = span.status === "failed" ? "var(--destructive)" : NODE_COLORS.turn;
  const dur = formatDurationMs(span.duration_ms);
  const ratio = nodeRatio(span.duration_ms, totalMs);
  const hasChildren = children.length > 0;

  return (
    <div className="relative flex gap-2.5 pb-3 last:pb-0">
      <div className="relative flex w-2.5 shrink-0 flex-col items-center pt-[5px]">
        <Dot color={color} />
        {open && hasChildren && (
          <span aria-hidden className="absolute top-[14px] bottom-0 w-px bg-border/80" />
        )}
      </div>
      <div className="min-w-0 flex-1">
        <button
          type="button"
          onClick={() => hasChildren && setOpen((v) => !v)}
          className="flex w-full min-w-0 items-center justify-between gap-2 text-left hover:opacity-80"
          disabled={!hasChildren}
        >
          <div className="flex min-w-0 items-center gap-1">
            {hasChildren && (
              open
                ? <ChevronDown aria-hidden className="size-3 shrink-0 text-muted-foreground" />
                : <ChevronRight aria-hidden className="size-3 shrink-0 text-muted-foreground" />
            )}
            <span className="truncate font-mono text-[12px] text-foreground">{nodeLabel(span, turnFallbackIndex)}</span>
          </div>
          {dur && <span className="shrink-0 font-mono text-[11px] tabular-nums text-muted-foreground">{dur}</span>}
        </button>
        <MiniBar ratio={ratio} color={color} />
        {open && hasChildren && (
          <div className="relative mt-3 pl-0.5">
            {children.map((child) => (
              <StepItem
                key={child.span.span_id}
                sessionId={sessionId}
                runId={runId}
                node={child}
                totalMs={totalMs}
                enabled={enabled}
              />
            ))}
          </div>
        )}
      </div>
    </div>
  );
};

const RunTimelineItem = ({
  sessionId,
  round,
  roundIndex,
  maxRunMs,
  enabled,
  onJump,
}: {
  sessionId: string;
  round: OverviewRoundSummary;
  roundIndex: number;
  maxRunMs: number;
  enabled: boolean;
  onJump: (target: { runId?: string; entryId?: string }) => void;
}) => {
  const [open, setOpen] = useState(false);
  const runId = round.run_id;

  const traceQuery = useQuery({
    queryKey: observabilityRunTraceKey(sessionId, runId ?? ""),
    queryFn: ({ signal }) => getRunTrace(sessionId, runId!, signal),
    enabled: enabled && open && Boolean(sessionId && runId),
    staleTime: 30_000,
  });

  const roots = useMemo(() => buildTree(traceQuery.data?.spans ?? []), [traceQuery.data?.spans]);
  const rootSpan = roots.find((r) => r.span.name === "agent_run");
  const childNodes = rootSpan ? rootSpan.children : roots;

  const fallbackDurMs = round.started_at != null && round.finished_at != null
    ? Math.max(0, round.finished_at - round.started_at)
    : undefined;
  const runDurMs = rootSpan?.span.duration_ms ?? fallbackDurMs;
  const runDurText = formatDurationMs(runDurMs);
  const totalForChildren = Math.max(1, runDurMs ?? maxRunMs);
  const runRatio = maxRunMs > 0 && runDurMs != null ? nodeRatio(runDurMs, maxRunMs) : (open ? 100 : 0);
  const dotColor = round.status === "failed" ? "var(--destructive)" : NODE_COLORS.agent_run;

  const hasContent = Boolean(runId) || round.live_turns.length > 0;

  return (
    <div className="group/run relative flex gap-2.5 pb-4 last:pb-0">
      <div className="relative flex w-2.5 shrink-0 flex-col items-center pt-[5px]">
        <Dot color={dotColor} />
        {open && hasContent && (
          <span aria-hidden className="absolute top-[14px] bottom-0 w-px bg-border/80" />
        )}
      </div>
      <div className="min-w-0 flex-1">
        <div className="flex min-w-0 items-center justify-between gap-2">
          <button
            type="button"
            onClick={() => hasContent && setOpen((v) => !v)}
            className="flex min-w-0 flex-1 items-center gap-1.5 text-left hover:opacity-80"
          >
            <span className="truncate font-mono text-[12px] text-foreground">
              {`agent_run #${roundIndex + 1}`}
            </span>
          </button>
          <div className="flex shrink-0 items-center gap-1">
            {runDurText && (
              <span className="font-mono text-[11px] tabular-nums text-muted-foreground">{runDurText}</span>
            )}
            <Button
              type="button"
              variant="ghost"
              size="icon"
              aria-label="定位到对话"
              className="size-5 opacity-0 transition-opacity group-hover/run:opacity-100 focus-visible:opacity-100"
              onClick={() => onJump({ runId, entryId: round.request_entry_id })}
            >
              <LocateFixed aria-hidden className="size-3" />
            </Button>
          </div>
        </div>
        <MiniBar ratio={runRatio} color={dotColor} />

        {open && (
          <div className="mt-3 min-w-0">
            {traceQuery.isLoading && (
              <div className="pb-2 font-mono text-[11px] text-muted-foreground">…</div>
            )}
            {traceQuery.isError && (
              <div role="alert" className="pb-2 text-xs text-destructive">{traceQuery.error.message}</div>
            )}
            {childNodes.length > 0 ? (
              <div>
                {childNodes.map((child, idx) =>
                  child.span.name === "turn" ? (
                    <TurnItem
                      key={child.span.span_id}
                      sessionId={sessionId}
                      runId={runId}
                      node={child}
                      turnFallbackIndex={idx}
                      totalMs={totalForChildren}
                      enabled={enabled}
                    />
                  ) : (
                    <StepItem
                      key={child.span.span_id}
                      sessionId={sessionId}
                      runId={runId}
                      node={child}
                      totalMs={totalForChildren}
                      enabled={enabled}
                    />
                  ),
                )}
              </div>
            ) : round.live_turns.length > 0 ? (
              <div>
                {round.live_turns.map((t, idx) => {
                  const color = t.status === "failed" ? "var(--destructive)" : NODE_COLORS.turn;
                  const liveDur = formatDurationMs(t.duration_ms);
                  return (
                    <div key={t.turn_id} className="relative flex gap-2.5 pb-3 last:pb-0">
                      <div className="flex w-2.5 shrink-0 flex-col items-center pt-[5px]">
                        <Dot color={color} />
                      </div>
                      <div className="min-w-0 flex-1">
                        <div className="flex items-center justify-between gap-2">
                          <span className="truncate font-mono text-[12px] text-foreground">
                            {`turn #${(t.turn_index ?? idx) + 1}`}
                          </span>
                          {liveDur && (
                            <span className="shrink-0 font-mono text-[11px] tabular-nums text-muted-foreground">
                              {liveDur}
                            </span>
                          )}
                        </div>
                        <MiniBar ratio={nodeRatio(t.duration_ms, totalForChildren)} color={color} />
                      </div>
                    </div>
                  );
                })}
              </div>
            ) : !traceQuery.isLoading && !traceQuery.isError ? (
              <div className="font-mono text-[11px] text-muted-foreground">trace 不可用</div>
            ) : null}
          </div>
        )}
      </div>
    </div>
  );
};

export const OverviewRoundsTab = memo(({
  sessionId,
  rounds,
  onJump,
  enabled,
}: {
  sessionId: string;
  rounds: OverviewRoundSummary[];
  onJump: (target: { runId?: string; entryId?: string }) => void;
  enabled: boolean;
}) => {
  const maxRunMs = useMemo(() => {
    let max = 0;
    for (const r of rounds) {
      if (r.started_at != null && r.finished_at != null) {
        const d = r.finished_at - r.started_at;
        if (d > max) max = d;
      }
    }
    return max;
  }, [rounds]);

  return (
    <div className="px-4 py-3.5">
      {rounds.length === 0 ? (
        <div className="py-4 text-center text-sm text-muted-foreground">暂无轮次</div>
      ) : (
        <div>
          {rounds.map((round, idx) => (
            <RunTimelineItem
              key={round.id}
              sessionId={sessionId}
              round={round}
              roundIndex={idx}
              maxRunMs={maxRunMs}
              enabled={enabled}
              onJump={onJump}
            />
          ))}
        </div>
      )}
    </div>
  );
});
