// Owner-only pilot for an isolated InnovateX Agent scope. The caller owns its
// MCP connection and supplies the Agent identity, deadline and allowed tools.
import { createHash, randomUUID } from 'node:crypto'

const search = 'mcp__library__share_search'
const read = 'mcp__library__share_read'
const readPage = 'mcp__library__share_read_page'

const publicErrors = new Set([
  'busy', 'grant_unavailable',
  'invalid_query', 'invalid_terms', 'ambiguous_scope', 'invalid_read',
  'invalid_page', 'page_unavailable', 'unavailable_candidate', 'source_changed', 'unknown_tool',
])

function pageFingerprint(image) {
  if (image?.type !== 'image' || image.mimeType !== 'image/jpeg' ||
      typeof image.data !== 'string' || 'attachment' in image) return null
  const bytes = Buffer.from(image.data, 'base64')
  // Node's base64 decoder accepts incomplete input and non-alphabet characters.
  if (bytes.length < 5 || bytes[0] !== 0xff || bytes[1] !== 0xd8 || bytes[2] !== 0xff ||
      bytes.at(-2) !== 0xff || bytes.at(-1) !== 0xd9 || bytes.toString('base64') !== image.data) return null
  return createHash('sha256').update(bytes).digest('hex')
}

function uniqueSpan(passage, quote) {
  if (typeof quote !== 'string' || !quote.trim()) return null
  const offset = passage.text.indexOf(quote)
  if (offset < 0 || offset !== passage.text.lastIndexOf(quote)) return null
  // Python indexes Unicode code points, JS string indices count UTF-16 units.
  const start = passage.start + Array.from(passage.text.slice(0, offset)).length
  return { start, end: start + Array.from(quote).length }
}

function withoutOptionalRewrite(raw) {
  let args
  try { args = JSON.parse(raw) } catch { return null }
  if (!args || typeof args !== 'object' || Array.isArray(args) ||
      !Object.hasOwn(args, 'rewrite_terms') || Object.hasOwn(args, 'terms')) return null
  const { rewrite_terms: discarded, ...original } = args
  return original
}

