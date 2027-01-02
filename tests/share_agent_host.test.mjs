import assert from 'node:assert/strict'
import { test } from 'node:test'
import { shareInvestigation } from '../tools/share_agent_host.mjs'

const search = 'mcp__library__share_search'
const read = 'mcp__library__share_read'
const readPage = 'mcp__library__share_read_page'
const text = '📄验收表\n甲 | 15\n乙 | 18'
const quote = { evidence_id: 'e1', quote: '甲 | 15' }
const request = (name, args) => ({ type: 'tool-call', id: 'call', name, arguments: JSON.stringify(args) })

const pageArgs = { candidate_id: 'pdf1', page: 2 }
const pageCitation = { evidence_id: 'p1', page: 2 }
// Synthetic JPEG markers exercise the wire envelope only.
const jpeg = value => Buffer.from([0xff, 0xd8, 0xff, value, 0xff, 0xd9]).toString('base64')
const image = { type: 'image', mimeType: 'image/jpeg', data: jpeg(1) }

function fixture({ callTool, pdfId = 'pdf1' } = {}) {
  const controller = new AbortController()
  const agent = {}
  const calls = []
  const entry = { id: 'file1', start: 20, end: 20 + [...text].length, text }
  const replies = { entry, rejected: false }
  const tools = {
    async execute(input) {
      assert.equal(input.agent, agent)
      assert.equal(input.signal, controller.signal)
      assert.ok(!('log' in input))
      const [call] = input.calls
      calls.push(call)
      const payload = call.name === search
        ? { hits: [{ id: entry.id, title: '交付记录', readable: true }] }
        : { passages: [{ ...entry, evidence_id: 'e' + (calls.length - 1) }] }
      if (payload.hits) payload.hits.push({ id: pdfId, readable: false, page_readable: true })
      const badRewrite = replies.rejectRewrite && Object.hasOwn(JSON.parse(call.arguments), 'rewrite_terms')
      if (!badRewrite && replies.exception) throw replies.exception
      const result = {
        isError: replies.rejected || !!badRewrite,
        content: [{ type: 'text', text: badRewrite ? JSON.stringify({ error: 'invalid_terms' }) : replies.raw ?? (replies.rejected ? 'private error' : JSON.stringify(payload)) }],
        meta: { secret: 'private meta' },
      }
      return { results: [{ callId: call.id, result }] }
    },
  }
  const host = shareInvestigation({ tools, agent, signal: controller.signal, callTool })
  const find = () => host.invoke(request(search, { query: '交付记录' }))
  const fetch = () => host.invoke(request(read, { ids: [entry.id], term: '甲' }))
  return { host, find, fetch, calls, replies, controller }
}

function pageFixture(pdfId) {
  const pageCalls = []
  const reply = { metadata: {}, image: { ...image } }
  const callTool = async (params, options) => {
    pageCalls.push({ params, options })
    if (reply.exception) throw reply.exception
    if (reply.error) {
      return { isError: true, content: [{ type: 'text', text: JSON.stringify({ error: reply.error }) }] }
    }
    const metadata = { ...params.arguments, evidence_id: 'p' + pageCalls.length, ...reply.metadata }
    return { content: reply.content ?? [{ type: 'text', text: JSON.stringify(metadata) }, { ...reply.image }] }
  }
  const context = fixture({ callTool, pdfId })
  const page = (args = pageArgs) => context.host.invoke(request(readPage, args))
  return { ...context, page, pageCalls, reply }
}

test('scoped calls omit session logging and replay a batch once for exact Unicode spans', async () => {
  const { host, find, fetch, calls } = fixture()
  assert.deepEqual(await host.invoke(request('read_files', {})), { error: 'unknown_tool' })
  const result = await find()
  assert.ok(!JSON.stringify(result).includes('private meta'))
  const readResult = await fetch()
  readResult.passages[0].text = 'mutated model view'
  const proofs = await host.verify([quote, { ...quote, quote: '乙 | 18' }])
  assert.deepEqual(proofs.map(({ start, end }) => [start, end]), [[25, 31], [32, 38]])
  assert.equal(calls.length, 3)
  assert.equal(calls[1].arguments, calls[2].arguments)
  assert.notEqual(calls[1].id, calls[2].id)
  host.close()
  assert.equal(await host.verify([quote]), null)
})

