import { useEffect, useState } from "react";
import { useMutation, useQuery } from "@tanstack/react-query";
import { Eye, EyeOff } from "lucide-react";
import { toast } from "sonner";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogTitle } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { testProvider } from "@/lib/api";
import { CONTEXT_WINDOW_PRESETS, MAX_TOKENS_PRESETS, parseProviderWriteBody } from "@/lib/business";
import type { ModelApi, ModelContextWindow, ModelMaxTokens, ModelThinking, ProviderWriteBody } from "@/lib/contract";
import { clearProviderConfig, providerFormState, providerQueryOptions, saveProviderConfig } from "./providerConfig";

const API_LABELS: Record<ModelApi, string> = {
  "openai-completions": "OpenAI Completions",
  "anthropic-messages": "Anthropic Messages",
};
const API_VALUES = Object.keys(API_LABELS) as ModelApi[];
const THINKING_LABELS: Record<ModelThinking, string> = { low: "Low", medium: "Medium", high: "High" };
const THINKING_VALUES = Object.keys(THINKING_LABELS) as ModelThinking[];
const MAX_TOKENS_LABELS: Record<NonNullable<ModelMaxTokens>, string> = {
  4096: "4K", 8192: "8K", 16384: "16K", 32768: "32K", 65536: "64K", 131072: "128K",
};
const CONTEXT_WINDOW_LABELS: Record<NonNullable<ModelContextWindow>, string> = {
  65536: "64K", 128000: "128K", 200000: "200K", 262144: "256K", 524288: "512K", 1000000: "1M",
};

