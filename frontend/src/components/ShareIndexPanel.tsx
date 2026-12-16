import { useEffect, useId, useRef, useState, type FormEvent } from "react";
import { shareIndex, ShareIndexHttpError, type ShareDocument, type ShareHit, type ShareIndexStatus } from "@/api/shareIndex";
import { useI18n } from "@/lib/i18n";

type Strings = ReturnType<typeof useI18n>["t"]["settings"]["shareIndex"];

const inputClass = "min-h-12 w-full rounded-xl border border-border bg-bg-base px-3 text-base text-fg-base focus-visible:ring-2 focus-visible:ring-accent";
const buttonClass = "min-h-12 rounded-xl border px-4 text-sm font-semibold focus-visible:ring-2 focus-visible:ring-accent disabled:opacity-50";
const primary = `${buttonClass} border-accent bg-accent text-accent-fg`;
const secondary = `${buttonClass} border-border bg-bg-card text-fg-base hover:bg-bg-muted`;

function message(error: unknown, t: Strings, missing = false): string {
  if (error instanceof ShareIndexHttpError) {
    switch (error.status) {
      case 404: return missing ? t.missing : t.unavailable;
      case 409: return t.busy;
      case 412: return t.blocked;
      case 429: return t.cooldown;
      case 400:
      case 413:
      case 422: return t.invalid;
    }
  }
  return t.unavailable;
}

function runError(code: string, t: Strings): string {
  switch (code) {
    case "authentication": return t.authentication;
    case "mount_denied": return t.denied;
    case "connection":
    case "unavailable": return t.connection;
    case "limit": return t.limit;
    case "source_changed":
    case "source_read": return t.sourceRead;
    case "source_visibility_changed": return t.sourceVisibility;
    case "parse": return t.parse;
    case "interrupted": return t.interrupted;
    default: return t.failed;
  }
}