test('only exact, unique quotes from a successful read in this investigation can pass', async () => {
  const { host, find, fetch } = fixture()
  await find()
  assert.equal(await host.verify([quote]), null)
  await fetch()
  for (const invalid of ['甲 | 18', ' | ', ' ', '交付记录']) {
    assert.equal(await host.verify([quote, { ...quote, quote: invalid }]), null)
  }
  assert.equal(await fixture().host.verify([quote]), null)
  assert.equal(await host.verify([]), null)
})

test('grant and busy errors clear stale page candidates and text evidence', async () => {
  for (const error of ['grant_unavailable', 'busy']) {
    const { host, find, fetch, page, pageCalls, replies } = pageFixture()
    await find()
    await fetch()
    replies.rejected = true
    replies.raw = 'Error: ' + JSON.stringify({ error, detail: 'private trace' })
    assert.deepEqual(await find(), { error })
    assert.deepEqual(await page(), { error: 'unavailable_candidate' })
    assert.equal(pageCalls.length, 0)
    assert.equal(await host.verify([quote]), null)
  }
})

test('changed source or revoked access cancels the complete citation set', async () => {
  const { host, find, fetch, replies } = fixture()
  await find()
  await fetch()
  replies.entry.text = text.replace('18', '19')
  assert.equal(await host.verify([quote]), null)
  replies.entry.text = text
  replies.rejected = true
  assert.equal(await host.verify([quote]), null)
  assert.deepEqual(await fetch(), { error: 'unavailable' })
  replies.rejected = false
  assert.equal(await host.verify([quote]), null)
})

test('late result after cancellation cannot publish its private text', async () => {
  const { host, find, fetch, controller } = fixture()
  await find()
  const pending = fetch()
  controller.abort()
  await assert.rejects(pending, /closed/)
  assert.equal(await host.verify([quote]), null)
})

test('keep the actionable source change code and discard raw error details', async () => {
  const { find, fetch, replies } = fixture()
  await find()
  replies.rejected = true
  replies.raw = 'Error: {"error":"source_changed"}'
  assert.deepEqual(await fetch(), { error: 'source_changed' })
  replies.raw = 'Error: {"error":"private detail"}'
  assert.deepEqual(await fetch(), { error: 'unavailable' })
})

test('invalid result payload never escapes as a parser error containing source text', async () => {
  const { find, fetch, host, replies } = fixture()
  await find()
  await fetch()
  replies.raw = 'private text, truncated'
  assert.deepEqual(await fetch(), { error: 'unavailable' })
  assert.equal(await host.verify([quote]), null)
})

test('page access requires a dedicated callback and an eligible hit from this investigation', async () => {
  const disabled = fixture()
  await disabled.find()
  assert.deepEqual(await disabled.host.invoke(request(readPage, pageArgs)), { error: 'unknown_tool' })
  assert.equal(disabled.calls.length, 1)
  const a = pageFixture()
  const b = pageFixture('pdf2')
  assert.deepEqual(await a.page(), { error: 'unavailable_candidate' })
  const hits = (await a.find()).hits
  hits[0].page_readable = true
  assert.deepEqual(await a.page({ ...pageArgs, candidate_id: hits[0].id }), { error: 'unavailable_candidate' })
  assert.equal(a.pageCalls.length, 0)
  await a.page()
  await b.find()
  assert.deepEqual(await b.page(), { error: 'unavailable_candidate' })
  assert.equal(await b.host.verify([pageCitation]), null)
  assert.equal(b.pageCalls.length, 0)
  a.host.close()
  assert.equal(await a.host.verify([pageCitation]), null)
  await assert.rejects(a.page(), /closed/)
})

test('raw MCP pages avoid the attachment bridge and replay once per evidence in mixed answers', async () => {
  const { host, find, fetch, page, calls, pageCalls, reply, controller } = pageFixture()
  await find()
  await fetch()
  reply.metadata.secret = 'private metadata'
  reply.image.annotations = { secret: 'private annotation' }
  const result = await page()
  assert.deepEqual(result, { ...pageArgs, evidence_id: 'p1', image })
  result.image.data = jpeg(2)
  result.page = 1
  const proof = { id: 'pdf1', ...pageCitation }
  assert.deepEqual(await host.verify([pageCitation, quote, pageCitation]), [
    proof, { id: 'file1', evidence_id: 'e1', start: 25, end: 31 }, proof,
  ])
  assert.deepEqual(calls.map(call => call.name), [search, read, read])
  assert.equal(pageCalls.length, 2)
  for (const { params, options } of pageCalls) {
    assert.deepEqual(params, { name: 'share_read_page', arguments: pageArgs })
    assert.deepEqual(options, { signal: controller.signal })
  }
  assert.equal(await host.verify([{ ...pageCitation, evidence_id: 'p2' }]), null)
})

