import { mkdirSync, rmSync } from "node:fs";
import http from "node:http";
import path from "node:path";
import { createServer } from "vite";

export const u = (n) => `${n.toString(16).padStart(8, "0")}-0000-4000-8000-000000000000`;
export const clone = (v) => structuredClone(v);
export const frame = (event, data) => `event: ${event}\ndata: ${JSON.stringify(data)}\n\n`;
export const textBlock = (text) => [{ content_index: 0, type: "text", text }];

export const PROVIDER_FIXTURE = Object.freeze({
  api: "openai-completions",
  base_url: "http://127.0.0.1",
  model: "stability-check",
  api_key: "test-provider-key",
  provider: "stability-check",
});

export function resetTempStorage(relDir) {
  const root = path.resolve(import.meta.dirname, relDir);
  rmSync(root, { recursive: true, force: true });
  mkdirSync(root, { recursive: true });
  localStorage.clear();
  return root;
}

export async function loadSrc(paths) {
  const vite = await createServer({
    appType: "custom",
    logLevel: "silent",
    server: { middlewareMode: true },
  });
  try {
    const mods = [];
    for (const p of paths) mods.push(await vite.ssrLoadModule(p));
    return mods;
  } finally {
    await vite.close();
  }
}

export const jsonRes = (payload, status = 200, extraHeaders = {}) =>
  new Response(JSON.stringify(payload), {
    status,
    headers: { "Content-Type": "application/json", "Cache-Control": "no-store", ...extraHeaders },
  });

export async function withLoopbackServer(handler, fn) {
  const server = http.createServer(handler);
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  const { port } = server.address();
  try {
    return await fn(`http://127.0.0.1:${port}`, server);
  } finally {
    await new Promise((resolve) => server.close(resolve));
  }
}

export const uuidRouteKey = (method, url) =>
  `${method} ${url.replace(/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/gi, ":id")}`;

export function createRouteFetch(onReset) {
  const requests = [];
  let oneShot = new Map();
  let sticky = new Map();
  const setRoute = (name, reply) => {
    const list = oneShot.get(name) ?? [];
    list.push(reply);
    oneShot.set(name, list);
  };
  const setSticky = (name, reply) => sticky.set(name, reply);
  const takeRoute = (name) => {
    const list = oneShot.get(name);
    if (list !== undefined && list.length > 0) return list.shift();
    if (sticky.has(name)) return sticky.get(name);
    throw new Error(`未安排的请求：${name}`);
  };
  const resetRoutes = () => {
    oneShot = new Map();
    sticky = new Map();
    requests.length = 0;
    onReset?.();
  };
  const install = () => {
    globalThis.fetch = async (input, init) => {
      const url = String(input);
      const method = init?.method ?? "GET";
      const body = typeof init?.body === "string" ? JSON.parse(init.body) : null;
      requests.push({ method, url, body });
      const handler = takeRoute(uuidRouteKey(method, url));
      const value = typeof handler === "function" ? await handler({ method, url, body }) : handler;
      if (value instanceof Error) throw value;
      if (value.defer !== undefined) await value.defer;
      return jsonRes(value.payload, value.status);
    };
  };
  return { requests, setRoute, setSticky, resetRoutes, install };
}

export const makeProfile = (overrides = {}) => ({
  goal: "增肌",
  experience: null,
  environment: null,
  availability: null,
  health_notes: null,
  movement_restrictions: null,
  unavailable_equipment: null,
  forbidden_exercise_ids: null,
  height_cm: 175,
  body_weight_kg: 70,
  body_weight_measured_on: null,
  gender: null,
  ...overrides,
});

export const makeExercise = (overrides = {}) => ({
  exercise_id: "0001",
  name: "卧推",
  sets: 4,
  reps: 8,
  duration_seconds: null,
  weight_kg: 60,
  load_convention: "barbell_total",
  rest_seconds: null,
  ...overrides,
});

export const makeRun = (sessionId, runId, requestEntryId, overrides = {}) => {
  const status = overrides.status ?? "running";
  return {
    session_id: sessionId,
    run_id: runId,
    request_entry_id: overrides.request_entry_id ?? requestEntryId,
    last_entry_id: overrides.last_entry_id ?? null,
    status,
    started_at: overrides.started_at ?? 1_700_000_000_000,
    finished_at: overrides.finished_at ?? (status === "running" || status === "interrupted" ? null : 1_700_000_001_000),
    error_code: overrides.error_code ?? null,
    error_message: overrides.error_message ?? null,
    stop_reason: overrides.stop_reason ?? null,
  };
};

export const makeHistory = (sessionId, overrides = {}) => ({
  session: {
    session_id: sessionId,
    title: "stability",
    active_leaf_id: null,
    created_at: 1_700_000_000_000,
    updated_at: 1_700_000_000_000,
    ...overrides.session,
  },
  entries: overrides.entries ?? [],
  runs: overrides.runs ?? [],
  steering: overrides.steering ?? [],
  confirmations: overrides.confirmations ?? [],
  pending_proposals: overrides.pending_proposals ?? [],
});
