import { useEffect, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogTitle } from "@/components/ui/dialog";
import { Field, FieldTitle } from "@/components/ui/field";
import {
  disconnectWearable,
  getWearableStatus,
  pollWearableQr,
  startWearableQr,
  syncSleepNow,
  updateWearableConfig,
} from "@/lib/healthApi";
import type { QrStartResult, WearableStatus } from "@/lib/healthContract";
import { HEALTH_CONFIG_QUERY_KEY, HEALTH_QUERY_KEY } from "@/lib/query";

function formatDateTime(value: string | null): string {
  if (!value) return "暂无";
  const d = new Date(value);
  if (Number.isNaN(d.getTime())) return value;
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

function getStatusBadge(
  status: WearableStatus | undefined,
  waitingQr: boolean,
): { label: string; variant: "default" | "secondary" | "outline" } | null {
  if (waitingQr) return { label: "等待扫码", variant: "secondary" };
  if (!status) return null;
  if (!status.enabled) return { label: "未启用", variant: "outline" };
  if (!status.paired) return { label: "未配对", variant: "secondary" };
  if (status.connected) return { label: "已连接", variant: "default" };
  if (status.last_error) return { label: "登录已过期", variant: "outline" };
  return { label: "已配对", variant: "secondary" };
}

export function WearableDialog({ onClose }: { onClose: () => void }) {
  const queryClient = useQueryClient();
  const [qr, setQr] = useState<QrStartResult | null>(null);

  const statusQuery = useQuery({
    queryKey: HEALTH_CONFIG_QUERY_KEY,
    queryFn: ({ signal }) => getWearableStatus(signal),
    staleTime: 0,
  });

  const onErr = (fallback: string) => (err: unknown) =>
    toast.error(err instanceof Error ? err.message : fallback);

  const invalidateAll = () => {
    void queryClient.invalidateQueries({ queryKey: HEALTH_CONFIG_QUERY_KEY });
    void queryClient.invalidateQueries({ queryKey: HEALTH_QUERY_KEY });
  };

  const toggleMut = useMutation({
    mutationFn: (enabled: boolean) => updateWearableConfig({ enabled }),
    onSuccess: (next) => {
      if (!next.enabled) setQr(null);
      queryClient.setQueryData(HEALTH_CONFIG_QUERY_KEY, next);
      invalidateAll();
    },
    onError: onErr("配置更新失败"),
  });

  const startQrMut = useMutation({
    mutationFn: startWearableQr,
    onSuccess: (session) => setQr(session),
    onError: onErr("二维码生成失败"),
  });

  const syncMut = useMutation({
    mutationFn: () => syncSleepNow(14),
    onSuccess: () => {
      invalidateAll();
      toast.success("睡眠数据已同步");
    },
    onError: onErr("同步失败"),
  });

  const disconnectMut = useMutation({
    mutationFn: disconnectWearable,
    onSuccess: (next) => {
      setQr(null);
      queryClient.setQueryData(HEALTH_CONFIG_QUERY_KEY, next);
      invalidateAll();
      toast.success("已断开手环连接");
    },
    onError: onErr("断开连接失败"),
  });

  useEffect(() => {
    if (qr === null) return;
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout> | undefined;
    let cancelled = false;

    const stop = () => {
      cancelled = true;
      if (timer !== undefined) clearTimeout(timer);
    };

    const tick = async () => {
      try {
        const res = await pollWearableQr(qr.token, controller.signal);
        if (cancelled || controller.signal.aborted) return;
        if (res.status === "waiting") {
          timer = setTimeout(tick, 2000);
          return;
        }
        stop();
        setQr(null);
        if (res.status === "confirmed") {
          void queryClient.invalidateQueries({ queryKey: HEALTH_CONFIG_QUERY_KEY });
          void queryClient.invalidateQueries({ queryKey: HEALTH_QUERY_KEY });
          toast.success("手环配对成功");
        } else if (res.status === "expired") {
          toast.error("二维码已过期");
        } else {
          toast.error(res.error ?? "配对失败");
        }
      } catch (err) {
        if (cancelled || controller.signal.aborted) return;
        if (err instanceof DOMException && err.name === "AbortError") return;
        stop();
        setQr(null);
        toast.error(err instanceof Error ? err.message : "配对失败");
      }
    };

    timer = setTimeout(tick, 2000);
    return () => {
      stop();
      controller.abort();
    };
  }, [qr, queryClient]);

  const status = statusQuery.data;
  const badge = getStatusBadge(status, qr !== null);
  const busy = toggleMut.isPending || startQrMut.isPending || syncMut.isPending || disconnectMut.isPending;

  return (
    <Dialog open onOpenChange={(open) => !open && onClose()}>
      <DialogContent aria-describedby={undefined} className="w-[min(28rem,calc(100vw-2rem))] max-w-none gap-4 p-5">
        <div className="flex min-w-0 items-center gap-2 pr-10">
          <DialogTitle className="font-medium tracking-tight">手环同步</DialogTitle>
          {badge && <Badge variant={badge.variant}>{badge.label}</Badge>}
        </div>

        {statusQuery.isLoading ? (
          <p className="text-sm text-muted-foreground">加载中…</p>
        ) : statusQuery.isError || !status ? (
          <p role="alert" className="text-sm text-destructive">
            {statusQuery.error instanceof Error ? statusQuery.error.message : "加载失败"}
          </p>
        ) : (
          <>
            <label className="flex items-center gap-2 text-sm font-medium">
              <input
                type="checkbox"
                className="size-4 accent-primary"
                checked={status.enabled}
                disabled={toggleMut.isPending}
                onChange={(e) => toggleMut.mutate(e.target.checked)}
              />
              启用睡眠同步
            </label>

            {status.enabled && (
              qr !== null ? (
                <>
                  <div className="flex justify-center">
                    <div className="rounded-lg bg-white p-3">
                      <img src={qr.qr_data_url} alt="扫码配对二维码" width={192} height={192} className="aspect-square size-48" />
                    </div>
                  </div>
                  <p className="text-center text-sm leading-relaxed text-foreground">
                    请使用小米手机「设置 → 小米账号」右上角扫一扫，或米家 / 小米商城 App 扫码确认。请勿使用小米运动健康 App 扫码。
                  </p>
                  <div className="flex flex-wrap items-center justify-end gap-2">
                    <Button variant="secondary" disabled={startQrMut.isPending} onClick={() => setQr(null)}>
                      取消扫码
                    </Button>
                    <Button variant="outline" disabled={startQrMut.isPending} onClick={() => startQrMut.mutate()}>
                      重新生成
                    </Button>
                  </div>
                </>
              ) : !status.paired ? (
                <div className="flex justify-end">
                  <Button disabled={busy} onClick={() => startQrMut.mutate()}>
                    {startQrMut.isPending ? "生成中…" : "生成二维码"}
                  </Button>
                </div>
              ) : (
                <>
                  <div className="grid grid-cols-2 gap-x-6 gap-y-4">
                    <Field className="gap-1">
                      <FieldTitle>账号</FieldTitle>
                      <p className="text-sm tabular-nums">{status.user_id_masked ?? "--"}</p>
                    </Field>
                    <Field className="gap-1">
                      <FieldTitle>最近同步</FieldTitle>
                      <p className="text-sm tabular-nums">{formatDateTime(status.last_synced_at)}</p>
                    </Field>
                  </div>
                  {status.last_error && (
                    <p role="alert" className="text-sm text-destructive">{status.last_error}</p>
                  )}
                  <div className="flex flex-wrap items-center justify-end gap-2">
                    <Button variant="secondary" disabled={busy} onClick={() => syncMut.mutate()}>
                      {syncMut.isPending ? "同步中…" : "立即同步"}
                    </Button>
                    <Button variant="outline" disabled={busy} onClick={() => startQrMut.mutate()}>
                      重新扫码
                    </Button>
                    <Button variant="destructive" disabled={busy} onClick={() => disconnectMut.mutate()}>
                      断开连接
                    </Button>
                  </div>
                </>
              )
            )}
          </>
        )}
      </DialogContent>
    </Dialog>
  );
}
