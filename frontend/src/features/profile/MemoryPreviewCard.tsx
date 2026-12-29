import { useQuery } from "@tanstack/react-query";
import { Badge } from "@/components/ui/badge";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { getMemoryPreview } from "@/lib/api";
import type { MemoryKindWire } from "@/lib/contract";
import { MEMORY_PREVIEW_QUERY_KEY } from "@/lib/query";
import { formatTimestamp } from "@/lib/utils";

const KIND_LABELS: Record<MemoryKindWire, string> = {
  preference: "偏好",
  fact: "事实",
  constraint: "限制",
  injury: "伤病",
  goal: "目标",
  habit: "习惯",
  summary: "摘要",
};

const PREVIEW_LIMIT = 8;

export default function MemoryPreviewCard() {
  const memory = useQuery({
    queryKey: MEMORY_PREVIEW_QUERY_KEY,
    queryFn: ({ signal }) => getMemoryPreview(PREVIEW_LIMIT, signal),
  });

  const data = memory.data;
  const items = data?.items ?? [];

  return (
    <Card>
      <CardHeader className="flex flex-row items-center justify-between gap-3">
        <div className="flex items-center gap-2">
          <CardTitle>长期记忆</CardTitle>
          {data && data.total_active > 0 && (
            <Badge variant="secondary" className="tabular-nums">{data.total_active}</Badge>
          )}
        </div>
        {data?.last_dream_at != null && (
          <span className="text-xs text-muted-foreground tabular-nums">
            {formatTimestamp(data.last_dream_at)}
          </span>
        )}
      </CardHeader>
      <CardContent>
        {memory.isLoading ? (
          <p className="text-sm text-muted-foreground">加载中…</p>
        ) : memory.isError ? (
          <p role="alert" className="text-sm text-destructive">{memory.error.message}</p>
        ) : items.length === 0 ? (
          <p className="text-sm text-muted-foreground">暂无记忆</p>
        ) : (
          <ul className="divide-y divide-border">
            {items.map((item) => (
              <li key={item.id} className="space-y-1.5 py-3 first:pt-0 last:pb-0">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="flex min-w-0 items-center gap-2">
                    <Badge variant="secondary" className="shrink-0">{KIND_LABELS[item.kind]}</Badge>
                    <span className="truncate text-sm font-medium">{item.title}</span>
                  </div>
                  <span className="shrink-0 text-xs text-muted-foreground tabular-nums">
                    {formatTimestamp(item.updated_at)}
                  </span>
                </div>
                <p className="text-sm text-muted-foreground">{item.summary}</p>
              </li>
            ))}
          </ul>
        )}
      </CardContent>
    </Card>
  );
}
