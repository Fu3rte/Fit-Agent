import { useEffect, useState } from "react";
import { useMutation, useQuery } from "@tanstack/react-query";
import { CheckCircle2, Eye, EyeOff, XCircle } from "lucide-react";
import { toast } from "sonner";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogTitle } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { clearHealthConfig, fetchHealthConfig, saveHealthConfig, testHealthConfig } from "@/lib/healthApi";
import { HEALTH_CONFIG_DEFAULTS, type HealthConfigStatus, type HealthConfigTestBody, type HealthConfigWriteBody, type HealthConnectionTestResult } from "@/lib/healthContract";
import { HEALTH_CONFIG_QUERY_KEY, HEALTH_QUERY_KEY, queryClient } from "@/lib/query";

interface HealthFormState { base_url: string; enabled: boolean; timeout_seconds: string; cache_ttl_seconds: string; api_key: string; }

const formStateFromStatus = (s: HealthConfigStatus | undefined): HealthFormState => ({
  base_url: s?.base_url ?? HEALTH_CONFIG_DEFAULTS.base_url,
  enabled: s?.enabled ?? HEALTH_CONFIG_DEFAULTS.enabled,
  timeout_seconds: String(s?.timeout_seconds ?? HEALTH_CONFIG_DEFAULTS.timeout_seconds),
  cache_ttl_seconds: String(s?.cache_ttl_seconds ?? HEALTH_CONFIG_DEFAULTS.cache_ttl_seconds),
  api_key: "",
});

function validateBaseUrl(raw: string): string {
  const trimmed = raw.trim().replace(/\/+$/, "");
  if (!trimmed) throw new Error("请填写 Mi Health Pro 服务地址。");
  let parsed: URL;
  try { parsed = new URL(trimmed); } catch { throw new Error("服务地址格式不正确，请输入 http:// 或 https:// URL。"); }
  if (parsed.protocol !== "http:" && parsed.protocol !== "https:") throw new Error("服务地址仅支持 http:// 或 https:// 协议。");
  return trimmed;
}
function parseTimeoutSeconds(raw: string): number {
  const t = raw.trim(), v = Number(t);
  if (!t || !Number.isFinite(v) || v < 1 || v > 25) throw new Error("超时时间需为 1 到 25 之间的数字（秒）。");
  return v;
}
function parseCacheTtlSeconds(raw: string): number {
  const t = raw.trim(), v = Number(t);
  if (!t || !Number.isInteger(v) || v < 0 || v > 600) throw new Error("缓存 TTL 需为 0 到 600 之间的整数（秒）。");
  return v;
}
const accountText = (v: boolean | null) => (v === true ? "已连接" : v === false ? "未连接" : "未知");

