import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import type { UsageSummaryWire } from "@/lib/contract";
import { cn } from "@/lib/utils";

const RING_SIZE = 20;
const RING_STROKE = 2.25;
const RING_RADIUS = (RING_SIZE - RING_STROKE) / 2;
const RING_CIRCUMFERENCE = 2 * Math.PI * RING_RADIUS;

interface ContextWindowBadgeProps {
  instructionsAndToolsTokens?: number;
  conversationTokens?: number;
  contextWindow?: number;
  usage?: UsageSummaryWire;
  ariaLabel?: string;
  className?: string;
}

const nonNegativeFinite = (value: number | undefined): number => {
  if (typeof value !== "number" || !Number.isFinite(value) || value <= 0) return 0;
  return value;
};

const formatCompactTokens = (value: number): string => {
  const n = nonNegativeFinite(value);
  if (n < 1000) return String(Math.round(n));
  if (n < 1_000_000) {
    const k = Math.round(n / 100) / 10;
    if (k < 1000) return `${k.toFixed(1).replace(/\.0$/, "")}K`;
  }
  const m = Math.round(n / 100_000) / 10;
  return `${m.toFixed(1).replace(/\.0$/, "")}M`;
};

export const formatCacheHitRate = (usage: UsageSummaryWire): string => {
  const read = nonNegativeFinite(usage.cache_read);
  const totalInput = nonNegativeFinite(usage.input) + read + nonNegativeFinite(usage.cache_write);
  return `${totalInput > 0 ? ((read / totalInput) * 100).toFixed(1) : "0.0"}%`;
};

