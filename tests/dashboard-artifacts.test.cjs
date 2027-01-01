/* Source-bound dashboard state regression. No browser, Wine, files or credentials. */
const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const source = readFileSync(path.join(__dirname, "../api/ui/index.html"), "utf8");
const start = source.indexOf("    let artifactsRefreshGeneration = 0;");
const end = source.indexOf("    function refreshHealthSummary", start);
assert(start >= 0 && end > start, "exact artifact state implementation missing");
const implementation = source.slice(start, end);

function element() {
  return {
    children: [], style: {}, dataset: {}, textContent: "", _html: "",
    set innerHTML(value) { this._html = value; this.children = []; },
    get innerHTML() { return this._html; },
    replaceChildren(...children) { this.children = children; this._html = ""; },
    appendChild(child) { this.children.push(child); },
    setAttribute() {},
  };
}
const response = (status, body) => ({
  ok: status >= 200 && status < 300, status, json: async () => body,
});
const sessions = response(200, {sessions: [{session_id: "synthetic"}]});
const artifacts = response(200, {artifacts: [{path: "synthetic.png", size: 10, mtime: 1}]});

function fixture(locale = "en-US") {
  const list = element(), thumbs = element(), status = element();
  const calls = [], queue = [];
  const context = vm.createContext({
    artifactsList: list,
    navigator: {language: locale},
    document: {
      getElementById: id => {
        if (id === "artifacts-thumbs") return thumbs;
        if (id === "artifacts-status") return status;
        throw new Error("unexpected element ID");
      },
      createElement: () => element(),
    },
    artifactUrl: (id, p) => `/sessions/${id}/artifacts/${p}`,
    apiFetch: async (url) => {
      calls.push(url);
      assert(queue.length, "unexpected fetch");
      const item = queue.shift();
      if (item === "drop") throw new Error("synthetic disconnect");
      return item;
    },
  });
  vm.runInContext(implementation, context);
  return {list, thumbs, status, calls, queue,
    update: active => context.updateArtifacts(active),
    invalidate: state => context.invalidateArtifacts(state)};
}

test("successful empty result differs from refused or unavailable list", async () => {
  const f = fixture();
  f.queue.push(response(200, {sessions: []}));
  await f.update(null);
  assert.equal(f.status.dataset.state, "empty");
  for (const [result, expected] of [[response(401, {}), "denied"], [response(503, {}), "unavailable"], ["drop", "unavailable"], [response(200, {}), "unavailable"]]) {
    const count = f.calls.length;
    f.queue.push(result);
    await f.update("synthetic");
    assert.equal(f.status.dataset.state, expected);
    assert.equal(f.calls.length, count + 1, "failed session list must not request artifacts");
    assert.equal(f.list.children.length, 0);
    assert.equal(f.thumbs.children.length, 0);
  }
});

test("artifact failure clears previous results and recovers on fresh success", async () => {
  const f = fixture();
  for (const [result, expected] of [[response(403, {}), "denied"], [response(503, {}), "unavailable"], ["drop", "unavailable"], [response(200, {}), "unavailable"]]) {
    f.queue.push(sessions, artifacts);
    await f.update("synthetic");
    assert.equal(f.status.dataset.state, "ready");
    assert.equal(f.thumbs.children.length, 1);
    f.queue.push(sessions, result);
    await f.update("synthetic");
    assert.equal(f.status.dataset.state, expected);
    assert.equal(f.list.children.length, 0);
    assert.equal(f.thumbs.children.length, 0);
  }
});

test("older response cannot restore stale artifacts after denial or invalidation", async () => {
  const f = fixture();
  let resolveOld;
  const old = new Promise(resolve => { resolveOld = resolve; });
  f.queue.push(sessions, old);
  const pending = f.update("synthetic");
  await new Promise(resolve => setImmediate(resolve));
  f.queue.push(response(401, {}));
  await f.update("synthetic");
  resolveOld(artifacts);
  await pending;
  assert.equal(f.status.dataset.state, "denied");
  assert.equal(f.thumbs.children.length, 0);

  let resolveSecond;
  const second = new Promise(resolve => { resolveSecond = resolve; });
  f.queue.push(sessions, second);
  const secondPending = f.update("synthetic");
  await new Promise(resolve => setImmediate(resolve));
  f.invalidate("inactive");
  resolveSecond(artifacts);
  await secondPending;
  assert.equal(f.status.dataset.state, "inactive");
  assert.equal(f.thumbs.children.length, 0);
});

test("English, German, Thai all expose distinct denied and unavailable states", async () => {
  const expected = {
    "en-US": ["Artifact access denied.", "Artifacts unavailable; current files could not be verified."],
    "de-DE": ["Zugriff auf Artefakte verweigert.", "Artefakte nicht verfügbar; aktuelle Dateien konnten nicht geprüft werden."],
    "th-TH": ["ไม่มีสิทธิ์เข้าถึงไฟล์", "ไม่สามารถเข้าถึงไฟล์และยืนยันไฟล์ปัจจุบันได้"],
  };
  for (const [locale, messages] of Object.entries(expected)) {
    const f = fixture(locale);
    f.queue.push(response(403, {}), response(503, {}));
    await f.update(null);
    assert.equal(f.status.textContent, messages[0]);
    await f.update(null);
    assert.equal(f.status.textContent, messages[1]);
  }
});

test("active-session identity wins over a different first recent session", async () => {
  const f = fixture();
  f.queue.push(response(200, {sessions: [{session_id: "other"}, {session_id: "synthetic"}]}), artifacts);
  await f.update("synthetic");
  assert.deepEqual(f.calls, ["/sessions?limit=3", "/sessions/synthetic/artifacts"]);
  assert.equal(f.status.dataset.state, "ready");
});
