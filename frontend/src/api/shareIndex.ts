import { getApiToken, getBaseUrl } from "@/api/client";

const SHARE_PHASES = [
  "idle", "connecting", "scanning", "publishing", "succeeded", "failed", "interrupted",
] as const;

export type SharePhase = (typeof SHARE_PHASES)[number];

export interface ShareIndexStatus {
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
  return { source_label, phase, error, last_success, indexed, unchanged, skipped };
}

function hit(value: unknown): ShareHit {
  const { id, path, excerpt } = record(value);
  if (typeof id !== "string" || typeof path !== "string" || typeof excerpt !== "string") {
    throw new ShareIndexHttpError(502);
  }
  return { id, path, excerpt };
}

async function request(path: string, init: RequestInit = {}): Promise<unknown> {
  const url = endpoint(path);
  const token = getApiToken();
  if (!token) throw new ShareIndexHttpError(401);
  // Do not reuse the general request wrapper: it follows redirects and reflects
  // arbitrary HTTP error bodies. This endpoint handles a one-time SMB secret.
  const response = await fetch(url, {
    ...init,
    headers: {
      Authorization: `Bearer ${token}`,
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
  start: async (username: string, password: string) => status(await request("/runs", {
    method: "POST", body: JSON.stringify({ username, password }),
  })),
  clear: async () => status(await request("/index", { method: "DELETE" })),
  search: async (query: string, signal?: AbortSignal): Promise<ShareHit[]> => {
    const { hits } = record(await request("/search", {
      method: "POST", body: JSON.stringify({ query }), signal,
    }));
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
