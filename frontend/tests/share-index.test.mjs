import { test } from "node:test";
import assert from "node:assert/strict";
import { fileURLToPath } from "node:url";
import { build } from "vite";

const local = new Map([["library.prefs.language", "zh"], ["library.api_token", "fixture-owner"]]);
globalThis.localStorage = { getItem: (key) => local.get(key) ?? null };
globalThis.window = { localStorage, location: new URL("http://private.test/settings") };
const [{ output }] = await build({
  configFile: false, logLevel: "error", mode: "test",
  esbuild: { jsx: "automatic" },
  define: { "import.meta.env.VITE_API_BASE": '""', "process.env.NODE_ENV": '"production"' },
  build: { write: false, lib: { entry: "share-test", formats: ["es"] } },
  resolve: { alias: { "@": fileURLToPath(new URL("../src", import.meta.url)) } },
  plugins: [{
    name: "share-test",
    resolveId(id) { if (id.endsWith("share-test")) return "share-test"; },
    load(id) {
      if (id !== "share-test") return;
      return `
        import { createElement } from "react";
        import { renderToStaticMarkup } from "react-dom/server.browser";
        import { ShareIndexPanel } from "@/components/ShareIndexPanel";
        export { shareIndex } from "@/api/shareIndex";
        export const render = (initial) => renderToStaticMarkup(createElement(ShareIndexPanel, { initial }));
      `;
    },
  }],
});
const { render, shareIndex } = await import(
  "data:text/javascript;base64," + Buffer.from(output[0].code).toString("base64"),
);
const initial = {
  source_label: "项目资料 / 审核样本", phase: "idle", error: null, last_success: null,
  indexed: 0, unchanged: 0, skipped: 0,
};
const syncState = (state) => ({
  ...initial,
  sync: { state, interval_minutes: 30, next_run: state === "active" ? "2026-10-01T10:30:00Z" : null },
});

test("manual-only service and explicit opt-in; no password fields on saved status", () => {
  assert.doesNotMatch(render(initial), /保存授权/);
  const html = render(syncState("empty"));
  assert.match(html, /保存授权，每 30 分钟自动同步/);
  assert.match(html, /HTTP.*明文传输/);
  assert.doesNotMatch(html, / checked/);
  const connecting = render({ ...syncState("empty"), phase: "connecting" });
  assert.match(connecting, /正在验证授权/);
  assert.doesNotMatch(connecting, /不保存密码/);
  const active = render(syncState("active"));
  assert.match(active, /下次同步.*立即同步.*暂停同步.*更新已保存的密码.*解除授权/s);
  assert.doesNotMatch(active, /name="password"/);
  assert.match(render(syncState("paused")), /恢复并立即同步/);
  const blocked = render(syncState("blocked"));
  assert.match(blocked, /已停止自动重试/);
  assert.doesNotMatch(blocked, /立即同步/);
  assert.match(render(syncState("disabled")), /仍可解除已保存的授权/);
});

test("only opt-in can send credentials for retention; controls never replay them", async (t) => {
  const calls = [];
  t.mock.method(globalThis, "fetch", async (url, options) => {
    calls.push([url.pathname.replace("/v1/share-index", ""), options.method, !!options.body]);
    assert.equal(url.origin, window.location.origin);
    assert.equal(url.search, "");
    assert.equal(options.redirect, "error");
    assert.equal(options.cache, "no-store");
    assert.equal(options.headers.Authorization, "Bearer fixture-owner");
    if (options.body) assert.deepEqual(JSON.parse(options.body), { username: "test", password: "fixture" });
    return Response.json({ ...syncState("active"), password: "never" });
  });
  await shareIndex.start("test", "fixture");
  const result = await shareIndex.start("test", "fixture", true);
  assert.equal(result.password, undefined);
  await shareIndex.sync();
  await shareIndex.pause();
  await shareIndex.revoke();
  assert.deepEqual(calls, [
    ["/runs", "POST", true], ["/authorization", "POST", true], ["/sync", "POST", false],
    ["/pause", "POST", false], ["/authorization", "DELETE", false],
  ]);
});

test("inconsistent schedule and reflected error bodies never reach the panel", async (t) => {
  const malformed = syncState("active");
  malformed.sync.next_run = null;
  const replies = [Response.json(malformed), new Response("secret-not-for-display", { status: 503 })];
  t.mock.method(globalThis, "fetch", async () => replies.shift());
  await assert.rejects(shareIndex.status(), (error) => error.status === 502);
  await assert.rejects(shareIndex.sync(), (error) => error.status === 503 && !error.message.includes("secret"));
});


test("catalogue labels, progress and source-bound metadata search", async (t) => {
  const catalogue = { source_id: "catalogue-v2", files: 5200, folders: 3, modified: 1, added: 2, missing: 1, scanned: 3 };
  const state = { ...syncState("active"), catalogue, phase: "succeeded", last_success: "2026-10-01T10:30:00Z" };
  const html = render(state);
  assert.match(html, /不读取正文.*上次清单.*修改 1 份.*文件名或目录路径/s);
  assert.doesNotMatch(html, /搜索解析正文/);
  assert.match(render({ ...state, phase: "scanning" }), /已检查 3 个目录/);
  t.mock.method(globalThis, "fetch", async (url, options) => {
    assert.equal(options.headers["X-Share-Source"], catalogue.source_id);
    return Response.json(url.pathname.endsWith("/search") ? {hits: []} : state);
  });
  await shareIndex.start("test", "fixture", true, catalogue.source_id);
  await shareIndex.sync(catalogue.source_id);
  assert.deepEqual(await shareIndex.search("example", undefined, catalogue.source_id), []);
});
