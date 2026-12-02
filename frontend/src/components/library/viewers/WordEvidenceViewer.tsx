import { useEffect, useRef, useState } from "react";

import { authHeaders, fileEntries, maybeAuthDownload, type WordEvidence } from "@/api/client";
import { useI18n } from "@/lib/i18n";

import type { ViewerLocator } from "../FileViewer";

export function WordEvidenceView({ entryId, locator, onOpenOriginal }: {
  entryId: string;
  locator: ViewerLocator;
  onOpenOriginal: () => void;
}) {
  const { t } = useI18n();
  const [evidence, setEvidence] = useState<WordEvidence | null>(null);
  const [failed, setFailed] = useState(false);
  const [image, setImage] = useState<string | null>(null);
  const [imageFailed, setImageFailed] = useState(false);
  const quoteRef = useRef<HTMLElement>(null);
  const { revisionId, sourceMapId, sourceRange } = locator;
  useEffect(() => {
    if (!revisionId || !sourceMapId) {
      setFailed(true);
      return;
    }
    const controller = new AbortController();
    let objectUrl: string | undefined;
    const signal = controller.signal;
    void fileEntries.wordEvidence(entryId, revisionId, sourceMapId, sourceRange, signal).then(async (data) => {
      if (signal.aborted) return;
      setEvidence(data);
      if (!data.figure || data.figure.download_name) return;
      try {
        const r = await fetch(fileEntries.wordFigureUrl(entryId, revisionId, sourceMapId), {
          signal, headers: authHeaders(),
        });
        if (!r.ok) throw new Error(`HTTP ${r.status}`);
        const blob = await r.blob();
        if (signal.aborted) return;
        objectUrl = URL.createObjectURL(blob);
        setImage(objectUrl);
      } catch {
        if (!signal.aborted) setImageFailed(true);
      }
    }, () => {
      if (!signal.aborted) setFailed(true);
    });
    return () => {
      controller.abort();
      if (objectUrl) URL.revokeObjectURL(objectUrl);
    };
  }, [entryId, revisionId, sourceMapId, sourceRange]);

  useEffect(() => {
    quoteRef.current?.scrollIntoView({ block: "nearest" });
  }, [evidence]);

  const address = evidence?.locator;
  const paragraph = address?.paragraph ?? address?.story_paragraph;
  const parts = address ? [
    address.word_part,
    address.footnote_id ? t.viewer.wordFootnote(address.footnote_id) : null,
    paragraph ? t.viewer.wordParagraph(paragraph) : null,
    address.table ? t.viewer.wordTable(address.table) : null,
    address.row ? t.viewer.wordRow(address.row) : null,
    address.column ? t.viewer.wordColumn(address.column) : null,
    address.textbox ? t.viewer.wordTextbox(address.textbox, address.textbox_paragraph ?? 1) : null,
  ].filter(Boolean) : [];
  return (
    <section className="h-full overflow-auto select-text px-4 py-5 sm:px-6" aria-label={t.viewer.wordEvidenceTitle}>
      <div className="mx-auto max-w-3xl">
        <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border pb-3">
          <h2 className="text-base font-semibold text-fg-base">{t.viewer.wordEvidenceTitle}</h2>
          <button type="button" onClick={onOpenOriginal} className="text-sm text-accent hover:underline">
            {t.viewer.wordOpenOriginal}
          </button>
        </div>
        {failed && <p role="alert" className="mt-4 text-sm text-danger">{t.viewer.wordEvidenceUnavailable}</p>}
        {!failed && !evidence && <p role="status" className="mt-4 text-sm text-fg-muted">{t.viewer.wordEvidenceLoading}</p>}
        {evidence && (
          <>
            <p className="mt-3 break-words text-sm font-medium text-fg-base">
              {evidence.exact_location && parts.length ? parts.join(" · ") : t.viewer.wordFileOnly}
            </p>
            <p className="mt-1 break-all font-mono text-xs text-fg-muted">{evidence.revision_id} / {evidence.source_map_id}</p>
            {evidence.kind === "ocr" && <p className="mt-3 text-sm text-fg-muted">{t.viewer.wordOcrNotice}</p>}
            <blockquote className="mt-4 whitespace-pre-wrap break-words border-l-2 border-accent bg-bg-subtle px-4 py-3 text-sm leading-relaxed text-fg-base">
              {evidence.before}
              {evidence.quote !== null && <mark ref={quoteRef} className="rounded-sm bg-amber-200 text-slate-950">{evidence.quote}</mark>}
              {evidence.after}
            </blockquote>
            {evidence.figure?.download_name && revisionId && sourceMapId && (
              <a className="mt-4 inline-block text-sm text-accent hover:underline"
                href={fileEntries.wordFigureUrl(entryId, revisionId, sourceMapId)}
                download={evidence.figure.download_name}
                onClick={(e) => maybeAuthDownload(e, e.currentTarget.href, evidence.figure?.download_name ?? undefined)}>
                {t.viewer.wordFigureDownload}
              </a>
            )}
            {image && <img className="mt-4 max-h-[60vh] max-w-full object-contain" src={image} alt={t.viewer.wordEvidenceFigure} />}
            {imageFailed && <p role="status" className="mt-3 text-sm text-fg-muted">{t.viewer.wordFigureUnavailable}</p>}
          </>
        )}
      </div>
    </section>
  );
}