test('only an exact physical page may be cited, never a quote from an image or a page from text', async () => {
  const { host, find, fetch, page, pageCalls } = pageFixture()
  await find()
  await fetch()
  await page()
  for (const invalid of [
    { ...pageCitation, page: 1 }, { ...pageCitation, page: '2' }, { evidence_id: 'p1' },
    { ...pageCitation, quote: '' }, { ...pageCitation, quote: quote.quote },
    { evidence_id: 'p1', quote: quote.quote }, { ...quote, page: 2 },
  ]) assert.equal(await host.verify([invalid]), null)
  assert.equal(pageCalls.length, 1)
})

test('reject malformed page requests before invoking the raw MCP client', async () => {
  const { host, find, page, pageCalls } = pageFixture()
  await find()
  const invalidPages = [0, -1, 1.5, '1', true, 2 ** 53].map(number => ({ ...pageArgs, page: number }))
  for (const args of [null, {}, { ...pageArgs, path: 'a.pdf' }, ...invalidPages]) {
    assert.deepEqual(await page(args), { error: 'invalid_page' })
  }
  assert.deepEqual(await host.invoke({ ...request(readPage, {}), arguments: '{' }), { error: 'invalid_page' })
  assert.equal(pageCalls.length, 0)
})

test('reject malformed blocks, attachment projections and invalid JPEG envelopes', async () => {
  const { host, find, page, reply } = pageFixture()
  await find()
  const meta = { type: 'text', text: JSON.stringify({ ...pageArgs, evidence_id: 'p1' }) }
  const unavailable = { error: 'unavailable' }
  for (const content of [
    [meta], [image, meta], [meta, image, image], [meta, { ...image, attachment: {} }],
    [meta, { ...image, type: 'text' }], [meta, { ...image, mimeType: 'image/png' }],
    [meta, { ...image, data: 'YWJj' }], [meta, { ...image, data: image.data + '!' }],
    [{ type: 'text', text: 'truncated private data' }, image],
  ]) {
    reply.content = content
    assert.deepEqual(await page(), unavailable)
  }
  reply.content = undefined
  reply.exception = new Error('private response ' + image.data)
  assert.deepEqual(await page(), unavailable)
  assert.equal(await host.verify([pageCitation]), null)
})

test('changed candidate, page, image, missing proof or revoked grant invalidates the complete answer', async () => {
  for (const changed of [
    { metadata: { candidate_id: 'other' } }, { metadata: { page: 3 } },
    { metadata: { evidence_id: '' } }, { image: { ...image, data: jpeg(2) } },
    { error: 'source_changed' }, { error: 'unavailable_candidate' },
  ]) {
    const { host, find, fetch, page, reply, pageCalls } = pageFixture()
    await find()
    await fetch()
    await page()
    Object.assign(reply, changed)
    assert.equal(await host.verify([quote, pageCitation]), null)
    assert.equal(await host.verify([quote]), null)
    assert.equal(await host.verify([pageCitation]), null)
    assert.equal(pageCalls.length, 2)
  }
})

test('discard raw page error details and forget page candidates on source changes', async () => {
  const { find, page, reply, pageCalls } = pageFixture()
  await find()
  reply.error = 'private server error'
  assert.deepEqual(await page(), { error: 'unavailable' })
  for (const error of ['invalid_page', 'page_unavailable', 'unavailable_candidate', 'source_changed']) {
    reply.error = error
    assert.deepEqual(await page(), { error })
  }
  reply.error = undefined
  assert.deepEqual(await page(), { error: 'unavailable_candidate' })
  assert.equal(pageCalls.length, 5)
})

test('cancelled page reads never publish the late image', async () => {
  const { host, find, page, controller } = pageFixture()
  await find()
  const pending = page()
  controller.abort()
  await assert.rejects(pending, /closed/)
  assert.equal(await host.verify([pageCitation]), null)
})

test('closing after the raw response also prevents evidence registration and image delivery', async () => {
  const { host, find, page } = pageFixture()
  await find()
  const pending = page()
  queueMicrotask(host.close)
  await assert.rejects(pending, /closed/)
  assert.equal(await host.verify([pageCitation]), null)
})