// Keep one instance per private investigation. The regular AgentLoop supplies
// log: {turn, step}, which records arguments and result content in the Session.
// Only enable pages with the same private MCP client's bound callTool. The
// regular InnovateX image bridge can save attachments even without a log.
export function shareInvestigation({ tools, agent, signal, callTool }) {
  if (!tools || !agent || !signal) throw new TypeError('Private Agent scope required')
  const evidence = new Map()
  const pageCandidates = new Set()
  let closed = false

  function close() {
    closed = true
    evidence.clear()
    pageCandidates.clear()
    signal.removeEventListener('abort', close)
  }
  signal.addEventListener('abort', close, { once: true })

  function requireOpen() {
    if (closed || signal.aborted) throw new Error('Investigation closed')
  }

  function failed(code) {
    evidence.clear()
    if (['source_changed', 'grant_unavailable', 'busy'].includes(code)) pageCandidates.clear()
    return { error: publicErrors.has(code) ? code : 'unavailable' }
  }

  function payloadOf(result, expectedBlocks, canRetryRewrite = false) {
    const blocks = result?.content
    if (!Array.isArray(blocks) || blocks.length !== (result.isError ? 1 : expectedBlocks) ||
        blocks[0]?.type !== 'text' || typeof blocks[0].text !== 'string') return failed()
    // The native registry prefixes error content. A SyntaxError can also echo source text.
    let payload
    try {
      const raw = blocks[0].text
      payload = JSON.parse(result.isError ? raw.replace(/^Error: /, '') : raw)
    } catch {
      return failed()
    }
    // This validation error precedes any backend search. Keep existing evidence
    // in place until the retry resolves so concurrent invalidations still win.
    if (canRetryRewrite && payload?.error === 'invalid_terms') return { error: 'invalid_terms' }
    if (result.isError || payload?.error) return failed(payload?.error)
    return payload
  }

  async function dispatch(call, canRetryRewrite = false) {
    requireOpen()
    let batch
    try {
      batch = await tools.execute({ agent, signal, calls: [call] })
    } catch {
      // The transport exception can contain the entire private response.
      requireOpen()
      return failed()
    }
    requireOpen()
    const entries = batch?.results
    const item = entries?.[0]
    if (entries?.length !== 1 || item?.callId !== call.id) return failed()
    const payload = payloadOf(item.result, 1, canRetryRewrite)
    if (payload?.error) return payload
    const rows = call.name === search ? payload?.hits : payload?.passages
    if (!Array.isArray(rows) || rows.some(row => typeof row?.id !== 'string')) return failed()
    return payload
  }

  async function fetchPage({ candidate_id, page }) {
    requireOpen()
    if (!pageCandidates.has(candidate_id)) return failed('unavailable_candidate')
    let result
    try {
      result = await callTool({ name: 'share_read_page', arguments: { candidate_id, page } }, { signal })
    } catch {
      requireOpen()
      return failed()
    }
    requireOpen()
    const payload = payloadOf(result, 2)
    if (payload?.error) return payload
    if (!pageCandidates.has(candidate_id) || payload?.candidate_id !== candidate_id ||
        payload.page !== page || typeof payload.evidence_id !== 'string' || !payload.evidence_id.trim()) {
      return failed()
    }
    const image = result.content[1]
    const fingerprint = pageFingerprint(image)
    if (!fingerprint) return failed()
    return {
      evidence_id: payload.evidence_id, fingerprint,
      image: { type: image.type, mimeType: image.mimeType, data: image.data },
    }
  }

  async function invokePage(raw) {
    let args
    try {
      args = JSON.parse(raw)
    } catch {
      return failed('invalid_page')
    }
    if (typeof args?.candidate_id !== 'string' || !args.candidate_id ||
        !Number.isSafeInteger(args.page) || args.page < 1 || Object.keys(args).length !== 2) {
      return failed('invalid_page')
    }
    const result = await fetchPage(args)
    requireOpen()
    if (result.error) return result
    if (!pageCandidates.has(args.candidate_id)) return failed('unavailable_candidate')
    const { evidence_id, fingerprint, image } = result
    if (evidence.has(evidence_id)) return failed()
    evidence.set(evidence_id, { ...args, fingerprint })
    return { ...args, evidence_id, image }
  }

  async function invoke(call) {
    if (call.name !== search && call.name !== read &&
        !(call.name === readPage && typeof callTool === 'function')) return { error: 'unknown_tool' }
    if (typeof call.id !== 'string' || !call.id || typeof call.arguments !== 'string') {
      return failed()
    }
    if (call.name === readPage) return invokePage(call.arguments)
    const request = { type: 'tool-call', id: call.id, name: call.name, arguments: call.arguments }
    const original = request.name === search ? withoutOptionalRewrite(request.arguments) : null
    let result = await dispatch(request, original !== null)
    requireOpen()
    if (original && result.error === 'invalid_terms') {
      result = await dispatch({ ...request, id: randomUUID(), arguments: JSON.stringify(original) })
      requireOpen()
      if (!result.error) result = { ...result, rewrite_discarded: true }
    }
    if (result.error) return result
    if (request.name === search) {
      for (const hit of result.hits) {
        if (hit.page_readable === true) pageCandidates.add(hit.id)
        else pageCandidates.delete(hit.id)
      }
      return result
    }
    for (const passage of result.passages) {
      if (passage.status === 'no_match' || passage.status === 'end') continue
      if (typeof passage.evidence_id !== 'string' || !passage.evidence_id ||
          evidence.has(passage.evidence_id) || typeof passage.text !== 'string' ||
          !Number.isSafeInteger(passage.start) || passage.start < 0 ||
          passage.end !== passage.start + Array.from(passage.text).length) return failed()
      evidence.set(passage.evidence_id, { request, passage: { ...passage } })
    }
    return result
  }

  // Re-read through the same MCP session. P22 fences the candidate IDs on
  // source changes. Check the original window as well as the exact quote.
  async function verify(citations) {
    if (closed || !Array.isArray(citations) || !citations.length) return null
    const replays = new Map()
    const verified = []
    for (const citation of citations) {
      const evidence_id = citation?.evidence_id
      const saved = evidence.get(evidence_id)
      if (!saved) return null
      if (saved.page !== undefined) {
        if (citation.page !== saved.page || Object.keys(citation).length !== 2 || 'quote' in citation) return null
        if (!replays.has(saved)) {
          const fresh = await fetchPage(saved)
          if (fresh.fingerprint !== saved.fingerprint || evidence.get(evidence_id) !== saved) {
            evidence.clear()
            return null
          }
          replays.set(saved, fresh.fingerprint)
        }
        verified.push({ id: saved.candidate_id, evidence_id, page: saved.page })
        continue
      }
      if ('page' in citation) return null
      const { request, passage } = saved
      const span = uniqueSpan(passage, citation.quote)
      if (!span) return null
      if (!replays.has(request)) {
        const current = await dispatch({ ...request, id: randomUUID() })
        if (!Array.isArray(current.passages)) return null
        replays.set(request, current.passages)
      }
      const fresh = replays.get(request).find(row => row.id === passage.id)
      if (!fresh?.evidence_id || fresh.start !== passage.start || fresh.end !== passage.end ||
          fresh.text !== passage.text || evidence.get(evidence_id) !== saved) {
        evidence.clear()
        return null
      }
      verified.push({ id: passage.id, evidence_id, ...span })
    }
    return verified
  }

  return { invoke, verify, close }
}
