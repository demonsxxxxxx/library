import { afterEach, test } from "node:test";
import assert from "node:assert/strict";
import { fileURLToPath } from "node:url";
import { build } from "vite";

const [{ output }] = await build({
  configFile: false, logLevel: "error", mode: "test",
  define: { "import.meta.env.VITE_API_BASE": '""' },
  build: { write: false, lib: { entry: "src/api/chatStream.ts", formats: ["es"] } },
  resolve: { alias: { "@": fileURLToPath(new URL("../src", import.meta.url)) } },
});
const { cancelChat, turnCancellation, streamChat } = await import(
  "data:text/javascript;base64," + Buffer.from(output[0].code).toString("base64"),
);
const original = globalThis.fetch;
afterEach(() => { globalThis.fetch = original; });

test("Stop before the first frame targets the live turn once, even on repeated events", async () => {
  const requests = [];
  const state = [];
  globalThis.fetch = async (url, options) => {
    requests.push([url, options.method]);
    if (url.includes("/chat/")) {
      return new Response("event: conversation\ndata: turn-2\n\nevent: done\ndata: {}\n\n");
    }
    return Response.json({ conversation_id: "turn-2", cancelled: true }, { status: 202 });
  };
  const control = turnCancellation((p) => state.push(p));
  control.request();
  assert.equal(requests.length, 0);
  await streamChat("session-1", "test", { onEvent: (ev) => control.observe(ev.conversationId) });
  control.request();
  control.observe("turn-3");
  assert.deepEqual(requests, [
    ["/v1/chat/session-1", "POST"], ["/v1/conversations/turn-2/cancel", "POST"],
  ]);
  assert.deepEqual(state, [true]);
});

test("404 and a negative or mismatched 202 cannot count as confirmation", async () => {
  for (const response of [
    new Response("", { status: 404 }),
    Response.json({ conversation_id: "live", cancelled: false }, { status: 202 }),
    Response.json({ conversation_id: "old", cancelled: true }, { status: 202 }),
  ]) {
    globalThis.fetch = async () => response;
    await assert.rejects(cancelChat("live"));
  }
});

test("a rejected stop can be retried on the same turn", async () => {
  const state = [];
  let attempts = 0;
  globalThis.fetch = async () => {
    if (++attempts === 1) throw new Error("disconnected");
    return Response.json({ conversation_id: "live", cancelled: true });
  };
  const control = turnCancellation((v) => state.push(v));
  control.observe("live");
  control.request();
  await new Promise((resolve) => setImmediate(resolve));
  control.request();
  assert.equal(attempts, 2);
  assert.deepEqual(state, [true, false, true]);
});
