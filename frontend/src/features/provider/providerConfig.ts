import { deleteProvider, getProvider, putProvider } from "@/lib/api";
import type { ModelApi, ModelContextWindow, ModelMaxTokens, ModelThinking, ProviderStatusWire, ProviderWriteBody } from "@/lib/contract";
import { PROVIDER_QUERY_KEY, queryClient } from "@/lib/query";

export const NO_VALID_MODEL_CONFIG = "未配置可用模型，无法发起新的运行。";

export const providerQueryOptions = () => ({
  queryKey: PROVIDER_QUERY_KEY,
  queryFn: ({ signal }: { signal: AbortSignal }) => getProvider(signal),
  staleTime: 0,
});

interface ProviderFormState {
  api: ModelApi | null;
  base_url: string;
  model: string;
  api_key: string;
  provider: string;
  thinking: ModelThinking;
  max_tokens: ModelMaxTokens;
  context_window: ModelContextWindow;
}

export const providerFormState = (s: ProviderStatusWire | undefined): ProviderFormState => ({
  api: s?.api ?? null,
  base_url: s?.base_url ?? "",
  model: s?.model ?? "",
  api_key: s?.api_key ?? "",
  provider: s?.provider ?? "",
  thinking: s?.thinking ?? "high",
  max_tokens: s?.max_tokens ?? null,
  context_window: s?.context_window ?? null,
});

export const hasValidProviderConfig = (s: ProviderStatusWire | undefined): boolean =>
  s !== undefined && s.api !== null && s.base_url !== null && s.model !== null && s.api_key !== null && s.provider !== null;

export const providerAllowsInput = (s: ProviderStatusWire | undefined, running: boolean): boolean =>
  running || hasValidProviderConfig(s);

// 变更前后取消读取，防止旧响应覆盖变更结果。
async function mutateProvider(request: () => Promise<ProviderStatusWire>): Promise<ProviderStatusWire> {
  await queryClient.cancelQueries({ queryKey: PROVIDER_QUERY_KEY }, { revert: false });
  const status = await request();
  await queryClient.cancelQueries({ queryKey: PROVIDER_QUERY_KEY }, { revert: false });
  queryClient.setQueryData(PROVIDER_QUERY_KEY, status);
  return status;
}

export const saveProviderConfig = (body: ProviderWriteBody) => mutateProvider(() => putProvider(body));
export const clearProviderConfig = () => mutateProvider(() => deleteProvider());