export function ShareIndexPanel({ initial }: { initial: ShareIndexStatus }) {
  const { t: { settings: { shareIndex: t } }, localeTag } = useI18n();
  const [status, setStatus] = useState(initial);
  const [pending, setPending] = useState<"start" | "clear" | "sync" | "pause" | "revoke" | null>(null);
  const [editing, setEditing] = useState(false);
  const [remember, setRemember] = useState(false);
  const sync = status.sync;
  const catalogue = status.catalogue;
  const canSave = !!sync && sync.state !== "disabled";
  const saved = !!sync && sync.state !== "empty";
  const showForm = !saved || !canSave || editing;
  const [requestError, setRequestError] = useState<string | null>(null);
  const [pollFailed, setPollFailed] = useState(false);
  const busy = ["connecting", "scanning", "publishing"].includes(status.phase);
  const id = useId();
  const [action] = useState(() => shareIndex.formAction());
  const [revealed, setRevealed] = useState(false);
  const posting = useRef(false);

  useEffect(() => {
    if (pending) return;
    const controller = new AbortController();
    let timer: number;
    const refresh = async () => {
      try {
        const next = await shareIndex.status(controller.signal);
        if (!controller.signal.aborted && !posting.current) {
          setStatus(next);
          setPollFailed(false);
        }
      } catch {
        if (!controller.signal.aborted && !posting.current) setPollFailed(true);
      }
      if (!controller.signal.aborted) timer = window.setTimeout(refresh, busy ? 1_200 : 15_000);
    };
    timer = window.setTimeout(refresh, busy ? 1_200 : 0);
    return () => {
      controller.abort();
      window.clearTimeout(timer);
    };
  }, [busy, pending]);

  async function start(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (posting.current || busy || initial.catalogue?.source_id !== catalogue?.source_id) return;
    const form = event.currentTarget;
    const username = form.elements.namedItem("username") as HTMLInputElement;
    const password = form.elements.namedItem("password") as HTMLInputElement;
    posting.current = true;
    setPending("start");
    setRequestError(null);
    setPollFailed(false);
    const persist = canSave && remember;
    const result = shareIndex.start(username.value.trim(), password.value, persist, catalogue?.source_id);
    password.value = "";
    setRevealed(false);
    try {
      setStatus(await result);
      if (persist) {
        setEditing(false);
        setRemember(false);
      }
    } catch (error) {
      setRequestError(persist && error instanceof ShareIndexHttpError && error.status === 503
        ? t.saveFailed : message(error, t));
      // Refresh status without resending credentials. A concurrent run isn't confirmation.
      try {
        setStatus(await shareIndex.status());
      } catch { /* Show the initial error. */ }
    } finally {
      posting.current = false;
      setPending(null);
    }
  }

  async function control(kind: "sync" | "pause" | "revoke" | "clear") {
    if (posting.current) return;
    if (kind === "clear" && !window.confirm(sync?.state === "active" ? t.confirmPause : t.confirm)) return;
    if (kind === "revoke" && !window.confirm(t.confirmRevoke)) return;
    posting.current = true;
    setPending(kind);
    setRequestError(null);
    try {
      setStatus(await shareIndex[kind](catalogue?.source_id));
      setPollFailed(false);
      setEditing(false);
      setRemember(false);
      setRevealed(false);
    } catch (error) {
      setRequestError(message(error, t));
    } finally {
      posting.current = false;
      setPending(null);
    }
  }

  if (initial.catalogue?.source_id !== catalogue?.source_id) {
    return <p role="alert" className="text-sm text-fg-base">{t.changedSource}</p>;
  }

  const last = status.last_success ? new Date(status.last_success) : null;

  return (
    <div className="space-y-6 select-text">
      <div className="space-y-3 text-sm">
        <p className="break-words text-fg-base"><strong>{t.source}:</strong> {status.source_label}</p>
        {catalogue && <p className="text-fg-muted">{t.catalogueHelp}</p>}
        {sync && saved && (
          <>
            <div role="status" className="space-y-1 text-fg-muted">
              {status.phase === "connecting" && sync.state === "blocked" ? <p>{t.verifying}</p> : (
                <>
                  {sync.state === "active" && sync.next_run && (
                    <>
                      <p className="font-medium text-fg-base">{t.active(sync.interval_minutes)}</p>
                      <p>{t.next}: {new Date(sync.next_run).toLocaleString(localeTag)}</p>
                    </>
                  )}
                  {sync.state === "paused" && <p>{t.paused}</p>}
                  {sync.state === "blocked" && <p className="text-danger">{t.blocked}</p>}
                  {sync.state === "disabled" && <p>{t.disabled}</p>}
                </>
              )}
            </div>
            <div className="flex flex-wrap gap-2">
              {(sync.state === "active" || sync.state === "paused") && (
                <button type="button" className={primary} disabled={busy || pending !== null} onClick={() => void control("sync")}>
                  {sync.state === "paused" ? t.resume : t.now}
                </button>
              )}
              {sync.state === "active" && (
                <button type="button" className={secondary} disabled={pending !== null} onClick={() => void control("pause")}>{t.pause}</button>
              )}
              {canSave && (
                <button type="button" className={sync.state === "blocked" ? primary : secondary} disabled={busy || pending !== null}
                  aria-expanded={editing} onClick={() => {
                    setEditing(!editing);
                    setRemember(!editing);
                    setRevealed(false);
                  }}>
                  {editing ? t.cancel : t.update}
                </button>
              )}
              <button type="button" className={secondary} disabled={pending !== null} onClick={() => void control("revoke")}>{t.revoke}</button>
            </div>
          </>
        )}
      </div>
      {showForm && status.phase === "connecting" && canSave && (
        <p role="status" className="text-sm text-fg-muted">{t.verifying}</p>
      )}
      {showForm && !(status.phase === "connecting" && canSave) && (
        <form key={catalogue?.source_id} method="post" action={action} aria-labelledby={`${id}-connect`} aria-describedby={`${id}-help`} onSubmit={start} className="max-w-lg space-y-4">
          <fieldset disabled={busy || pending !== null} className="space-y-3">
            <legend id={`${id}-connect`} className="text-sm font-semibold text-fg-base">{saved && canSave ? t.update : t.start}</legend>
            <div className="space-y-1">
              <label htmlFor={`${id}-username`} className="text-sm font-medium text-fg-base">{t.username} <span aria-hidden="true">*</span></label>
              <input id={`${id}-username`} name="username" className={inputClass} type="text" autoComplete="username" autoCapitalize="none" autoCorrect="off" spellCheck={false} maxLength={128} required />
            </div>
            <div className="space-y-1">
              <label htmlFor={`${id}-password`} className="text-sm font-medium text-fg-base">{t.password} <span aria-hidden="true">*</span></label>
              <div className="flex gap-2 [&>button]:shrink-0 [&>input]:min-w-0">
                <input id={`${id}-password`} name="password" className={inputClass} type={revealed ? "text" : "password"} autoComplete="off" maxLength={512} aria-describedby={`${id}-help`} required />
                <button type="button" aria-controls={`${id}-password`} aria-pressed={revealed} className={secondary} onClick={() => setRevealed((value) => !value)}>{t.reveal}</button>
              </div>
            </div>
            {sync && canSave && (
              <label className="flex cursor-pointer items-start gap-2 text-sm text-fg-base">
                <input type="checkbox" className="mt-0.5 h-4 w-4 shrink-0 accent-accent" checked={remember} onChange={(event) => setRemember(event.target.checked)} />
                {t.remember(sync.interval_minutes)}
              </label>
            )}
            <div id={`${id}-help`} className="space-y-1 text-sm leading-relaxed text-fg-muted">
              <p>{canSave && remember ? t.saveHelp : saved ? t.onceHelp : t.help}</p>
              {window.location.protocol === "http:" && <p className="font-medium text-fg-base">{t.httpWarning}</p>}
            </div>
            <button type="submit" className={primary}>
              {pending === "start" ? t.starting : canSave && remember ? saved ? t.replace : t.save : t.start}
            </button>
          </fieldset>
        </form>
      )}

      <div className="rounded-xl border border-border bg-bg-base p-4 sm:p-5">
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div role="status" className="space-y-1 text-sm text-fg-muted">
            <p className="font-semibold text-fg-base">{t.status}: {catalogue && status.phase === "scanning" ? t.scanningCatalogue : t.phase[status.phase]}</p>
            <p>{t.last}: {last && !Number.isNaN(last.valueOf()) ? last.toLocaleString(localeTag) : t.never}</p>
            {catalogue && status.phase === "scanning" && <p>{t.scanProgress(catalogue.scanned)}</p>}
            {catalogue && last && (
              <>
                <p>{t.catalogueTotals(catalogue.files, catalogue.folders)}</p>
                <p>{t.catalogueDelta(catalogue.added, catalogue.modified, catalogue.missing)}</p>
              </>
            )}
            {!catalogue && status.phase === "succeeded" && <p>{t.counts(status.indexed, status.unchanged, status.skipped)}</p>}
            {status.error && <p className="text-danger">{runError(status.error, t)}</p>}
            {pollFailed && <p className="text-danger">{t.unavailable}</p>}
          </div>
          <button type="button" className={secondary} disabled={pending !== null || (!last && !busy)} onClick={() => void control("clear")}>
            {pending === "clear" ? t.clearing : t.clear}
          </button>
        </div>
        {requestError != null && <p role="alert" className="mt-2 text-sm text-danger">{requestError}</p>}
      </div>

      {status.last_success && <ShareSearch key={status.last_success} source={catalogue?.source_id} />}
    </div>
  );
}

