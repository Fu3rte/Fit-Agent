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