test('passes the original question and bounded rewrite plan through the existing private tool', async () => {
  const { host, calls } = fixture()
  const args = { query: '打回来了多久再交？', rewrite_terms: ['材料补正期限', '重新提交时限'] }
  const result = await host.invoke(request(search, args))
  assert.ok(result.hits.length)
  assert.deepEqual(JSON.parse(calls[0].arguments), args)
  assert.equal(calls.length, 1)
  assert.equal(await host.verify([quote]), null)
  host.close()
})


test('invalid optional rewrite retries exactly once with unchanged original, intent and format', async () => {
  const { host, calls, replies } = fixture()
  replies.rejectRewrite = true
  const args = { query: '帮我找 P2 的 Word 验收通知', file_type: 'word', intent: 'file', rewrite_terms: ['两字'] }
  const result = await host.invoke(request(search, args))
  assert.ok(result.hits.length)
  assert.equal(result.rewrite_discarded, true)
  assert.equal(calls.length, 2)
  assert.deepEqual(JSON.parse(calls[1].arguments), { query: args.query, file_type: 'word', intent: 'file' })
  assert.notEqual(calls[0].id, calls[1].id)
  assert.equal(await host.verify([quote]), null)
})

test('successful rewrite fallback preserves earlier evidence for a fresh verification read', async () => {
  const { host, find, fetch, calls, replies } = fixture()
  await find()
  await fetch()
  replies.rejectRewrite = true
  replies.raw = JSON.stringify({ hits: [{ id: 'file2' }] })
  const result = await host.invoke(request(search, { query: '验收通知', rewrite_terms: ['两字'] }))
  assert.deepEqual(result, { hits: [{ id: 'file2' }], rewrite_discarded: true })
  replies.raw = undefined
  assert.deepEqual(await host.verify([quote]), [{ id: 'file1', evidence_id: 'e1', start: 25, end: 31 }])
  assert.deepEqual(calls.map(call => call.name), [search, read, search, search, read])
  assert.equal(calls[4].arguments, calls[1].arguments)
})

test('a failed rewrite fallback invalidates earlier evidence even after the service recovers', async () => {
  for (const error of ['invalid_terms', 'grant_unavailable', 'source_changed', 'busy', 'unavailable']) {
    const { host, find, fetch, calls, replies } = fixture()
    await find()
    await fetch()
    replies.rejectRewrite = true
    replies.rejected = true
    replies.raw = JSON.stringify({ error })
    if (error === 'unavailable') replies.exception = new Error('private transport error')
    assert.deepEqual(await host.invoke(request(search, { query: '验收通知', rewrite_terms: ['两字'] })), { error })
    replies.rejected = false
    replies.raw = undefined
    replies.exception = undefined
    assert.equal(await host.verify([quote]), null)
    assert.deepEqual(calls.map(call => call.name), [search, read, search, search])
  }
})

test('a successful rewrite fallback cannot restore evidence invalidated by a concurrent source change', async () => {
  const { host, find, fetch, page, reply, replies } = pageFixture()
  await find()
  await fetch()
  replies.rejectRewrite = true
  replies.raw = JSON.stringify({ hits: [] })
  const pending = host.invoke(request(search, { query: '验收通知', rewrite_terms: ['两字'] }))
  reply.error = 'source_changed'
  assert.deepEqual(await page(), { error: 'source_changed' })
  assert.equal((await pending).rewrite_discarded, true)
  replies.raw = undefined
  assert.equal(await host.verify([quote]), null)
})

test('invalid legacy plan and grant/source/transport failures never trigger rewrite retry', async () => {
  const args = { query: 'P2 交付记录', rewrite_terms: ['两字'] }
  for (const error of ['grant_unavailable', 'source_changed', 'busy', 'unavailable', 'invalid_query']) {
    const { host, calls, replies } = fixture()
    replies.rejected = true
    replies.raw = JSON.stringify({ error })
    assert.deepEqual(await host.invoke(request(search, args)), { error })
    assert.equal(calls.length, 1)
  }
  const { host, calls, replies } = fixture()
  replies.rejectRewrite = true
  assert.deepEqual(await host.invoke(request(search, { ...args, terms: ['交付记录'] })), { error: 'invalid_terms' })
  assert.equal(calls.length, 1)
})
