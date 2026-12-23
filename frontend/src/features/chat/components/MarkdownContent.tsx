import type { ReactNode } from "react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import { stabilizeStreamingTables } from "../utils/streamingMarkdown";

interface MdNode {
  type: string;
  value?: string;
  children?: MdNode[];
}

// 仅在普通文本节点内将单换行转为 br，跳过 code / inlineCode
function splitTextBreaks(node: MdNode): void {
  if (!node.children || node.type === "code" || node.type === "inlineCode") return;
  const next: MdNode[] = [];
  for (const child of node.children) {
    if (child.type === "text" && typeof child.value === "string" && child.value.includes("\n")) {
      const parts = child.value.split(/\r?\n/);
      parts.forEach((part, idx) => {
        if (part.length > 0) next.push({ type: "text", value: part });
        if (idx < parts.length - 1) next.push({ type: "break" });
      });
    } else {
      splitTextBreaks(child);
      next.push(child);
    }
  }
  node.children = next;
}

const remarkSoftBreaks = () => (tree: MdNode) => {
  splitTextBreaks(tree);
};

const table = ({ children }: { children?: ReactNode }) => (
  <div className="assistant-table-wrap"><table>{children}</table></div>
);

export default function MarkdownContent({ text, streaming }: { text: string; streaming: boolean }) {
  return (
    <div className="assistant-markdown min-w-0 max-w-full">
      <ReactMarkdown
        remarkPlugins={[remarkGfm, remarkSoftBreaks]}
        components={{ table }}
      >
        {streaming ? stabilizeStreamingTables(text) : text}
      </ReactMarkdown>
    </div>
  );
}