export const ContextWindowBadge = ({
  instructionsAndToolsTokens,
  conversationTokens,
  contextWindow,
  usage,
  ariaLabel = "上下文窗口",
  className,
}: ContextWindowBadgeProps) => {
  const safeInstructions = nonNegativeFinite(instructionsAndToolsTokens);
  const safeConversation = nonNegativeFinite(conversationTokens);
  const safeWindow = nonNegativeFinite(contextWindow);

  const usedTokens = safeInstructions + safeConversation;
  const freeTokens = safeWindow > 0 ? Math.max(0, safeWindow - usedTokens) : 0;

  const rawPercent = safeWindow > 0 ? (usedTokens / safeWindow) * 100 : 0;
  const clampedPercent = Math.min(100, Math.max(0, rawPercent));
  const displayPercent = Math.round(clampedPercent);

  const barDenominator = safeWindow > 0 ? Math.max(safeWindow, usedTokens) : 1;
  const instructionsWidth = safeWindow > 0 ? (safeInstructions / barDenominator) * 100 : 0;
  const conversationWidth = safeWindow > 0 ? (safeConversation / barDenominator) * 100 : 0;

  const dashOffset = RING_CIRCUMFERENCE * (1 - clampedPercent / 100);

  return (
    <Popover>
      <PopoverTrigger asChild>
        <button
          type="button"
          aria-label={ariaLabel}
          className={cn(
            "inline-flex size-8 items-center justify-center rounded-full text-muted-foreground transition-colors hover:bg-secondary hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring/50",
            className,
          )}
        >
          <svg
            aria-hidden
            width={RING_SIZE}
            height={RING_SIZE}
            viewBox={`0 0 ${RING_SIZE} ${RING_SIZE}`}
            className="-rotate-90"
          >
            <circle
              cx={RING_SIZE / 2}
              cy={RING_SIZE / 2}
              r={RING_RADIUS}
              fill="none"
              stroke="var(--border)"
              strokeWidth={RING_STROKE}
            />
            {clampedPercent > 0 && (
              <circle
                cx={RING_SIZE / 2}
                cy={RING_SIZE / 2}
                r={RING_RADIUS}
                fill="none"
                stroke="var(--foreground)"
                strokeWidth={RING_STROKE}
                strokeDasharray={RING_CIRCUMFERENCE}
                strokeDashoffset={dashOffset}
                strokeLinecap="round"
              />
            )}
          </svg>
        </button>
      </PopoverTrigger>
      <PopoverContent side="top" align="end" sideOffset={8} className="w-[min(20rem,calc(100vw-2rem))] rounded-xl p-4">
        <div className="space-y-3">
          <div className="text-sm font-medium text-muted-foreground">上下文窗口</div>

          <div className="flex items-baseline justify-between gap-3 tabular-nums">
            <span className="text-sm font-semibold text-foreground">已使用 {displayPercent}%</span>
            <span className="text-sm text-muted-foreground">
              已用 {formatCompactTokens(usedTokens)} / 共 {formatCompactTokens(safeWindow)} Token
            </span>
          </div>

          <div className="flex h-1.5 w-full overflow-hidden rounded-full bg-muted">
            {instructionsWidth > 0 && (
              <div
                className="h-full bg-foreground transition-[width] duration-200"
                style={{ width: `${instructionsWidth}%` }}
              />
            )}
            {conversationWidth > 0 && (
              <div
                className="h-full bg-muted-foreground transition-[width] duration-200"
                style={{ width: `${conversationWidth}%` }}
              />
            )}
          </div>

          <div className="space-y-2 pt-0.5 text-sm tabular-nums">
            <div className="flex items-center justify-between gap-3">
              <div className="flex items-center gap-2 text-foreground">
                <span aria-hidden className="size-2 shrink-0 rounded-full bg-foreground" />
                <span>指令与工具</span>
              </div>
              <span className="text-muted-foreground">{formatCompactTokens(safeInstructions)}</span>
            </div>

            <div className="flex items-center justify-between gap-3">
              <div className="flex items-center gap-2 text-foreground">
                <span aria-hidden className="size-2 shrink-0 rounded-full bg-muted-foreground" />
                <span>对话</span>
              </div>
              <span className="text-muted-foreground">{formatCompactTokens(safeConversation)}</span>
            </div>

            <div className="flex items-center justify-between gap-3">
              <div className="flex items-center gap-2 text-foreground">
                <span
                  aria-hidden
                  className="size-2 shrink-0 rounded-full border border-muted-foreground/60 bg-transparent"
                />
                <span>剩余</span>
              </div>
              <span className="text-muted-foreground">{formatCompactTokens(freeTokens)}</span>
            </div>
          </div>

          {usage && (
            <div className="space-y-2 border-t border-border/80 pt-3">
              <div className="text-sm font-medium text-muted-foreground">Token 用量</div>
              <div className="space-y-1.5 text-sm tabular-nums">
                <div className="flex items-center justify-between gap-3">
                  <span className="text-muted-foreground">输入</span>
                  <span className="text-foreground">{formatCompactTokens(usage.input)}</span>
                </div>
                <div className="flex items-center justify-between gap-3">
                  <span className="text-muted-foreground">输出</span>
                  <span className="text-foreground">{formatCompactTokens(usage.output)}</span>
                </div>
                <div className="flex items-center justify-between gap-3">
                  <span className="text-muted-foreground">缓存读取</span>
                  <span className="text-foreground">{formatCompactTokens(usage.cache_read)}</span>
                </div>
                <div className="flex items-center justify-between gap-3">
                  <span className="text-muted-foreground">缓存写入</span>
                  <span className="text-foreground">{formatCompactTokens(usage.cache_write)}</span>
                </div>
                <div className="flex items-center justify-between gap-3">
                  <span className="text-muted-foreground">缓存命中率</span>
                  <span className="text-foreground">{formatCacheHitRate(usage)}</span>
                </div>
                <div className="flex items-center justify-between gap-3">
                  <span className="text-foreground font-medium">总 Token</span>
                  <span className="text-foreground font-medium">{formatCompactTokens(usage.total_tokens)}</span>
                </div>
                <div className="flex items-center justify-between gap-3">
                  <span className="text-muted-foreground">压缩次数</span>
                  <span className="text-foreground">{Math.round(nonNegativeFinite(usage.compaction_call_count))}</span>
                </div>
              </div>
            </div>
          )}
        </div>
      </PopoverContent>
    </Popover>
  );
};
