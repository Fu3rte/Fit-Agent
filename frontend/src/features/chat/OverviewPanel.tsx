import { memo } from "react";
import { RefreshCw } from "lucide-react";
import { Button } from "@/components/ui/button";
import {
  invalidateSessionObservability,
  type OverviewRoundSummary,
} from "./overview/format";
import { OverviewRoundsTab } from "./overview/OverviewRoundsTab";

export const OverviewPanel = memo(({
  sessionId,
  persistent,
  rounds,
  onJump,
}: {
  sessionId: string;
  persistent: boolean;
  rounds: OverviewRoundSummary[];
  onJump: (target: { runId?: string; entryId?: string }) => void;
}) => (
  <aside
    aria-label="Overview"
    className="flex max-h-[calc(100vh-4.5rem)] w-full flex-col overflow-hidden rounded-2xl border border-border/80 bg-card shadow-lg shadow-black/[0.06] ring-1 ring-border/30 dark:shadow-black/40"
  >
    {!persistent ? (
      <div className="flex items-center justify-center px-5 py-8 text-sm text-muted-foreground">
        暂无会话数据
      </div>
    ) : (
      <div className="flex min-h-0 flex-col">
        <div className="flex shrink-0 items-center justify-between gap-2 border-b border-border/70 px-3 py-2">
          <span className="px-1.5 text-xs font-medium text-foreground">轮次</span>
          <Button
            type="button"
            variant="ghost"
            size="icon"
            aria-label="刷新 Overview"
            className="size-7 text-muted-foreground hover:text-foreground"
            onClick={() => invalidateSessionObservability(sessionId)}
          >
            <RefreshCw aria-hidden className="size-3.5" />
          </Button>
        </div>

        <div className="min-h-0 overflow-y-auto overscroll-contain">
          <OverviewRoundsTab
            sessionId={sessionId}
            rounds={rounds}
            onJump={onJump}
            enabled
          />
        </div>
      </div>
    )}
  </aside>
));
