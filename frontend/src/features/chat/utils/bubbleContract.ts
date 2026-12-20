export const BUBBLE = {
  font: '400 14px "Noto Sans SC"',
  lineHeight: 20,
  paddingX: 16,
  paddingY: 12,
  letterSpacing: 0.15,
  whiteSpace: "pre-wrap",
} as const;

const BUBBLE_MAX_RATIO = 0.85;
export const bubbleMaxWidthFor = (laneWidth: number): number => Math.floor(laneWidth * BUBBLE_MAX_RATIO);
export const bubbleContentMaxWidth = (bubbleMaxWidth: number): number => bubbleMaxWidth - BUBBLE.paddingX * 2;

export function paintBubbleGeometry(laneWidth: number): number {
  const maxWidth = bubbleMaxWidthFor(laneWidth);
  const root = document.documentElement.style;
  root.setProperty("--bubble-font", BUBBLE.font);
  root.setProperty("--bubble-line-height", `${BUBBLE.lineHeight}px`);
  root.setProperty("--bubble-letter-spacing", `${BUBBLE.letterSpacing}px`);
  root.setProperty("--bubble-padding", `${BUBBLE.paddingY}px ${BUBBLE.paddingX}px`);
  root.setProperty("--bubble-white-space", BUBBLE.whiteSpace);
  root.setProperty("--bubble-max-width", `${maxWidth}px`);
  return maxWidth;
}
