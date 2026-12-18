import { useEffect, useState } from "react";
import { ApiError, pdfRevisions, type PdfRegion, type PdfRevisionPage } from "@/api/client";
import { useI18n } from "@/lib/i18n";
import { PdfView } from "./PdfViewer";
import { useAuthObjectUrl } from "./ViewerShared";

const button = "rounded-md border border-border px-2 py-1 disabled:opacity-50 hover:bg-bg-muted aria-pressed:bg-bg-muted";
function Asset({url, alt}: {url: string; alt: string}) {
  const {src, err} = useAuthObjectUrl(url);
  return err ? <span role="alert">{err}</span> : src ? <img src={src} alt={alt} className="max-h-72 max-w-full object-contain"/> : null;
}
function GridView({grid, label}: {grid: NonNullable<PdfRegion["grid"]>; label: string}) {
  const rows = Array.from({length: grid.rows}, () => [] as typeof grid.cells);
  for (const c of grid.cells) rows[c.row].push(c);
  return <div role="region" aria-label={label} tabIndex={0} className="overflow-auto"><table className="border-collapse text-xs"><caption className="sr-only">{label}</caption><tbody>{rows.map((r, i) =>
    <tr key={i}>{r.sort((a,b)=>a.col-b.col).map(c => { const Tag = c.header ? "th" : "td";
      return <Tag key={c.col} rowSpan={c.rowspan} colSpan={c.colspan} className="border border-border p-1.5">{c.text}</Tag>;
    })}</tr>)}</tbody></table></div>;
}
export function PageProof({url, region, alt}: {url:string; region?:PdfRegion; alt:string}) {
  const [attempt,setAttempt] = useState(0);
  const {src,err} = useAuthObjectUrl(url, true, true, attempt);
  const [failed,setFailed] = useState(false);
  const zh = useI18n().locale === "zh";
  if (failed || err) return <div><span role="alert">{zh ? "无法核对原页。" : "Cannot verify this original page."}</span>{" "}
    <button className={button} onClick={()=>{setFailed(false);setAttempt(a=>a+1);}}>{zh ? "重试" : "Retry"}</button></div>;
  if (!src) return <span role="status">…</span>;
  const box=region?.bbox;
  return <div className="relative w-full"><img src={src} alt={alt} onError={()=>setFailed(true)} className="block w-full"/>
    {box && <div aria-hidden="true" className="pointer-events-none absolute border-2 border-accent bg-accent/10" style={{left:box[0]*100+"%", top:box[1]*100+"%", width:(box[2]-box[0])*100+"%", height:(box[3]-box[1])*100+"%"}}/>}</div>;
}
export function RevisionPdfViewer({entryId,url,page}: {entryId:string;url:string;page:number|null}) {
  const zh=useI18n().locale === "zh";
  const [versions,setVersions]=useState<string[]|null>(null), [rid,setRid]=useState("");
  const [total,setTotal]=useState<{rid:string; pages:number}|null>(null);
  const [data,setData]=useState<PdfRevisionPage|null>(null), [mode,setMode]=useState<"original"|"text"|"layout">("original");
  const [num,setNum]=useState(1), [selection,select]=useState(-1), [busy,setBusy]=useState(false);
  const [allow,setAllow]=useState(false), [available,setAvailable]=useState(false), [error,setError]=useState("");
  useEffect(()=>{
    const controller=new AbortController(); const {signal}=controller;
    pdfRevisions.list(entryId,signal).then(v=>{if(!signal.aborted){setVersions(v.versions);setRid(v.versions[0]||"");setAvailable(v.vision_available);}})
      .catch(e=>{if(!signal.aborted && !(e instanceof ApiError && e.status===404))setError(String(e));});
    return ()=>controller.abort();
  },[entryId]);
  useEffect(()=>{
    if(!rid) return;
    const controller=new AbortController(); const {signal}=controller;
    pdfRevisions.meta(entryId,rid,signal).then(v=>{
      if(!signal.aborted){setTotal({rid:v.revision_id,pages:v.total_pages});setNum(n=>Math.min(n,v.total_pages));}
    }).catch(e=>{if(!signal.aborted)setError(String(e));});
    return ()=>controller.abort();
  },[entryId,rid]);
  const pageCount=total?.rid===rid?total.pages:0;
  const showParsed=mode!=="original";
  useEffect(()=>{
    setData(null);
    if(!showParsed || !pageCount || num>pageCount) return;
    const controller=new AbortController(); const {signal}=controller;
    pdfRevisions.page(entryId,rid,num,signal).then(v=>{if(!signal.aborted)setData(v);})
      .catch(e=>{if(!signal.aborted)setError(String(e));});
    return ()=>controller.abort();
  },[entryId,rid,num,pageCount,showParsed]);
  useEffect(()=>{if(page!=null){setMode("original");setNum(page);select(-1);}},[page]);
  async function build(){setBusy(true);setError("");try{const v=await pdfRevisions.build(entryId,allow);setVersions(old=>[v.revision_id,...(old||[])]);setRid(v.revision_id);setMode("text");}catch(e){setError(String(e));}finally{setBusy(false);}}
  const current=data?.revision_id===rid && data.coverage.page===num ? data : null;
  const base=pdfRevisions.url(entryId,rid), regions=current?.layout?.regions || [];
  const coverage=current?.coverage;
  const artwork=current?.review_disposition==="packaging_artwork";
  const figureOnly=coverage?.warnings.includes("figure_page_archived");
  const imageOnly=coverage?.warnings.includes("image_page_archived_no_text");
  const blank=coverage?.status==="parsed" && coverage.engine==="none" && coverage.warnings.includes("blank_page_verified");
  const pageStatus=artwork ? (zh ? "包装图稿 · 已复核，保留原页" : "Packaging artwork · Reviewed, original retained")
    : blank ? (zh ? "空白页，已跳过" : "Blank page skipped")
    : imageOnly ? (zh ? "未识别到文字 · 原页已保留" : "No text recognized · Original page retained")
    : figureOnly ? (zh ? "图页已归档 · 请核对原图" : "Figure page archived · See original") : `${coverage?.engine} · ${coverage?.status}`;
  const detailWarnings=coverage?.warnings.filter(v=>v!=="figure_page_archived" &&
    !(imageOnly && (v==="image_page_archived_no_text" || v==="paddle_ocr_no_text")));
  return <div className="flex h-full min-h-0 flex-col">
    {versions && <div className="flex flex-wrap items-center gap-2 border-b border-border px-3 py-2 text-xs">
      {([ ["original",zh?"原件":"Original"], ["text",zh?"文字":"Text"], ["layout",zh?"版面":"Layout"] ] as const).map(([id,label])=>
        <button key={id} className={button} disabled={id!=="original"&&!pageCount} aria-pressed={mode===id} onClick={()=>{setError("");setMode(id);}}>{label}</button>)}
      {versions.length>0 && <select aria-label={zh?"解析版本":"Revision"} value={rid} onChange={e=>{setError("");select(-1);setRid(e.target.value);}}>{versions.map(v=><option key={v} value={v}>{v.slice(0,8)}</option>)}</select>}
      {available && <label><input type="checkbox" checked={allow} onChange={e=>setAllow(e.target.checked)}/> {zh?"允许视觉模型补读扫描页":"Allow vision transcription of scan pages"}</label>}
      <button className={button} disabled={busy} onClick={build}>{busy?(zh?"识别中…":"Recognizing…"):(zh?"识别文字与版面":"Recognize text & layout")}</button>
    </div>}
    {error && <p role="alert" className="p-2 text-danger">{error}</p>}
    {mode==="original" ? <PdfView url={url} page={page ?? num}/> : !!pageCount && <>
      <div className="flex items-center gap-3 border-b border-border px-3 py-2 text-sm"><label>{zh?"物理页":"Physical page"} <select value={Math.min(num,pageCount)} onChange={e=>{setError("");setNum(Number(e.target.value));select(-1);}}>{Array.from({length:pageCount},(_,i)=><option key={i+1}>{i+1}</option>)}</select> / {pageCount}</label></div>
      {current && current.original_verification !== "verified" && <p className="border-b border-border px-3 py-2 text-xs text-fg-muted">
        {zh ? "此处显示已存档的解析结果。右侧原页仅在当前文件通过校验后显示。" : "These results are from the archive. The original-page panel displays the page only after verifying the current file."}
      </p>}
      <div className="grid min-h-0 flex-1 grid-cols-1 overflow-auto md:grid-cols-2"><section className="min-w-0 overflow-auto p-4 select-text" aria-label={mode}>
        {artwork && <p className="mb-3 text-xs text-fg-muted">{pageStatus}</p>}
        {!current ? (!error && <span role="status">{zh?"正在加载本页…":"Loading page…"}</span>) : blank ? <p className="mb-3 text-xs text-fg-muted">{pageStatus}</p> : mode==="text" ? <>{!artwork && <p className="mb-3 text-xs text-fg-muted">{pageStatus}{detailWarnings?.map(v=>" · "+v)}</p>}
          {current.segments.map((s,i)=>s.kind==="image"?<Asset key={i} url={base+"/assets/"+s.asset_ids[0]} alt={zh?"存档图件":"Archived image"}/>:<p key={i} className="my-3 whitespace-pre-wrap break-words text-sm">{s.text}</p>)}</>:
          <><p className="mb-3 text-xs text-fg-muted">{!current.layout?.complete ? (current.layout?.warning || (zh?"版面未完整识别":"Layout incomplete")) : (zh?"区域按识别顺序排列；阅读顺序待核对。":"Detected regions; verify reading order against the original.")}</p>
          {!regions.length && <p>{zh?"本页无已识别区域，请核对原页。":"No detected regions on this page; check the original."}</p>}
          {regions.map((r,i)=><div key={i} className="mb-3"><button className={button+" max-w-full text-left text-sm"} aria-pressed={selection===i} onClick={()=>select(i)}>{i+1}. {r.kind}{r.text?" · "+r.text:""}</button>
            {r.caption && <p className="py-1 text-sm">{r.caption}</p>}{r.grid && <GridView grid={r.grid} label={r.caption || (zh?"识别表格":"Recognized table")}/>}</div>)}</>}
      </section><aside className="overflow-auto border-l border-border bg-bg-subtle p-3"><h3 className="mb-2 text-xs font-semibold">{zh?"核对原件":"Verify original"} · {num}</h3>
        {num<=pageCount && <PageProof key={base+num} url={base+"/pages/"+num} region={mode==="layout"?regions[selection]:undefined} alt={(zh?"原件第 ":"Original page ")+num}/>}</aside></div>
    </>}
  </div>;
}