export function ProviderDialog({ onClose }: { onClose: () => void }) {
  const provider = useQuery(providerQueryOptions());
  const d = provider.data;
  const [form, setForm] = useState(() => providerFormState(d));
  const [showApiKey, setShowApiKey] = useState(false);
  const patch = (change: Partial<typeof form>) => setForm((c) => ({ ...c, ...change }));

  useEffect(() => {
    if (d !== undefined) setForm(providerFormState(d));
  }, [d?.api, d?.base_url, d?.model, d?.api_key, d?.provider, d?.thinking, d?.max_tokens, d?.context_window]);

  const onErr = (fallback: string) => (err: unknown) => toast.error(err instanceof Error ? err.message : fallback);
  const save = useMutation({ mutationFn: saveProviderConfig, onSuccess: () => toast.success("模型配置已保存"), onError: onErr("模型配置保存失败") });
  const clear = useMutation({
    mutationFn: clearProviderConfig,
    onSuccess: () => {
      patch({ api: null, base_url: "", model: "", provider: "", api_key: "", thinking: "high", max_tokens: null, context_window: null });
      toast.success("配置已清除");
    },
    onError: onErr("配置清除失败"),
  });
  const test = useMutation({
    mutationFn: testProvider,
    onSuccess: (r) => (r.ok ? toast.success : toast.error)(`${r.message}（${r.latency_ms} ms）`),
    onError: onErr("模型测试失败"),
  });

  const busy = save.isPending || clear.isPending || test.isPending;
  const formBody = (): ProviderWriteBody | null => {
    try {
      return parseProviderWriteBody({
        api: form.api,
        base_url: form.base_url.trim(),
        model: form.model.trim(),
        api_key: form.api_key,
        provider: form.provider,
        thinking: form.thinking,
        max_tokens: form.max_tokens,
        context_window: form.context_window,
      });
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "模型配置校验失败");
      return null;
    }
  };

  return (
    <Dialog open onOpenChange={(open) => !open && onClose()}>
      <DialogContent aria-describedby={undefined} className="w-[min(34rem,calc(100vw-2rem))] max-w-none gap-4 p-5">
        <div className="min-w-0 pr-10"><DialogTitle className="font-medium tracking-tight">模型配置</DialogTitle></div>
        {provider.isLoading ? <p className="text-sm text-muted-foreground">加载模型配置…</p> : provider.isError ? (
          <p className="text-sm text-destructive">加载失败：{provider.error.message}，请关闭后重试。</p>
        ) : (
          <>
            <div className="space-y-2">
              <label htmlFor="provider-api" className="text-sm font-medium">协议</label>
              <Select value={form.api ?? undefined} onValueChange={(v) => patch({ api: v as ModelApi })}>
                <SelectTrigger id="provider-api" className="w-full" aria-label="协议"><SelectValue placeholder="选择协议" /></SelectTrigger>
                <SelectContent>
                  {API_VALUES.map((v) => <SelectItem key={v} value={v}>{API_LABELS[v]}</SelectItem>)}
                </SelectContent>
              </Select>
            </div>
            <div className="space-y-2">
              <label htmlFor="provider-api-key" className="text-sm font-medium">API Key</label>
              <div className="relative">
                <Input id="provider-api-key" type={showApiKey ? "text" : "password"} className="pr-10" value={form.api_key} onChange={(e) => patch({ api_key: e.target.value })} />
                <button type="button" onClick={() => setShowApiKey((v) => !v)} aria-pressed={showApiKey}
                  aria-label={showApiKey ? "隐藏 API Key" : "显示 API Key"}
                  className="absolute inset-y-0 right-0 flex w-10 items-center justify-center rounded-r-md text-muted-foreground transition-colors hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring/40">
                  {showApiKey ? <EyeOff size={16} /> : <Eye size={16} />}
                </button>
              </div>
            </div>
            <div className="space-y-2">
              <label htmlFor="provider-base-url" className="text-sm font-medium">Base URL</label>
              <Input id="provider-base-url" value={form.base_url} onChange={(e) => patch({ base_url: e.target.value })} />
            </div>
            <div className="grid grid-cols-2 gap-3">
              <div className="space-y-2">
                <label htmlFor="provider-model" className="text-sm font-medium">模型 ID</label>
                <Input id="provider-model" value={form.model} onChange={(e) => patch({ model: e.target.value })} />
              </div>
              <div className="space-y-2">
                <label htmlFor="provider-thinking" className="text-sm font-medium">思考强度</label>
                <Select value={form.thinking} onValueChange={(v) => patch({ thinking: v as ModelThinking })}>
                  <SelectTrigger id="provider-thinking" className="w-full" aria-label="思考强度"><SelectValue /></SelectTrigger>
                  <SelectContent>
                    {THINKING_VALUES.map((v) => <SelectItem key={v} value={v}>{THINKING_LABELS[v]}</SelectItem>)}
                  </SelectContent>
                </Select>
              </div>
            </div>
            <div className="space-y-2">
              <label htmlFor="provider-provider" className="text-sm font-medium">服务标识（可选）</label>
              <Input id="provider-provider" value={form.provider} onChange={(e) => patch({ provider: e.target.value })} />
            </div>
            <div className="grid grid-cols-2 gap-3">
              <div className="space-y-2">
                <label htmlFor="provider-max-tokens" className="text-sm font-medium">最大输出 Token</label>
                <Select
                  value={form.max_tokens === null ? "auto" : String(form.max_tokens)}
                  onValueChange={(v) => patch({ max_tokens: v === "auto" ? null : (Number(v) as NonNullable<ModelMaxTokens>) })}
                >
                  <SelectTrigger id="provider-max-tokens" className="w-full" aria-label="最大输出 Token"><SelectValue /></SelectTrigger>
                  <SelectContent>
                    <SelectItem value="auto">自动</SelectItem>
                    {MAX_TOKENS_PRESETS.map((v) => <SelectItem key={v} value={String(v)}>{MAX_TOKENS_LABELS[v]}</SelectItem>)}
                  </SelectContent>
                </Select>
              </div>
              <div className="space-y-2">
                <label htmlFor="provider-context-window" className="text-sm font-medium">上下文窗口</label>
                <Select
                  value={form.context_window === null ? "auto" : String(form.context_window)}
                  onValueChange={(v) => patch({ context_window: v === "auto" ? null : (Number(v) as NonNullable<ModelContextWindow>) })}
                >
                  <SelectTrigger id="provider-context-window" className="w-full" aria-label="上下文窗口"><SelectValue /></SelectTrigger>
                  <SelectContent>
                    <SelectItem value="auto">自动</SelectItem>
                    {CONTEXT_WINDOW_PRESETS.map((v) => <SelectItem key={v} value={String(v)}>{CONTEXT_WINDOW_LABELS[v]}</SelectItem>)}
                  </SelectContent>
                </Select>
              </div>
            </div>
            <div className="flex flex-wrap items-center justify-end gap-3">
              <Button variant="secondary" disabled={busy} onClick={() => { const b = formBody(); if (b !== null) test.mutate(b); }}>测试模型</Button>
              <Button disabled={busy} onClick={() => { const b = formBody(); if (b !== null) save.mutate(b); }}>保存配置</Button>
              <Button variant="destructive" disabled={busy} onClick={() => clear.mutate()}>清除凭据</Button>
            </div>
          </>
        )}
      </DialogContent>
    </Dialog>
  );
}
