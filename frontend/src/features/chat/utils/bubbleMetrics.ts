import { layout, prepareWithSegments, walkLineRanges, type PreparedTextWithSegments } from "@chenglou/pretext";
import { BUBBLE, bubbleContentMaxWidth } from "./bubbleContract";

export interface WrapMetrics { lineCount: number; height: number; maxLineWidth: number; }
const preparedCache = new Map<string, PreparedTextWithSegments>();

export function prepareBubbleText(text: string): PreparedTextWithSegments {
  const cached = preparedCache.get(text);
  if (cached !== undefined) return cached;
  const prepared = prepareWithSegments(text, BUBBLE.font, { whiteSpace: BUBBLE.whiteSpace, letterSpacing: BUBBLE.letterSpacing });
  preparedCache.set(text, prepared);
  return prepared;
}
export const clearPreparedBubbleTexts = (): void => { preparedCache.clear(); };

export function collectWrapMetrics(prepared: PreparedTextWithSegments, maxWidth: number): WrapMetrics {
  let maxLineWidth = 0;
  const lineCount = walkLineRanges(prepared, maxWidth, (line) => { if (line.width > maxLineWidth) maxLineWidth = line.width; });
  return { lineCount, height: lineCount * BUBBLE.lineHeight, maxLineWidth };
}

export function findTightWrapMetrics(prepared: PreparedTextWithSegments, maxWidth: number): WrapMetrics {
  const initial = collectWrapMetrics(prepared, maxWidth);
  let lo = 1;
  let hi = Math.max(1, Math.ceil(maxWidth));
  while (lo < hi) {
    const mid = Math.floor((lo + hi) / 2);
    if (layout(prepared, mid, BUBBLE.lineHeight).lineCount <= initial.lineCount) hi = mid;
    else lo = mid + 1;
  }
  return collectWrapMetrics(prepared, lo);
}

export function bubbleWidth(prepared: PreparedTextWithSegments, bubbleMaxWidth: number): number {
  const contentMaxWidth = bubbleContentMaxWidth(bubbleMaxWidth);
  if (contentMaxWidth <= 0) return bubbleMaxWidth;
  return Math.min(bubbleMaxWidth, Math.ceil(findTightWrapMetrics(prepared, contentMaxWidth).maxLineWidth) + BUBBLE.paddingX * 2);
}