function ShareSearch({ source }: { source?: string }) {
  const { t: { settings: { shareIndex: t } } } = useI18n();
  const [hits, setHits] = useState<ShareHit[] | null>(null);
  const [searching, setSearching] = useState(false);
  const [opening, setOpening] = useState(false);
  const [preview, setPreview] = useState<ShareDocument | null>(null);
  const [error, setError] = useState<string | null>(null);
  const searchRequest = useRef<AbortController>();
  const previewRequest = useRef<AbortController>();
  const id = useId();
  const [action] = useState(() => shareIndex.searchAction());

  useEffect(() => () => {
    searchRequest.current?.abort();
    previewRequest.current?.abort();
  }, []);

  async function search(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const query = String(new FormData(event.currentTarget).get("query") ?? "").trim();
    searchRequest.current?.abort();
    previewRequest.current?.abort();
    setOpening(false);
    setPreview(null);
    setHits(null);
    setError(null);
    if (!query) {
      setSearching(false);
      setError(t.invalid);
      return;
    }
    const request = new AbortController();
    searchRequest.current = request;
    setSearching(true);
    try {
      const matches = await shareIndex.search(query, request.signal, source);
      if (!request.signal.aborted) setHits(matches);
    } catch (err) {
      if (!request.signal.aborted) setError(message(err, t));
    } finally {
      if (!request.signal.aborted) setSearching(false);
    }
  }

  async function open(documentId: string) {
    previewRequest.current?.abort();
    const request = new AbortController();
    previewRequest.current = request;
    setOpening(true);
    setPreview(null);
    setError(null);
    try {
      const document = await shareIndex.preview(documentId, request.signal);
      if (!request.signal.aborted) setPreview(document);
    } catch (err) {
      if (!request.signal.aborted) setError(message(err, t, true));
    } finally {
      if (!request.signal.aborted) setOpening(false);
    }
  }

  return (
    <section aria-labelledby={`${id}-title`} className="space-y-3 border-t border-border pt-5">
      <h3 id={`${id}-title`} className="text-base font-semibold text-fg-base">{source ? t.pathsTitle : t.searchTitle}</h3>
      <p className="text-sm text-fg-muted">{t.stale}</p>
      <form method="post" action={action} role="search" aria-labelledby={`${id}-title`} onSubmit={search} className="space-y-1">
        <label htmlFor={`${id}-query`} className="text-sm font-medium text-fg-base">{source ? t.pathQuery : t.query}</label>
        <div className="flex flex-wrap gap-2 sm:flex-nowrap">
          <input id={`${id}-query`} type="search" name="query" className={inputClass} maxLength={160} required />
          <button type="submit" className={primary} disabled={searching}>{searching ? t.searching : t.search}</button>
        </div>
      </form>
      <div role="status" className="text-sm text-fg-muted">
        {searching ? t.searching : opening ? t.loadingPreview : hits?.length === 0 ? t.empty : hits ? t.matches(hits.length) : null}
      </div>
      {error && <p role="alert" className="text-sm text-danger">{error}</p>}
      {hits && hits.length > 0 && (
        <ul className="divide-y divide-border rounded-xl border border-border">
          {hits.map((hit) => (
            <li key={hit.id}>
              {source ? (
                <div className="break-words px-4 py-3 text-sm text-fg-base">
                  <p>{hit.path}</p>
                  <p className="mt-1 text-fg-muted">{hit.excerpt}</p>
                </div>
              ) : (
                <button type="button" className="block min-h-12 w-full whitespace-normal break-words px-4 py-3 text-left hover:bg-bg-muted focus-visible:ring-2 focus-visible:ring-accent"
                  onClick={() => void open(hit.id)} aria-controls={`${id}-preview`}>
                <span className="block text-sm font-semibold text-fg-base">{hit.path}</span>
                <span className="mt-1 block text-sm text-fg-muted">{hit.excerpt}</span>
                </button>
              )}
            </li>
          ))}
        </ul>
      )}
      <div id={`${id}-preview`}>
        {preview && (
          <section aria-labelledby={`${id}-preview-title`} className="space-y-2 rounded-xl border border-border bg-bg-base p-4">
            <div className="flex flex-wrap items-start justify-between gap-2">
              <div className="min-w-0">
                <h4 id={`${id}-preview-title`} className="text-sm font-semibold text-fg-base">{t.preview}</h4>
                <p className="break-words text-sm text-fg-muted">{preview.path}</p>
              </div>
              <button type="button" className={secondary} onClick={() => setPreview(null)}>{t.closePreview}</button>
            </div>
            <pre tabIndex={0} aria-labelledby={`${id}-preview-title`} className="max-h-96 overflow-auto whitespace-pre-wrap break-words font-sans text-sm leading-relaxed text-fg-base">{preview.text}</pre>
          </section>
        )}
      </div>
    </section>
  );
}
