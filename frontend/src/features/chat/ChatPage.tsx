import { useCallback, useEffect, useMemo, useRef, useState, useSyncExternalStore } from "react";
import { useQuery } from "@tanstack/react-query";
import { useLocation, useNavigate } from "react-router-dom";
import { SquareMenu } from "lucide-react";
import ChatComposer from "./components/ChatComposer";
import ChatTranscript from "./components/ChatTranscript";
import { OverviewPanel } from "./OverviewPanel";
import { Button } from "@/components/ui/button";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { cn } from "@/lib/utils";
import { NO_VALID_MODEL_CONFIG, hasValidProviderConfig, providerAllowsInput, providerQueryOptions } from "@/features/provider/providerConfig";
import { unknownSteeringKeys } from "./utils/reactAgent";
import { sessionRuns } from "./utils/sessionRunManager";

const PANEL_EXIT_MS = 480;

export default function ChatPage({ sessionId, isDraft }: { sessionId: string; isDraft: boolean }) {
  const navigate = useNavigate();
  const location = useLocation();
  const run = sessionRuns.open(sessionId, isDraft);
  const view = useSyncExternalStore(run.subscribe, run.snapshot);
  const obsRounds = useSyncExternalStore(run.subscribeObservability, run.observabilitySnapshot);
  const provider = useQuery(providerQueryOptions());
  const [overviewOpen, setOverviewOpen] = useState(false);
  const [panelMounted, setPanelMounted] = useState(false);
  const [panelVisible, setPanelVisible] = useState(false);
  const exitTimerRef = useRef<number | null>(null);
  const [scrollTarget, setScrollTarget] = useState<{ token: number; runId?: string; entryId?: string } | null>(null);

  useEffect(() => { run.mount(isDraft); }, [run, isDraft]);
  useEffect(() => {
    if (isDraft && view.persistent && location.pathname !== `/sessions/${sessionId}`) navigate(`/sessions/${sessionId}`);
  }, [isDraft, view.persistent, location.pathname, navigate, sessionId]);

  useEffect(() => {
    if (exitTimerRef.current !== null) {
      window.clearTimeout(exitTimerRef.current);
      exitTimerRef.current = null;
    }
    if (overviewOpen) {
      setPanelMounted(true);
      let innerRaf = 0;
      const outerRaf = window.requestAnimationFrame(() => {
        innerRaf = window.requestAnimationFrame(() => setPanelVisible(true));
      });
      return () => {
        window.cancelAnimationFrame(outerRaf);
        window.cancelAnimationFrame(innerRaf);
      };
    }
    setPanelVisible(false);
    exitTimerRef.current = window.setTimeout(() => {
      setPanelMounted(false);
      exitTimerRef.current = null;
    }, PANEL_EXIT_MS);
    return () => {
      if (exitTimerRef.current !== null) {
        window.clearTimeout(exitTimerRef.current);
        exitTimerRef.current = null;
      }
    };
  }, [overviewOpen]);

  const handleJump = useCallback((target: { runId?: string; entryId?: string }) => {
    setScrollTarget((prev) => ({ token: (prev?.token ?? 0) + 1, ...target }));
  }, []);

  const unknownKeys = useMemo(() => unknownSteeringKeys(view.operations), [view.operations]);
  const canRun = hasValidProviderConfig(provider.data);
  const inputAllowed = providerAllowsInput(provider.data, view.busy);
  const blockedByProvider = inputAllowed || provider.isPending ? undefined : provider.isError ? provider.error.message : NO_VALID_MODEL_CONFIG;
  const execBlocked = view.confirming || view.busy || !view.ready;
  const composerBlocked = view.confirming || !view.ready;
  const blank = isDraft && view.rounds.length === 0;

  // Matches floating card width var + right-5 (20px) so content clears the card while the scrollbar stays at the far right.
  const overviewInsetClass = overviewOpen
    ? "pr-(--overview-inset) duration-[240ms] ease-out motion-reduce:transition-none"
    : "pr-0 duration-[460ms] ease-in-out motion-reduce:transition-none";

  return (
    <div className="@container/chat relative h-full w-full overflow-hidden">
      <div className="chat-overview-scope contents">
        <div className="absolute top-4 right-5 z-30">
          <Tooltip>
            <TooltipTrigger asChild>
              <Button
                type="button"
                variant="ghost"
                size="icon"
                aria-label={overviewOpen ? "收起 Overview" : "展开 Overview"}
                aria-expanded={overviewOpen}
                onClick={() => setOverviewOpen((v) => !v)}
                className="size-8 rounded-lg bg-background/80 backdrop-blur-sm transition-colors hover:bg-secondary motion-reduce:transition-none"
              >
                <SquareMenu aria-hidden className="size-4 transition-opacity duration-200 motion-reduce:transition-none" />
              </Button>
            </TooltipTrigger>
            <TooltipContent side="bottom">{overviewOpen ? "收起 Overview" : "展开 Overview"}</TooltipContent>
          </Tooltip>
        </div>

        <div className={cn("relative flex h-full w-full min-w-0 flex-col overflow-hidden", blank && "justify-center")}>
          {blank ? (
            <div className={cn("w-full shrink-0 transition-[padding-right]", overviewInsetClass)}>
              <h2 className="px-6 pb-6 text-center font-display text-3xl font-light tracking-tight">今天想练点什么？</h2>
            </div>
          ) : (
            <ChatTranscript
              sessionId={sessionId} rounds={view.rounds} stoppingRoundId={view.stoppingRoundId}
              onRetry={run.retry} onWithdraw={run.withdraw} retrying={view.retrying}
              canEdit={!execBlocked && canRun} canConfirm={view.history === "loaded" && !execBlocked}
              proposals={view.proposals} confirmations={view.confirmations}
              onConfirm={run.confirmProposal} onRetryConfirmation={run.retryConfirmation}
              onEdit={run.editMessage} onRegenerate={run.regenerateMessage}
              scrollTarget={scrollTarget}
              overviewOpen={overviewOpen}
            />
          )}
          {view.history === "failed" && (
            <div className={cn("w-full transition-[padding-right]", overviewInsetClass)}>
              <div className="mx-auto flex w-full max-w-4xl items-center gap-2 px-6 pt-2">
                <Button type="button" variant="secondary" size="sm" onClick={run.reload}>重新加载历史</Button>
              </div>
            </div>
          )}
          <ChatComposer
            centered={blank} busy={view.busy} ready={!composerBlocked && inputAllowed}
            error={view.error ?? blockedByProvider} unknownKeys={unknownKeys}
            onSend={run.send} onStop={run.stop}
            sessionId={sessionId} contextActive={view.persistent}
            overviewOpen={overviewOpen}
          />
        </div>

        {panelMounted && (
          <div
            className={cn(
              "absolute top-14 right-5 z-20 flex max-h-[calc(100%-4.5rem)] w-(--overview-w) max-w-[calc(100%-2.5rem)] flex-col transition-[opacity,transform] motion-reduce:transition-none",
              panelVisible
                ? "translate-x-0 scale-100 opacity-100 duration-[240ms] ease-out"
                : "pointer-events-none translate-x-2 scale-[0.98] opacity-0 duration-[460ms] ease-in-out",
            )}
          >
            <OverviewPanel
              sessionId={sessionId}
              persistent={view.persistent}
              rounds={obsRounds}
              onJump={handleJump}
            />
          </div>
        )}
      </div>
    </div>
  );
}
