import { useEffect, useMemo, useSyncExternalStore } from "react";
import { useQuery } from "@tanstack/react-query";
import { useLocation, useNavigate } from "react-router-dom";
import ChatComposer from "./components/ChatComposer";
import ChatTranscript from "./components/ChatTranscript";
import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";
import { NO_VALID_MODEL_CONFIG, hasValidProviderConfig, providerAllowsInput, providerQueryOptions } from "@/features/provider/providerConfig";
import { unknownSteeringKeys } from "./utils/reactAgent";
import { sessionRuns } from "./utils/sessionRunManager";

export default function ChatPage({ sessionId, isDraft }: { sessionId: string; isDraft: boolean }) {
  const navigate = useNavigate();
  const location = useLocation();
  const run = sessionRuns.open(sessionId, isDraft);
  const view = useSyncExternalStore(run.subscribe, run.snapshot);
  const provider = useQuery(providerQueryOptions());

  useEffect(() => { run.mount(isDraft); }, [run, isDraft]);
  useEffect(() => {
    if (isDraft && view.persistent && location.pathname !== `/sessions/${sessionId}`) navigate(`/sessions/${sessionId}`);
  }, [isDraft, view.persistent, location.pathname, navigate, sessionId]);

  const unknownKeys = useMemo(() => unknownSteeringKeys(view.operations), [view.operations]);
  const canRun = hasValidProviderConfig(provider.data);
  const inputAllowed = providerAllowsInput(provider.data, view.busy);
  const blockedByProvider = inputAllowed || provider.isPending ? undefined : provider.isError ? provider.error.message : NO_VALID_MODEL_CONFIG;
  const execBlocked = view.confirming || view.busy || !view.ready;
  const composerBlocked = view.confirming || !view.ready;
  const blank = isDraft && view.rounds.length === 0;

  return (
    <div className={cn("relative flex h-full w-full flex-col overflow-hidden", blank && "justify-center")}>
      {blank ? (
        <h2 className="shrink-0 px-6 pb-6 text-center font-display text-3xl font-light tracking-tight">今天想练点什么？</h2>
      ) : (
        <ChatTranscript
          sessionId={sessionId} rounds={view.rounds} stoppingRoundId={view.stoppingRoundId}
          onRetry={run.retry} onWithdraw={run.withdraw} retrying={view.retrying}
          canEdit={!execBlocked && canRun} canConfirm={view.history === "loaded" && !execBlocked}
          proposals={view.proposals} confirmations={view.confirmations}
          onConfirm={run.confirmProposal} onRetryConfirmation={run.retryConfirmation}
          onEdit={run.editMessage} onRegenerate={run.regenerateMessage}
        />
      )}
      {view.history === "failed" && (
        <div className="mx-auto flex w-full max-w-4xl items-center gap-2 px-6 pt-2">
          <Button type="button" variant="secondary" size="sm" onClick={run.reload}>重新加载历史</Button>
        </div>
      )}
      <ChatComposer
        centered={blank} busy={view.busy} ready={!composerBlocked && inputAllowed}
        error={view.error ?? blockedByProvider} unknownKeys={unknownKeys}
        onSend={run.send} onStop={run.stop}
      />
    </div>
  );
}
