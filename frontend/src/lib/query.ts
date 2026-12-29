import { QueryClient } from "@tanstack/react-query";

export const queryClient = new QueryClient({
  defaultOptions: { queries: { staleTime: 30_000, retry: 1 } },
});

export const WORKOUT_QUERY_KEY = ["workout"] as const;
export const PLAN_QUERY_KEY = ["plan"] as const;
export const EXERCISE_EQUIPMENT_QUERY_KEY = ["exercise-equipment"] as const;
export const PROVIDER_QUERY_KEY = ["provider"] as const;
export const HEALTH_QUERY_KEY = ["health-sync"] as const;
export const HEALTH_CONFIG_QUERY_KEY = ["health-sync-config"] as const;
export const MEMORY_PREVIEW_QUERY_KEY = ["memory-preview"] as const;
