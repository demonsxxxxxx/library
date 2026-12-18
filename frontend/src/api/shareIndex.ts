import { getApiToken, getBaseUrl } from "@/api/client";

const SHARE_PHASES = [
  "idle", "connecting", "scanning", "publishing", "succeeded", "failed", "interrupted",
] as const;

export type SharePhase = (typeof SHARE_PHASES)[number];

const SYNC_STATES = ["empty", "active", "paused", "blocked", "disabled"] as const;
export interface ShareSync {
  state: (typeof SYNC_STATES)[number];
  next_run: string | null;
  interval_minutes: number;
}

interface ShareCatalogue {
  source_id: string;
  folders: number;
  files: number;
  added: number;
  modified: number;
  missing: number;
  scanned: number;
}

export interface ShareIndexStatus {
  catalogue?: ShareCatalogue;
  sync?: ShareSync;
  source_label: string;
  phase: SharePhase;
  error: string | null;
  last_success: string | null;
  indexed: number;
  unchanged: number;
  skipped: number;
}

export interface ShareHit {
  id: string;
  path: string;
  excerpt: string;
}

export interface ShareDocument {
  id: string;
  path: string;
  text: string;
}

export class ShareIndexHttpError extends Error {
  constructor(readonly status: number) {
    super(`Share index: HTTP ${status}`);
  }
}

function endpoint(path: string): URL {
  const url = new URL(`${getBaseUrl()}/v1/share-index${path}`, window.location.href);
  if ((url.protocol !== "http:" && url.protocol !== "https:") || url.origin !== window.location.origin || url.username || url.password) {
    throw new ShareIndexHttpError(403);
  }
  return url;
}

function record(value: unknown): Record<string, unknown> {
  if (!value || typeof value !== "object" || Array.isArray(value)) {
    throw new ShareIndexHttpError(502);
  }
  return value as Record<string, unknown>;
}

function syncStatus(value: unknown): ShareSync | undefined {
  if (value === undefined) return undefined; // Manual-only service, including older versions.
  const data = record(value);
  const state = SYNC_STATES.find((item) => item === data.state);
  const { next_run, interval_minutes } = data;
  if (
    state === undefined || typeof interval_minutes !== "number" || !Number.isInteger(interval_minutes) ||
    interval_minutes <= 0 || (next_run !== null && (typeof next_run !== "string" || !Number.isFinite(Date.parse(next_run)))) ||
    (state === "active") !== (next_run !== null)
  ) throw new ShareIndexHttpError(502);
  return { state, next_run, interval_minutes };
}

function catalogueStatus(value: unknown): ShareCatalogue | undefined {
  if (value === undefined) return undefined;
  const { source_id, folders, files, added, modified, missing, scanned } = record(value);
  const count = (n: unknown): n is number => typeof n === "number" && Number.isSafeInteger(n) && n >= 0;
  if (typeof source_id !== "string" || !/^[a-zA-Z0-9._-]{1,128}$/.test(source_id) ||
    !count(folders) || !count(files) || !count(added) || !count(modified) || !count(missing) || !count(scanned)
  ) throw new ShareIndexHttpError(502);
  return { source_id, folders, files, added, modified, missing, scanned };
}

function status(value: unknown): ShareIndexStatus {
  const data = record(value);
  const phase = SHARE_PHASES.find((item) => item === data.phase);
  const { source_label, error, last_success, indexed, unchanged, skipped } = data;
  if (
    phase === undefined || typeof source_label !== "string" ||
    (error !== null && typeof error !== "string") ||
    (last_success !== null && typeof last_success !== "string") ||
    typeof indexed !== "number" || typeof unchanged !== "number" || typeof skipped !== "number"
  ) throw new ShareIndexHttpError(502);
  return { source_label, phase, error, last_success, indexed, unchanged, skipped, sync: syncStatus(data.sync), catalogue: catalogueStatus(data.catalogue) };
}

function hit(value: unknown): ShareHit {
  const { id, path, excerpt } = record(value);
  if (typeof id !== "string" || typeof path !== "string" || typeof excerpt !== "string") {
    throw new ShareIndexHttpError(502);
  }
  return { id, path, excerpt };
}

async function request(path: string, init: RequestInit = {}, source?: string): Promise<unknown> {
  const url = endpoint(path);
  const token = getApiToken();
  if (!token) throw new ShareIndexHttpError(401);
  // Do not reuse the general request wrapper: it follows redirects and reflects
  // arbitrary HTTP error bodies. Only explicit form submissions carry SMB credentials.
  const response = await fetch(url, {
    ...init,
    headers: {
      Authorization: `Bearer ${token}`,
      ...(source ? { "X-Share-Source": source } : {}),
      ...(init.body ? { "Content-Type": "application/json" } : {}),
    },
    mode: "same-origin",
    credentials: "omit",
    redirect: "error",
    cache: "no-store",
    referrerPolicy: "no-referrer",
    signal: init.signal
      ? AbortSignal.any([init.signal, AbortSignal.timeout(15_000)])
      : AbortSignal.timeout(15_000),
  });
  if (!response.ok) throw new ShareIndexHttpError(response.status);
  return response.json();
}

export const shareIndex = {
  formAction: () => endpoint("/runs").href,
  searchAction: () => endpoint("/search").href,
  status: async (signal?: AbortSignal) => status(await request("", { signal })),
  start: async (username: string, password: string, remember = false, source?: string) => status(await request(remember ? "/authorization" : "/runs", {
    method: "POST", body: JSON.stringify({ username, password }),
  }, source)),
  sync: async (source?: string) => status(await request("/sync", { method: "POST" }, source)),
  pause: async (source?: string) => status(await request("/pause", { method: "POST" }, source)),
  revoke: async (source?: string) => status(await request("/authorization", { method: "DELETE" }, source)),
  clear: async (source?: string) => status(await request("/index", { method: "DELETE" }, source)),
  search: async (query: string, signal?: AbortSignal, source?: string): Promise<ShareHit[]> => {
    const { hits } = record(await request("/search", {
      method: "POST", body: JSON.stringify({ query }), signal,
    }, source));
    if (!Array.isArray(hits)) throw new ShareIndexHttpError(502);
    return hits.map(hit);
  },
  preview: async (documentId: string, signal?: AbortSignal): Promise<ShareDocument> => {
    const { id, path, text } = record(await request(`/documents/${encodeURIComponent(documentId)}`, { signal }));
    if (id !== documentId || typeof path !== "string" || typeof text !== "string") {
      throw new ShareIndexHttpError(502);
    }
    return { id: documentId, path, text };
  },
};