export function HealthConfigDialog({ onClose }: { onClose: () => void }) {
  const config = useQuery({ queryKey: HEALTH_CONFIG_QUERY_KEY, queryFn: ({ signal }) => fetchHealthConfig(signal), staleTime: 0 });
  const [form, setForm] = useState<HealthFormState>(() => formStateFromStatus(config.data));
  const [showApiKey, setShowApiKey] = useState(false);
  const [testResult, setTestResult] = useState<HealthConnectionTestResult | null>(null);
  const patch = (change: Partial<HealthFormState>) => setForm((c) => ({ ...c, ...change }));
  const d = config.data;

  useEffect(() => {
    if (d !== undefined) setForm(formStateFromStatus(d));
  }, [d?.configured, d?.source, d?.base_url, d?.enabled, d?.timeout_seconds, d?.cache_ttl_seconds, d?.has_api_key]);

  const hasSavedKey = d?.has_api_key ?? false;
  const syncQueries = async (status: HealthConfigStatus) => {
    queryClient.setQueryData(HEALTH_CONFIG_QUERY_KEY, status);
    await Promise.all([
      queryClient.invalidateQueries({ queryKey: HEALTH_CONFIG_QUERY_KEY }),
      queryClient.invalidateQueries({ queryKey: HEALTH_QUERY_KEY }),
    ]);
  };
  const onErr = (fallback: string) => (err: unknown) => toast.error(err instanceof Error ? err.message : fallback);

  const save = useMutation({
    mutationFn: async (body: HealthConfigWriteBody) => { const s = await saveHealthConfig(body); await syncQueries(s); return s; },
    onSuccess: () => { patch({ api_key: "" }); toast.success("Mi Health Pro 配置已保存"); },
    onError: onErr("配置保存失败"),
  });
  const clear = useMutation({
    mutationFn: async () => { const s = await clearHealthConfig(); await syncQueries(s); return s; },
    onSuccess: (s) => { setTestResult(null); setForm(formStateFromStatus(s)); toast.success("Mi Health Pro 配置已清除"); },
    onError: onErr("配置清除失败"),
  });
  const test = useMutation({
    mutationFn: testHealthConfig,
    onSuccess: (r) => {
      setTestResult(r);
      const msg = `${r.message}（${r.latency_ms} ms · ${r.account_connected === null ? "账号状态未知" : `账号${accountText(r.account_connected)}`} · 覆盖 ${r.coverage_types.length} 类）`;
      (r.ok ? toast.success : toast.error)(msg);
    },
    onError: (err) => { setTestResult(null); onErr("连接测试失败")(err); },
  });

  const busy = save.isPending || clear.isPending || test.isPending;
  const buildBody = <T,>(fn: () => T, fallback: string): T | null => {
    try { return fn(); } catch (err) { toast.error(err instanceof Error ? err.message : fallback); return null; }
  };
  const buildSaveBody = () => buildBody<HealthConfigWriteBody>(() => {
    const key = form.api_key.trim();
    return {
      base_url: validateBaseUrl(form.base_url), enabled: form.enabled,
      timeout_seconds: parseTimeoutSeconds(form.timeout_seconds),
      cache_ttl_seconds: parseCacheTtlSeconds(form.cache_ttl_seconds),
      api_key: key === "" ? null : key, keep_existing_api_key: key === "" && hasSavedKey,
    };
  }, "配置参数校验失败");
  const buildTestBody = () => buildBody<HealthConfigTestBody>(() => {
    const key = form.api_key.trim();
    return {
      base_url: validateBaseUrl(form.base_url), api_key: key === "" ? null : key,
      timeout_seconds: parseTimeoutSeconds(form.timeout_seconds), use_saved_api_key: key === "" && hasSavedKey,
    };
  }, "测试参数校验失败");

  const numFields = [
    ["health-timeout", "请求超时（秒，1–25）", "timeout_seconds", 1, 25, 0.5],
    ["health-cache-ttl", "缓存 TTL（秒，0–600）", "cache_ttl_seconds", 0, 600, 1],
  ] as const;

  return (
    <Dialog open onOpenChange={(open) => !open && onClose()}>
      <DialogContent aria-describedby={undefined} className="w-[min(36rem,calc(100vw-2rem))] max-w-none gap-4 p-5">
        <div className="flex min-w-0 items-center gap-2 pr-10">
          <DialogTitle className="font-medium tracking-tight">Mi Health Pro 连接设置</DialogTitle>
          {d?.source === "file" && <Badge variant="secondary">本地配置</Badge>}
          {d?.source === "env" && <Badge variant="outline">环境变量</Badge>}
        </div>
        {config.isLoading ? <p className="text-sm text-muted-foreground">加载健康服务配置…</p> : config.isError ? (
          <p className="text-sm text-destructive">加载失败：{config.error.message}，请关闭后重试。</p>
        ) : (
          <>
            <div className="space-y-1.5">
              <label htmlFor="health-base-url" className="text-sm font-medium">服务地址（Base URL）</label>
              <Input id="health-base-url" placeholder="http://127.0.0.1:8001" value={form.base_url} onChange={(e) => patch({ base_url: e.target.value })} />
              <p className="text-xs text-muted-foreground">建议使用端口 8001（例如 http://127.0.0.1:8001），避免与 Fit-Agent 后端默认端口 8000 冲突。</p>
            </div>
            <div className="space-y-1.5">
              <label htmlFor="health-api-key" className="text-sm font-medium">API Key（可选）</label>
              <div className="relative">
                <Input id="health-api-key" type={showApiKey ? "text" : "password"} className="pr-10"
                  placeholder={hasSavedKey ? `已保存 ${d?.api_key_preview ?? "***"}，留空保持不变` : "未启用鉴权可留空"}
                  value={form.api_key} onChange={(e) => patch({ api_key: e.target.value })} />
                <button type="button" onClick={() => setShowApiKey((v) => !v)} aria-pressed={showApiKey}
                  aria-label={showApiKey ? "隐藏 API Key" : "显示 API Key"}
                  className="absolute inset-y-0 right-0 flex w-10 items-center justify-center rounded-r-md text-muted-foreground transition-colors hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring/40">
                  {showApiKey ? <EyeOff size={16} /> : <Eye size={16} />}
                </button>
              </div>
              {hasSavedKey && <p className="text-xs text-muted-foreground">当前已保存密钥（{d?.api_key_preview ?? "***"}），留空保存或测试会沿用现有密钥。</p>}
            </div>
            <div className="flex items-center justify-between rounded-lg border bg-muted/40 px-3 py-2.5">
              <div className="space-y-0.5">
                <label htmlFor="health-enabled" className="text-sm font-medium">启用健康数据同步</label>
                <p className="text-xs text-muted-foreground">关闭后页面与助手将暂停拉取 Mi Health Pro 只读遥测。</p>
              </div>
              <input id="health-enabled" type="checkbox" checked={form.enabled} onChange={(e) => patch({ enabled: e.target.checked })} className="size-4 accent-primary" />
            </div>
            <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
              {numFields.map(([id, label, key, min, max, step]) => (
                <div key={id} className="space-y-1.5">
                  <label htmlFor={id} className="text-sm font-medium">{label}</label>
                  <Input id={id} type="number" min={min} max={max} step={step} value={form[key]} onChange={(e) => patch({ [key]: e.target.value })} />
                </div>
              ))}
            </div>
            {testResult !== null && (
              <div className={testResult.ok
                ? "flex items-start gap-2 rounded-lg border border-emerald-500/30 bg-emerald-500/10 px-3 py-2 text-xs text-emerald-700 dark:text-emerald-300"
                : "flex items-start gap-2 rounded-lg border border-destructive/30 bg-destructive/10 px-3 py-2 text-xs text-destructive"}>
                {testResult.ok ? <CheckCircle2 className="mt-0.5 size-4 shrink-0" aria-hidden /> : <XCircle className="mt-0.5 size-4 shrink-0" aria-hidden />}
                <div className="space-y-0.5">
                  <p className="font-medium">{testResult.message}</p>
                  <p className="opacity-90">
                    延迟 {testResult.latency_ms} ms · 账号状态 {accountText(testResult.account_connected)} · 覆盖 {testResult.coverage_types.length} 类数据
                    {testResult.last_synced_at ? ` · 最近同步 ${testResult.last_synced_at}` : ""}
                  </p>
                </div>
              </div>
            )}
            <div className="flex flex-wrap items-center justify-end gap-3 pt-1">
              <Button variant="secondary" disabled={busy} onClick={() => { const b = buildTestBody(); if (b !== null) test.mutate(b); }}>
                {test.isPending ? "测试中…" : "测试连接"}
              </Button>
              <Button disabled={busy} onClick={() => { const b = buildSaveBody(); if (b !== null) save.mutate(b); }}>
                {save.isPending ? "保存中…" : "保存"}
              </Button>
              <Button variant="destructive" disabled={busy} onClick={() => clear.mutate()}>
                {clear.isPending ? "清除中…" : "清除配置"}
              </Button>
            </div>
          </>
        )}
      </DialogContent>
    </Dialog>
  );
}
