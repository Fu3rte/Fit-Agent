import assert from "node:assert/strict";
import { loadSrc } from "./_harness.mjs";

const WIDE = /[\u3000-\u9FFF\uAC00-\uD7AF\uFF00-\uFFEF]/u;
function measureWidth(text, font) {
  const fontSize = Number.parseFloat(/(\d+(?:\.\d+)?)\s*px/.exec(font)[1]);
  let width = 0;
  for (const ch of text) width += ch === " " ? fontSize * 0.33 : WIDE.test(ch) ? fontSize : fontSize * 0.55;
  return width;
}
Reflect.set(globalThis, "OffscreenCanvas", class {
  getContext() { return { font: "", letterSpacing: "0px", measureText(text) { return { width: measureWidth(text, this.font) }; } }; }
});

const [{ BUBBLE, bubbleContentMaxWidth, bubbleMaxWidthFor }, { bubbleWidth, clearPreparedBubbleTexts, collectWrapMetrics, findTightWrapMetrics, prepareBubbleText }] =
  await loadSrc(["/src/features/chat/utils/bubbleContract.ts", "/src/features/chat/utils/bubbleMetrics.ts"]);

const bubbleMaxWidth = bubbleMaxWidthFor(705);
const contentMaxWidth = bubbleContentMaxWidth(bubbleMaxWidth);
assert.equal(bubbleMaxWidth, 599, "几何：705 * 0.85 向下取整");
assert.equal(contentMaxWidth, 599 - BUBBLE.paddingX * 2, "几何：内容宽扣除内边距");

function checkText(label, text) {
  const prepared = prepareBubbleText(text);
  const contentWidth = bubbleContentMaxWidth(bubbleMaxWidth);
  const cssMetrics = collectWrapMetrics(prepared, contentWidth);
  const tightMetrics = findTightWrapMetrics(prepared, contentWidth);
  const width = bubbleWidth(prepared, bubbleMaxWidth);
  const cssWidth = Math.ceil(cssMetrics.maxLineWidth) + BUBBLE.paddingX * 2;
  assert.equal(tightMetrics.lineCount, cssMetrics.lineCount, `${label}：最紧宽度不得多出一行`);
  assert.ok(width <= cssWidth + 1, `${label}：最紧宽度 ${width} 超出 CSS 等价宽度 ${cssWidth}`);
  const narrower = collectWrapMetrics(prepared, width - BUBBLE.paddingX * 2 - 1).lineCount;
  assert.ok(narrower > tightMetrics.lineCount, `${label}：再窄 1px 仍是 ${narrower} 行，说明还能更紧`);
  assert.ok(width <= bubbleMaxWidth, `${label}：最紧宽度 ${width} 超出上限 ${bubbleMaxWidth}`);
  return { width, cssWidth, lineCount: tightMetrics.lineCount };
}

const single = checkText("单行短句", "今天休息");
assert.equal(single.lineCount, 1);
assert.ok(single.width < bubbleMaxWidth);
const cjk = checkText("长 CJK", "记录今天杠铃卧推60kg四组五次，还做了哑铃飞鸟15kg三组十二次，以及绳索下压和杠铃弯举各三组");
assert.ok(cjk.lineCount > 1 && cjk.width < cjk.cssWidth);
const latin = checkText("长拉丁", "did 5 sets of barbell bench press with 60kg then 3 sets of dumbbell flyes at 15kg plus cable pushdowns and barbell curls");
assert.ok(latin.lineCount > 1);
const hardBreak = checkText("硬换行", "第一行\n第二行");
assert.equal(hardBreak.lineCount, 2);
assert.ok(hardBreak.width < contentMaxWidth);
checkText("硬换行 + 折行", "第一行很短\n第二行稍微长一点点，带一个硬换行并且再往后拖一段以便折行");

const repeated = prepareBubbleText("今天休息");
clearPreparedBubbleTexts();
assert.equal(bubbleWidth(repeated, bubbleMaxWidth), bubbleWidth(prepareBubbleText("今天休息"), bubbleMaxWidth));
assert.equal(bubbleWidth(prepareBubbleText("今天休息"), BUBBLE.paddingX * 2), BUBBLE.paddingX * 2);

console.log(`气泡最紧宽度验证通过：705px 消息列 / 599px 上限 · 单行 ${single.width}px · 长 CJK ${cjk.lineCount} 行 ${cjk.width}px（CSS 599px）· 长拉丁 ${latin.lineCount} 行 ${latin.width}px · 硬换行 ${hardBreak.lineCount} 行 ${hardBreak.width}px`);
