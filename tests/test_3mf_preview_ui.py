"""The local 3MF preview dialog: separate action, local scripts, bounded lifecycle.

The UI is plain inline JavaScript, so the behavioural checks extract the production
factory from the served page and run it in Node against a fake DOM, fetch and WebGL
viewer. That is the smallest way to prove the async ordering CI would otherwise only
see in a browser: stale generations, aborts, disposal, focus and status.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess

import pytest

ROOT = __import__("pathlib").Path(__file__).resolve().parents[1]
PAGE = ROOT / "app" / "index.html"
NODE = shutil.which("node")


# ------------------------------------------------------------------ page helpers
def slice_between(text: str, start: str, end: str) -> str:
    begin = text.index(start)
    return text[begin:text.index(end, begin)]


def function_body(page: str, name: str) -> str:
    head = page.index(f"function {name}(")
    return page[head:page.index("\n}\n", head)] + "\n}"


def script_block(page: str) -> str:
    begin = page.index("<script>") + len("<script>")
    return page[begin:page.index("</script>", begin)]


@pytest.fixture
def page(client) -> str:
    response = client.get("/")
    assert response.status_code == 200
    return response.text


# ------------------------------------------------------------------ static contract
def test_the_3mf_action_is_separate_from_stl_and_print_eligibility(page):
    row = function_body(page, "renderJobRow")
    assert "const threemfPreview = jobHas3mf(j) ?" in row
    assert 'data-act="3mf-preview"' in row
    assert "${threemfPreview}" in row
    # the 3MF template is not inside the print-gated `actions` template
    threemf_decl = slice_between(row, "const threemfPreview =", '` : "";')
    assert "jobPrintable" not in threemf_decl
    assert row.index("${stlPreview}") < row.index("${threemfPreview}")

    latest = function_body(page, "setUploadLatest")
    assert 'threemf = $("#uploadLatest3mf")' in latest
    assert "threemf.hidden = !jobHas3mf(job);" in latest
    assert 'threemf.dataset.ref = threemf.hidden ? "" : job.id;' in latest

    handler = function_body(page, "onJobAction")
    assert 'btn.dataset.act === "3mf-preview"' in handler
    assert "openThreeMfPreview(btn.dataset.ref, btn)" in handler
    assert "initThreeMfPreview();" in function_body(page, "boot")

    eligibility = function_body(page, "jobHas3mf")
    assert "[j.filename, j.original]" in eligibility
    assert r"/\.3mf$/i" in eligibility

    for element in ("uploadLatest3mf", "threemfPreviewDlg"):
        assert page.count(f'id="{element}"') == 1, element


def test_the_dialog_is_native_labelled_and_persistently_honest(page):
    dialog = slice_between(page, '<dialog id="threemfPreviewDlg"', "</dialog>")
    assert 'aria-labelledby="threemfPreviewTitle"' in dialog
    assert 'aria-describedby="threemfPreviewHint threemfPreviewNote"' in dialog
    assert '<h2 id="threemfPreviewTitle" tabindex="-1">3MF preview</h2>' in dialog
    assert 'id="threemfPreviewCanvas" tabindex="0" role="img"' in dialog
    assert 'aria-label="3-D preview of the 3MF model.' in dialog
    assert 'id="threemfPreviewSummary" class="mono" role="status"' in dialog
    assert 'id="threemfPreviewError" class="err" role="alert" hidden' in dialog
    assert 'id="threemfPreviewBusy" role="status" aria-live="polite" hidden' in dialog
    assert 'id="threemfPreviewReset" hidden' in dialog
    assert 'id="threemfPreviewClose"' in dialog

    note = slice_between(dialog, 'id="threemfPreviewNote"', "</p>")
    assert "PrusaSlicer" in note
    assert "Materials, textures" in note
    assert "extensions" in note
    assert "hidden" not in dialog[dialog.index('id="threemfPreviewNote"'):dialog.index(">", dialog.index('id="threemfPreviewNote"'))]

    assert "Escape" not in dialog          # the native dialog handles it
    assert "showModal" in function_body(page, "createThreeMfPreview")


def test_vendor_scripts_are_local_and_the_viewer_is_configured_offline(page):
    script = script_block(page)
    assert ('const THREEMF_SCRIPTS = ["/vendor/view3mf/view3mf-parser.js", '
            '"/vendor/view3mf/view3mf-viewer.js"];' in script)
    block = script[script.index("/* ---------------- 3MF preview"):script.index("let threeMfPreview = null;")]
    for banned in ("http://", "https://", "iframe", "postMessage", "jsdelivr", "cdnjs", "unpkg"):
        assert banned not in block, banned

    factory = function_body(page, "createThreeMfPreview")
    assert 'upAxis: "z"' in factory
    assert "autoRotate: { enabled: false }" in factory
    assert "bed: { enabled: false }" in factory
    assert '`/api/jobs/${encodeURIComponent(id)}/3mf`' in factory
    assert "new win.AbortController()" in factory
    assert "signal: controller.signal" in factory
    assert "response.body.getReader()" in factory
    assert "await reader.read()" in factory
    assert "response.arrayBuffer()" not in factory
    assert "api.LIMITS.inputBytes" in factory
    assert 'new win.DecompressionStream("deflate-raw")' in factory
    assert 'getContext("webgl2")' in factory and 'getContext("webgl")' in factory
    assert 'api.parse(buffer, { name: name || "model.3mf" })' in factory
    # Chrome QA caught `new viewerApi().Viewer(...)`, which constructs the arrow
    # factory instead of the viewer. Guard the exact production syntax.
    assert "new (viewerApi().Viewer)(canvas, opts)" in factory
    assert "new viewerApi().Viewer" not in factory
    assert 'viewer.dispose()' in factory
    assert "prefers-reduced-motion: reduce" in factory
    assert "viewer.resetView(!reduced)" in factory

    # every parser code we know reaches English UI text
    for code, text in {
        "VIEW3MF_UNSUPPORTED_COMPONENTS": "nested components",
        "VIEW3MF_UNSUPPORTED_EXTERNAL_PARTS": "external model parts",
        "VIEW3MF_UNSUPPORTED_INSTANCES": "same model more than once",
        "VIEW3MF_UNSUPPORTED_MODEL_PARTS": "multiple model parts",
        "VIEW3MF_UNSUPPORTED_UNIT": "unit the preview does not recognise",
        "VIEW3MF_INVALID_GEOMETRY": "invalid mesh geometry",
        "VIEW3MF_INVALID_TRANSFORM": "invalid build transform",
        "VIEW3MF_INVALID_RANGE": "invalid painted range",
        "VIEW3MF_EXCESSIVE_GEOMETRY": "more triangles",
    }.items():
        assert code in factory
        assert text in factory


def test_existing_stl_gcode_reslice_and_scale_controls_stay(page):
    assert 'id="stlPreviewFrame"' in page
    assert 'id="stlPreviewDlg"' in page
    assert 'data-act="stl-preview"' in page
    assert 'id="uploadLatestStl"' in page
    assert "openStlPreview(btn.dataset.ref, btn)" in page
    assert "/vendor/model-viewer/index.html" in page
    assert 'type:"load_model"' in page
    assert "`/api/jobs/${encodeURIComponent(id)}/stl`" in page

    latest = function_body(page, "setUploadLatest")
    assert "stl.hidden = false;" in latest
    assert "stl.dataset.ref = job.id;" in latest

    for element in (
        "uploadLatestGcode", "uploadLatestReslice", "previewLayerSlider",
        "resliceMachine", "resliceProcess", "resliceFilament",
    ):
        assert f'id="{element}"' in page, element


def test_new_ids_are_unique(page):
    for element in (
        "uploadLatest3mf", "threemfPreviewDlg", "threemfPreviewTitle",
        "threemfPreviewCanvas", "threemfPreviewSummary", "threemfPreviewNote",
        "threemfPreviewError", "threemfPreviewBusy", "threemfPreviewReset",
        "threemfPreviewClose",
    ):
        assert page.count(f'id="{element}"') == 1, element


# ------------------------------------------------------------------ Node lifecycle
HARNESS = r"""
const assert = require("assert");
const nodeAssert = assert;

__ELIGIBLE__

__FACTORY__

const MODEL = {
  positions: new Float32Array(27),
  faceExtruder: [1],
  palette: ["#CCCCCC"],
  stats: { rendered: 3 },
  bbox: { min: [0, 0, 0], max: [10, 20, 30], size: [10, 20, 30] },
};

const IDS = [
  "threemfPreviewDlg", "threemfPreviewTitle", "threemfPreviewCanvas",
  "threemfPreviewSummary", "threemfPreviewError", "threemfPreviewBusy",
  "threemfPreviewReset", "threemfPreviewClose", "jobButton", "jobsTitle", "uploadLatest3mf",
];

class El {
  constructor(id, doc, tag) {
    this.id = id;
    this.doc = doc;
    this.tagName = (tag || "div").toUpperCase();
    this.hidden = false;
    this.textContent = "";
    this.innerHTML = "";
    this.open = false;
    this.attrs = {};
    this.dataset = {};
    this.listeners = {};
    this.children = [];
    this.parentNode = null;
    this.disabled = false;
  }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  removeAttribute(k) { delete this.attrs[k]; }
  getAttribute(k) { return this.attrs[k] ?? null; }
  addEventListener(type, fn) { (this.listeners[type] = this.listeners[type] || []).push(fn); }
  removeEventListener(type, fn) {
    this.listeners[type] = (this.listeners[type] || []).filter(listener => listener !== fn);
  }
  dispatch(type, ev) { for (const fn of this.listeners[type] || []) fn(ev); }
  focus() { this.doc.focused = this; this.doc.focusOrder.push(this.id); }
  showModal() { this.open = true; }
  close() { this.open = false; this.dispatch("close", {}); }
  getContext(kind) {
    if (!this.doc.gl) return null;
    if (!this.context) this.context = this.doc.contextFactory ? this.doc.contextFactory(this) : {};
    return this.context;
  }
  cloneNode() {
    const node = new El(this.id, this.doc, this.tagName);
    node.attrs = { ...this.attrs };
    node.hidden = this.hidden;
    return node;
  }
  replaceWith(node) {
    this.doc.byId[this.id] = node;
    node.parentNode = this.parentNode;
    this.parentNode = null;
  }
  appendChild(node) { this.children.push(node); node.parentNode = this; }
}

class Doc {
  constructor(opts = {}) {
    this.byId = {};
    this.jobActions = [];
    this.focusOrder = [];
    this.focused = null;
    this.gl = opts.gl !== false;
    for (const id of IDS) {
      this.byId[id] = new El(id, this, id === "threemfPreviewCanvas" ? "canvas" : "div");
    }
    this.byId.threemfPreviewCanvas.parentNode = { replaceChild() {} };
  }
  getElementById(id) { return this.byId[id] || null; }
  createElement(tag) { return new El("", this, tag); }
  contains(el) { return Object.values(this.byId).includes(el) || this.jobActions.includes(el); }
  querySelectorAll(selector) {
    assert.equal(selector, "#jobs [data-act][data-ref]");
    return this.jobActions;
  }
}

function makeWin(opts = {}) {
  const win = {
    AbortController: global.AbortController,
    matchMedia: q => ({ matches: !!opts.reduced && q === "(prefers-reduced-motion: reduce)" }),
  };
  if (!opts.noDecompression) {
    win.DecompressionStream = class {
      constructor(format) {
        if (opts.badDeflate || format !== "deflate-raw") throw new TypeError("unsupported");
      }
    };
  }
  return win;
}

function mkResponse(opts = {}) {
  const bytes = opts.ok === false
    ? new TextEncoder().encode(JSON.stringify({ detail: opts.detail || "" }))
    : new Uint8Array(opts.body || new ArrayBuffer(8));
  return {
    ok: opts.ok !== false,
    status: opts.status || 200,
    headers: {
      get(name) {
        name = name.toLowerCase();
        if (name === "content-type") return opts.type === undefined ? "model/3mf" : opts.type;
        if (name === "content-length") return opts.length === undefined || opts.length === null ? null : String(opts.length);
        if (name === "content-disposition") return opts.disposition === undefined ? 'inline; filename="cube.3mf"' : opts.disposition;
        return null;
      },
    },
    body: opts.reader ? { getReader: () => opts.reader } : new ReadableStream({
      start(controller) { controller.enqueue(bytes); controller.close(); },
    }),
  };
}

function deferred() {
  let resolve, reject;
  const promise = new Promise((res, rej) => { resolve = res; reject = rej; });
  return { promise, resolve, reject };
}

const tick = () => new Promise(resolve => setTimeout(resolve, 0));

let viewers = [];
class FakeViewer {
  constructor(canvas, opts) {
    this.canvas = canvas;
    this.opt = Object.assign({ controls: { minPhi: 0.02, maxPhi: Math.PI - 0.02 } }, opts);
    this.theta = 0;
    this.phi = 1;
    this.radius = 10;
    this.base = 10;
    this.anim = null;
    this.needsRender = false;
    this.disposed = 0;
    this.resetCalls = [];
    this.model = null;
    this.onSetModel = null;
    viewers.push(this);
  }
  setModel(model) {
    if (this.onSetModel) this.onSetModel(model);
    this.model = model;
  }
  dispose() { this.disposed++; }
  resetView(animate) { this.resetCalls.push(animate); }
}

function apiWith(parse) {
  return { LIMITS: { inputBytes: 1024 }, parse, Viewer: FakeViewer };
}

function jobAction(doc, act, ref) {
  const button = new El("", doc, "button");
  button.dataset = { act, ref };
  return button;
}

function setup(opts = {}) {
  const doc = opts.doc || new Doc(opts);
  const win = opts.win || makeWin(opts);
  const requests = [];
  const parses = [];
  const customFetch = opts.fetch || (async () => mkResponse());
  const customParse = opts.parse || (async () => MODEL);
  const api = apiWith(async (buffer, o) => {
    parses.push({ buffer, o });
    return customParse(buffer, o);
  });
  const preview = createThreeMfPreview({
    doc,
    win,
    loadVendor: opts.loadVendor || (async () => {}),
    fetch: async (url, init) => {
      requests.push({ url, init });
      return customFetch(url, init);
    },
    viewerApi: () => api,
    makeViewer: opts.makeViewer || ((canvas, o) => new FakeViewer(canvas, o)),
  });
  preview.init();
  return { doc, win, api, preview, requests, parses };
}

async function scenario(name, fn) {
  viewers = [];
  try {
    await fn();
    console.log("ok " + name);
  } catch (err) {
    console.error("FAIL " + name);
    throw err;
  }
}

(async () => {
  await scenario("eligibility", async () => {
    assert.equal(jobHas3mf({ filename: "cube.3MF" }), true);
    assert.equal(jobHas3mf({ filename: "cube.stl", original: "cube.3mf" }), true);
    assert.equal(jobHas3mf({ filename: "cube.stl" }), false);
    assert.equal(jobHas3mf({ filename: "cube.3mf.bak" }), false);
    assert.equal(jobHas3mf(null), false);
  });

  await scenario("success: same-origin fetch, parse, viewer, status, focus", async () => {
    const s = setup();
    await s.preview.open("abc123", s.doc.byId.jobButton);
    assert.equal(s.requests.length, 1);
    assert.equal(s.requests[0].url, "/api/jobs/abc123/3mf");
    assert.equal(s.requests[0].init.cache, "no-store");
    assert.ok(s.requests[0].init.signal instanceof AbortSignal);
    assert.equal(s.parses.length, 1);
    assert.equal(s.parses[0].o.name, "cube.3mf");
    assert.equal(s.parses[0].buffer.byteLength, 8);
    assert.equal(viewers.length, 1);
    assert.deepEqual(viewers[0].opt.autoRotate, { enabled: false });
    assert.deepEqual(viewers[0].opt.bed, { enabled: false });
    assert.equal(viewers[0].opt.upAxis, "z");
    assert.equal(s.doc.byId.threemfPreviewBusy.hidden, true);
    assert.equal(s.doc.byId.threemfPreviewError.hidden, true);
    assert.equal(s.doc.byId.threemfPreviewReset.hidden, false);
    assert.equal(s.doc.byId.threemfPreviewCanvas.hidden, false);
    assert.equal(s.doc.byId.threemfPreviewSummary.textContent,
      "cube.3mf · 3 triangles · 10.0 × 20.0 × 30.0 mm");
    assert.equal(s.doc.focused, s.doc.byId.threemfPreviewCanvas);

    s.doc.byId.threemfPreviewDlg.close();
    assert.equal(viewers[0].disposed, 1);
    assert.equal(s.preview.state.viewer, null);
    assert.equal(s.doc.byId.threemfPreviewCanvas.hidden, true);
    assert.equal(s.doc.byId.threemfPreviewSummary.textContent, "");
    assert.equal(s.doc.focused, s.doc.byId.jobButton);
  });

  await scenario("poll replacement restores the exact row action on Close and Escape", async () => {
    for (const closeWith of ["Close", "Escape"]) {
      const s = setup();
      const original = jobAction(s.doc, "3mf-preview", "abc123");
      s.doc.jobActions = [original];
      await s.preview.open("abc123", original);
      const replacement = jobAction(s.doc, "3mf-preview", "abc123");
      const wrongJob = jobAction(s.doc, "3mf-preview", "other-job");
      const wrongAction = jobAction(s.doc, "stl-preview", "abc123");
      // refresh() replaces #jobs.innerHTML; the original is no longer in the document.
      s.doc.jobActions = [wrongJob, wrongAction, replacement];
      assert.equal(s.doc.contains(original), false);
      const body = new El("body", s.doc, "body");
      s.doc.focused = body;
      if (closeWith === "Close") s.doc.byId.threemfPreviewClose.dispatch("click", {});
      else {
        // Native Escape dispatches cancel, then closes the dialog.
        s.doc.byId.threemfPreviewDlg.dispatch("cancel", {});
        s.doc.byId.threemfPreviewDlg.close();
      }
      assert.equal(s.doc.focused, replacement);
      assert.notEqual(s.doc.focused, wrongJob);
      assert.notEqual(s.doc.focused, wrongAction);
      assert.notEqual(s.doc.focused, body);
      assert.equal(s.preview.state.returnFocus, null);
      assert.equal(s.preview.state.returnAction, null);
      assert.equal(s.preview.state.viewer, null);
    }
  });

  await scenario("missing job or action returns to Jobs heading, never another row", async () => {
    for (const remaining of [
      [],
      [["3mf-preview", "other-job"]],
      [["stl-preview", "abc123"]],
    ]) {
      const s = setup();
      const original = jobAction(s.doc, "3mf-preview", "abc123");
      s.doc.jobActions = [original];
      await s.preview.open("abc123", original);
      s.doc.jobActions = remaining.map(([act, ref]) => jobAction(s.doc, act, ref));
      s.doc.byId.threemfPreviewDlg.close();
      assert.equal(s.doc.focused, s.doc.byId.jobsTitle);
    }
  });

  await scenario("connected row and latest-card triggers retain focus priority", async () => {
    for (const latest of [false, true]) {
      const s = setup();
      const row = jobAction(s.doc, "3mf-preview", "abc123");
      const card = s.doc.byId.uploadLatest3mf;
      card.dataset = { act: "3mf-preview", ref: "abc123" };
      s.doc.jobActions = [row];
      const original = latest ? card : row;
      await s.preview.open("abc123", original);
      s.doc.byId.threemfPreviewDlg.close();
      assert.equal(s.doc.focused, original);
    }
  });

  await scenario("loading stays visible through parse and setModel", async () => {
    let checked = false;
    const s = setup({
      makeViewer: (canvas, o) => {
        const v = new FakeViewer(canvas, o);
        v.onSetModel = () => {
          assert.equal(s.doc.byId.threemfPreviewBusy.hidden, false);
          assert.match(s.doc.byId.threemfPreviewBusy.textContent, /Preparing the 3D view/);
          checked = true;
        };
        return v;
      },
    });
    await s.preview.open("abc", s.doc.byId.jobButton);
    assert.equal(checked, true);
    assert.equal(s.doc.byId.threemfPreviewBusy.hidden, true);
  });

  await scenario("unsupported browser: no fetch, English error, Close focus", async () => {
    for (const opts of [
      { noDecompression: true, match: /decompress/i },
      { badDeflate: true, match: /compressed archive/i },
      { gl: false, match: /WebGL/ },
    ]) {
      const s = setup(opts);
      await s.preview.open("abc", s.doc.byId.jobButton);
      assert.equal(s.requests.length, 0);
      assert.equal(s.parses.length, 0);
      assert.equal(viewers.length, 0);
      assert.equal(s.doc.byId.threemfPreviewError.hidden, false);
      assert.match(s.doc.byId.threemfPreviewError.textContent, opts.match);
      assert.equal(s.doc.byId.threemfPreviewBusy.hidden, true);
      assert.equal(s.doc.focused, s.doc.byId.threemfPreviewClose);
      s.doc.byId.threemfPreviewDlg.close();
      viewers = [];
    }
  });

  await scenario("HTTP error and wrong file type are English and never parsed", async () => {
    let s = setup({ fetch: async () => mkResponse({ ok: false, status: 409, type: "application/json", detail: "this job has no 3MF model" }) });
    await s.preview.open("abc", s.doc.byId.jobButton);
    assert.equal(s.doc.byId.threemfPreviewError.textContent, "this job has no 3MF model");
    assert.equal(s.parses.length, 0);
    s.doc.byId.threemfPreviewDlg.close();

    s = setup({ fetch: async () => mkResponse({ type: "text/html" }) });
    await s.preview.open("abc", s.doc.byId.jobButton);
    assert.match(s.doc.byId.threemfPreviewError.textContent, /unexpected file/);
    assert.equal(s.parses.length, 0);
  });

  await scenario("byte budget is checked from the header and the body", async () => {
    let s = setup({ fetch: async () => mkResponse({ length: 2048 }) });
    await s.preview.open("abc", s.doc.byId.jobButton);
    assert.match(s.doc.byId.threemfPreviewError.textContent, /larger than/);
    assert.equal(s.parses.length, 0);
    s.doc.byId.threemfPreviewDlg.close();

    s = setup({ fetch: async () => mkResponse({ length: null, body: new Uint8Array(2048) }) });
    await s.preview.open("abc", s.doc.byId.jobButton);
    assert.match(s.doc.byId.threemfPreviewError.textContent, /larger than/);
    assert.equal(s.parses.length, 0);
  });

  await scenario("stream cap cancels absent and lying lengths before the remaining payload", async () => {
    for (const length of [null, 8]) {
      let pulls = 0, cancels = 0;
      const response = mkResponse({ length });
      response.body = new ReadableStream({
        pull(controller) {
          pulls++;
          if (pulls <= 4) controller.enqueue(new Uint8Array(pulls === 1 ? 600 : 500));
          else controller.close();
          // The tail must remain unread; keep the fixture finite if the cap regresses.
        },
        cancel() { cancels++; },
      }, { highWaterMark: 0 });
      const s = setup({ fetch: async () => response });
      await s.preview.open("oversized", s.doc.byId.jobButton);
      assert.equal(pulls, 2, "stop at the first chunk exceeding the running cap");
      assert.equal(cancels, 1);
      assert.equal(response.body.locked, false);
      assert.equal(s.requests[0].init.signal.aborted, true);
      assert.equal(s.preview.state.reader, null);
      assert.equal(s.parses.length, 0);
      assert.equal(viewers.length, 0);
      assert.match(s.doc.byId.threemfPreviewError.textContent, /larger than/);
    }
  });

  await scenario("valid chunked body at the cap preserves all bytes", async () => {
    const expected = Uint8Array.from({ length: 180000 }, (_, i) => i % 251);
    let chunk = 0;
    const response = mkResponse();
    response.body = new ReadableStream({
      pull(controller) {
        if (chunk === 0) controller.enqueue(expected.slice(0, 30000));
        else if (chunk === 1) controller.enqueue(expected.slice(30000, 100000));
        else if (chunk === 2) controller.enqueue(expected.slice(100000));
        else controller.close();
        chunk++;
      },
    }, { highWaterMark: 0 });
    const s = setup({ fetch: async () => response });
    s.api.LIMITS.inputBytes = expected.byteLength; // Exercise buffer growth and its hard ceiling.
    await s.preview.open("exact-cap", s.doc.byId.jobButton);
    assert.equal(s.parses.length, 1);
    assert.deepEqual(new Uint8Array(s.parses[0].buffer), expected);
    assert.equal(response.body.locked, false);
    assert.equal(s.preview.state.reader, null);
    assert.equal(viewers.length, 1);
    s.doc.byId.threemfPreviewDlg.close();
  });

  await scenario("close cancels a pending native stream read", async () => {
    let cancels = 0;
    const response = mkResponse();
    response.body = new ReadableStream({ cancel() { cancels++; } });
    const s = setup({ fetch: async () => response });
    const pending = s.preview.open("pending", s.doc.byId.jobButton);
    await tick();
    assert.ok(s.preview.state.reader);
    s.doc.byId.threemfPreviewDlg.close();
    await pending;
    assert.equal(cancels, 1);
    assert.equal(response.body.locked, false);
    assert.equal(s.parses.length, 0);
    assert.equal(viewers.length, 0);
    assert.equal(s.doc.focused, s.doc.byId.jobButton);
    assert.equal(s.doc.byId.threemfPreviewError.hidden, true);
  });

  await scenario("late old read cannot clear or paint over a reopened stream", async () => {
    const oldGate = deferred(), newGate = deferred();
    let oldCancels = 0, oldReleases = 0, newReads = 0;
    // Deliberately ignore cancellation until oldGate resolves to exercise stale guards.
    const oldReader = {
      read: () => oldGate.promise,
      cancel: async () => { oldCancels++; },
      releaseLock: () => { oldReleases++; },
    };
    const newReader = {
      read: async () => ++newReads === 1 ? newGate.promise : { done: true },
      cancel: async () => {},
      releaseLock: () => {},
    };
    const s = setup({ fetch: async url => mkResponse({
      reader: url.includes("/old/") ? oldReader : newReader,
      disposition: url.includes("/old/") ? 'inline; filename="old.3mf"' : 'inline; filename="new.3mf"',
    }) });
    const first = s.preview.open("old", s.doc.byId.jobButton);
    await tick();
    assert.equal(s.preview.state.reader, oldReader);
    s.doc.byId.threemfPreviewDlg.close();
    const second = s.preview.open("new", s.doc.byId.jobButton);
    await tick();
    assert.equal(s.preview.state.reader, newReader);
    oldGate.resolve({ done: false, value: new Uint8Array(2048) });
    await first;
    assert.ok(oldCancels >= 1);
    assert.equal(oldReleases, 1);
    assert.equal(s.preview.state.reader, newReader);
    assert.equal(s.requests[1].init.signal.aborted, false);
    assert.equal(s.parses.length, 0);
    assert.equal(s.doc.byId.threemfPreviewError.hidden, true);
    assert.equal(s.doc.byId.threemfPreviewBusy.hidden, false);
    newGate.resolve({ done: false, value: new Uint8Array(8) });
    await second;
    assert.equal(s.parses.length, 1);
    assert.equal(viewers.length, 1);
    assert.match(s.doc.byId.threemfPreviewSummary.textContent, /^new\.3mf/);
    s.doc.byId.threemfPreviewDlg.close();
  });

  await scenario("read failure cancels and releases the stream without parsing", async () => {
    let cancels = 0, releases = 0;
    const reader = {
      read: async () => { throw new Error("transport failed"); },
      cancel: async () => { cancels++; },
      releaseLock: () => { releases++; },
    };
    const s = setup({ fetch: async () => mkResponse({ reader }) });
    await s.preview.open("failed", s.doc.byId.jobButton);
    assert.equal(cancels, 1);
    assert.equal(releases, 1);
    assert.equal(s.parses.length, 0);
    assert.equal(s.preview.state.reader, null);
    assert.equal(s.doc.byId.threemfPreviewError.hidden, false);
  });

  await scenario("parser codes map to English, never Czech or a stack", async () => {
    let s = setup({
      parse: async () => {
        const err = new Error("nesouvislé komponenty");
        err.code = "VIEW3MF_UNSUPPORTED_COMPONENTS";
        throw err;
      },
    });
    await s.preview.open("abc", s.doc.byId.jobButton);
    assert.match(s.doc.byId.threemfPreviewError.textContent, /nested components/);
    assert.equal(s.doc.byId.threemfPreviewError.textContent.includes("nesouvislé"), false);
    assert.equal(viewers.length, 0);
    s.doc.byId.threemfPreviewDlg.close();

    s = setup({ parse: async () => { throw new Error("žádné trojúhelníky"); } });
    await s.preview.open("abc", s.doc.byId.jobButton);
    assert.match(s.doc.byId.threemfPreviewError.textContent, /could not be read/);
    assert.equal(s.doc.byId.threemfPreviewError.textContent.includes("trojúhelníky"), false);
  });

  await scenario("close during fetch aborts and restores trigger focus", async () => {
    const gate = deferred();
    let aborted = false;
    const s = setup({
      fetch: async (url, init) => {
        init.signal.addEventListener("abort", () => { aborted = true; });
        return gate.promise;
      },
    });
    const pending = s.preview.open("abc", s.doc.byId.jobButton);
    await tick();
    assert.equal(s.requests.length, 1);
    s.doc.byId.threemfPreviewDlg.close();
    gate.resolve(mkResponse());
    await pending;

    assert.equal(aborted, true);
    assert.equal(s.parses.length, 0);
    assert.equal(viewers.length, 0);
    assert.equal(s.doc.byId.threemfPreviewBusy.hidden, true);
    assert.equal(s.doc.byId.threemfPreviewError.hidden, true);
    assert.equal(s.doc.focused, s.doc.byId.jobButton);
  });

  await scenario("close during parse drops the stale model", async () => {
    const gate = deferred();
    const s = setup({ parse: async () => gate.promise });
    const pending = s.preview.open("abc", s.doc.byId.jobButton);
    await tick();
    assert.equal(s.parses.length, 1);
    assert.equal(viewers.length, 0);
    // parse was entered; the fake returns the gate
    s.doc.byId.threemfPreviewDlg.close();
    gate.resolve(MODEL);
    await pending;

    assert.equal(viewers.length, 0);
    assert.equal(s.doc.byId.threemfPreviewSummary.textContent, "");
    assert.equal(s.doc.byId.threemfPreviewBusy.hidden, true);
    assert.equal(s.doc.focused, s.doc.byId.jobButton);
  });

  await scenario("immediate reopen: the older result cannot win", async () => {
    const gateA = deferred();
    let abortedA = false;
    const s = setup({
      fetch: async (url, init) => {
        if (url.includes("/a/")) {
          init.signal.addEventListener("abort", () => { abortedA = true; });
          return gateA.promise;
        }
        return mkResponse({ disposition: 'inline; filename="b.3mf"' });
      },
      parse: async () => MODEL,
    });
    const first = s.preview.open("a", s.doc.byId.jobButton);
    await tick();
    assert.equal(s.requests.length, 1);
    await s.preview.open("b", s.doc.byId.jobButton);
    assert.equal(abortedA, true);
    assert.equal(viewers.length, 1);
    assert.match(s.doc.byId.threemfPreviewSummary.textContent, /^b\.3mf/);

    gateA.resolve(mkResponse({ disposition: 'inline; filename="a.3mf"' }));
    await first;

    assert.equal(viewers.length, 1, "only the newer viewer survives");
    assert.match(s.doc.byId.threemfPreviewSummary.textContent, /^b\.3mf/);
    assert.equal(s.doc.byId.threemfPreviewError.hidden, true);
    assert.equal(s.preview.state.viewer, viewers[0]);
  });

  await scenario("single active viewer: reopening disposes the previous one", async () => {
    const s = setup({ parse: async () => MODEL });
    await s.preview.open("a", s.doc.byId.jobButton);
    const first = viewers[0];
    await s.preview.open("b", s.doc.byId.jobButton);
    assert.equal(first.disposed, 1);
    assert.equal(viewers.length, 2);
    assert.equal(s.preview.state.viewer, viewers[1]);
    s.doc.byId.threemfPreviewDlg.close();
    assert.equal(viewers[1].disposed, 1);
  });

  await scenario("setModel failure disposes the partial viewer", async () => {
    const s = setup({
      makeViewer: (canvas, o) => {
        const v = new FakeViewer(canvas, o);
        v.setModel = () => { throw new Error("shader failure"); };
        return v;
      },
    });
    await s.preview.open("abc", s.doc.byId.jobButton);
    assert.equal(viewers.length, 1);
    assert.equal(viewers[0].disposed, 1);
    assert.equal(s.doc.byId.threemfPreviewCanvas.hidden, true);
    assert.equal(s.doc.byId.threemfPreviewError.hidden, false);
    assert.equal(s.doc.byId.threemfPreviewBusy.hidden, true);
    assert.equal(s.doc.focused, s.doc.byId.threemfPreviewClose);
  });

  await scenario("reset honours reduced motion", async () => {
    let s = setup({ reduced: true, parse: async () => MODEL });
    await s.preview.open("abc", s.doc.byId.jobButton);
    s.preview.reset();
    assert.deepEqual(viewers[0].resetCalls, [false]);
    s.doc.byId.threemfPreviewDlg.close();
    viewers = [];

    s = setup({ reduced: false, parse: async () => MODEL });
    await s.preview.open("abc", s.doc.byId.jobButton);
    s.preview.reset();
    assert.deepEqual(viewers[0].resetCalls, [true]);
  });

  await scenario("keyboard camera and zoom controls", async () => {
    const s = setup({ reduced: true, parse: async () => MODEL });
    await s.preview.open("abc", s.doc.byId.jobButton);
    const v = viewers[0];
    const ev = key => ({ key, prevented: false, shiftKey: false, preventDefault() { this.prevented = true; } });

    let e = ev("ArrowLeft");
    s.preview.handleKey(e);
    assert.equal(e.prevented, true);
    assert.equal(v.theta, -0.12);

    e = ev("ArrowUp");
    s.preview.handleKey(e);
    assert.equal(v.phi, 0.88);

    e = ev("+");
    s.preview.handleKey(e);
    assert.equal(v.radius, 9);

    e = ev("-");
    s.preview.handleKey(e);
    assert.ok(Math.abs(v.radius - 9.9) < 1e-9);

    e = ev("Home");
    s.preview.handleKey(e);
    assert.equal(e.prevented, true);
    assert.deepEqual(v.resetCalls, [false]);

    e = ev("x");
    s.preview.handleKey(e);
    assert.equal(e.prevented, false);
  });

  await scenario("URL encoding stays same-origin", async () => {
    const s = setup({ parse: async () => MODEL });
    await s.preview.open("a b/c", s.doc.byId.jobButton);
    assert.equal(s.requests[0].url, "/api/jobs/a%20b%2Fc/3mf");
  });

  await scenario("default factory constructs win.View3mf.Viewer", async () => {
    const doc = new Doc();
    const win = makeWin();
    win.View3mf = apiWith(async () => MODEL);
    // no viewerApi and no makeViewer: this drives the production default exactly
    const preview = createThreeMfPreview({
      doc,
      win,
      loadVendor: async () => {},
      fetch: async () => mkResponse(),
    });
    preview.init();
    await preview.open("def456", doc.byId.jobButton);
    assert.equal(viewers.length, 1);
    assert.ok(viewers[0] instanceof FakeViewer);
    assert.deepEqual(viewers[0].opt.autoRotate, { enabled: false });
    assert.equal(doc.byId.threemfPreviewError.hidden, true);
    assert.equal(doc.byId.threemfPreviewSummary.textContent,
      "cube.3mf · 3 triangles · 10.0 × 20.0 × 30.0 mm");
    doc.byId.threemfPreviewDlg.close();
    assert.equal(viewers[0].disposed, 1);
    assert.equal(preview.state.viewer, null);
  });

  console.log("all 3MF preview scenarios passed");
})().catch(err => {
  console.error(err && err.stack ? err.stack : err);
  process.exit(1);
});
"""


@pytest.mark.skipif(NODE is None, reason="node is required to exercise the inline UI")
def test_3mf_preview_lifecycle_in_node(page):
    eligible = function_body(page, "jobHas3mf")
    factory = function_body(page, "createThreeMfPreview")
    source = HARNESS.replace("__ELIGIBLE__", eligible).replace("__FACTORY__", factory)
    proc = subprocess.run(
        [NODE, "-e", source],
        capture_output=True, text=True, timeout=120,
    )
    assert proc.returncode == 0, f"node exited {proc.returncode}\n{proc.stdout}\n{proc.stderr}"
    assert "all 3MF preview scenarios passed" in proc.stdout


# Run the byte-identical shipped renderer, not FakeViewer, against accounting GL/DOM
# primitives. Context loss releases even shaders/programs abandoned by its constructor.
REAL_RENDERER_LIFECYCLE = r"""
const RealViewer = require(__VIEWER_PATH__).Viewer;
const frames = new Map(), observers = new Set(), contexts = [];
let nextFrame = 0, failure = null;
global.window = { devicePixelRatio: 1 };
global.requestAnimationFrame = callback => {
  frames.set(++nextFrame, callback);
  return nextFrame;
};
global.cancelAnimationFrame = id => frames.delete(id);
global.ResizeObserver = class {
  observe(canvas) { this.canvas = canvas; observers.add(this); }
  disconnect() { observers.delete(this); }
};

class CountingGL {
  constructor(canvas, fail) {
    this.canvas = canvas;
    this.fail = fail;
    this.lost = false;
    this.losses = 0;
    this.uploads = 0;
    this.draws = 0;
    this.resources = Object.fromEntries(["Shader", "Program", "Buffer", "Texture"].map(k => [k, new Set()]));
    this.deletes = {};
    contexts.push(this);
  }
  getExtension(name) {
    if (name !== "WEBGL_lose_context") return null;
    return { loseContext: () => {
      this.losses++;
      this.atLoss = Object.fromEntries(Object.entries(this.resources).map(([k, v]) => [k, v.size]));
      for (const resources of Object.values(this.resources)) resources.clear();
      this.lost = true;
      assert.equal(Object.values(this.canvas.listeners).flat().length, 0,
        "remove anonymous context-lost listener before releasing the context");
      this.canvas.dispatch("webglcontextlost", { preventDefault() {} });
    } };
  }
  getShaderParameter() { return this.fail !== "shader"; }
  getShaderInfoLog() { return "synthetic compile failure"; }
  getProgramParameter() { return true; }
  getAttribLocation() { return 0; }
  getUniformLocation() { return {}; }
  bufferData() {
    this.uploads++;
    if (this.fail === "bed" && this.uploads === 1) throw new Error("synthetic bed-init failure");
    if (this.fail === "model" && this.uploads === 3) throw new Error("synthetic model upload failure");
  }
  drawArrays() { assert.equal(this.lost, false); this.draws++; }
}
for (const kind of ["Shader", "Program", "Buffer", "Texture"]) {
  CountingGL.prototype["create" + kind] = function() {
    assert.equal(this.lost, false);
    const resource = {};
    this.resources[kind].add(resource);
    return resource;
  };
  CountingGL.prototype["delete" + kind] = function(resource) {
    this.resources[kind].delete(resource);
    this.deletes[kind] = (this.deletes[kind] || 0) + 1;
  };
}
for (const method of [
  "shaderSource", "compileShader", "attachShader", "linkProgram", "bindTexture",
  "texParameteri", "enable", "clearColor", "bindBuffer", "texImage2D", "useProgram",
  "uniform1f", "viewport", "clear", "uniformMatrix4fv", "uniform3fv",
  "enableVertexAttribArray", "vertexAttribPointer", "activeTexture", "uniform1i",
  "disable", "depthMask",
]) CountingGL.prototype[method] = function() { assert.equal(this.lost, false); };

(async () => {
  const doc = new Doc(), win = makeWin({ reduced: true });
  doc.contextFactory = canvas => new CountingGL(canvas, canvas.id ? failure : null);
  win.View3mf = { Viewer: RealViewer, parse: async () => MODEL, LIMITS: { inputBytes: 1024 } };
  const preview = createThreeMfPreview({
    doc, win, loadVendor: async () => {}, fetch: async () => mkResponse(),
  }); // No viewer factory override: exercise real constructor and real dispose().
  preview.init();
  const originalAttrs = { role: "img", tabindex: "0", "aria-label": "3-D preview" };
  doc.byId.threemfPreviewCanvas.attrs = { ...originalAttrs };
  const seenCanvases = new Set();

  for (failure of [null, null, "shader", null, "bed", null, "model", null]) {
    const canvas = doc.byId.threemfPreviewCanvas;
    assert.equal(seenCanvases.has(canvas), false, "each renderer gets a fresh canvas");
    seenCanvases.add(canvas);
    const before = contexts.length;
    await preview.open("real-renderer", doc.byId.jobButton);
    assert.equal(contexts.length, before + 2, "one capability probe plus one renderer context");
    const probe = contexts[before], gl = contexts[before + 1];
    assert.equal(probe.lost, true, "capability probes are explicitly released");
    assert.equal(probe.losses, 1);
    assert.equal(gl.canvas, canvas);

    if (failure) {
      assert.equal(preview.state.viewer, null);
      assert.equal(preview.state.surface, null);
      assert.equal(doc.byId.threemfPreviewError.hidden, false);
      assert.equal(doc.focused, doc.byId.threemfPreviewClose);
      assert.equal(doc.byId.threemfPreviewError.textContent.includes("synthetic"), false);
      assert.ok(gl.atLoss.Shader > 0, "failure left actual compiled/created shader resources to release");
      if (failure !== "model") assert.ok(gl.atLoss.Program > 0);
      else assert.equal(gl.atLoss.Program, 0, "setModel failure still calls real dispose");
      if (failure === "bed") assert.ok(gl.atLoss.Buffer > 0 && gl.atLoss.Texture > 0);
    } else {
      const viewer = preview.state.viewer;
      assert.ok(viewer instanceof RealViewer);
      assert.equal(doc.byId.threemfPreviewError.hidden, true);
      assert.equal(Object.values(canvas.listeners).flat().length, 8);
      assert.equal(observers.size, 1);
      assert.equal(frames.size, 1);
      assert.equal(gl.lost, false);
      viewer.render();
      assert.ok(gl.draws > 0, "real renderer uploaded and drew the model");
      assert.equal(doc.focused, canvas);
      const theta = viewer.theta;
      preview.handleKey({ key: "ArrowLeft", preventDefault() {} });
      assert.equal(viewer.theta, theta - 0.12);
      preview.reset();
      assert.equal(viewer.anim, null, "reduced-motion reset remains instant");
      doc.byId.threemfPreviewClose.dispatch("click", {});
      assert.equal(viewer.disposed, true);
      assert.equal(gl.atLoss.Buffer, 0, "real dispose deleted buffers before context release");
      assert.ok(gl.deletes.Program > 0 && gl.deletes.Texture > 0);
      assert.ok(gl.atLoss.Shader > 0, "context release also frees vendor's undeleted shaders");
    }
    assert.equal(gl.lost, true);
    assert.equal(gl.losses, 1);
    assert.equal(Object.values(gl.resources).reduce((sum, set) => sum + set.size, 0), 0);
    assert.equal(Object.values(canvas.listeners).flat().length, 0);
    assert.equal(observers.size, 0);
    assert.equal(frames.size, 0);
    assert.notEqual(doc.byId.threemfPreviewCanvas, canvas);
    assert.equal(doc.contains(canvas), false);
    assert.deepEqual(doc.byId.threemfPreviewCanvas.attrs, originalAttrs);
    assert.equal(doc.byId.threemfPreviewCanvas.hidden, true);
    assert.equal(Object.values(doc.byId.threemfPreviewCanvas.listeners).flat().length, 0);
    assert.equal(preview.state.surface, null);
    if (doc.byId.threemfPreviewDlg.open) doc.byId.threemfPreviewDlg.close();
    assert.equal(doc.focused, doc.byId.jobButton);
  }
  assert.ok(contexts.every(gl => gl.lost && gl.losses === 1));
  console.log("real renderer lifecycle passed");
})().catch(err => { console.error(err.stack || err); process.exit(1); });
"""


@pytest.mark.skipif(NODE is None, reason="node is required to exercise the real renderer")
def test_real_3mf_renderer_releases_partial_construction_and_reopen_resources(page):
    setup = HARNESS[:HARNESS.index("\n(async () => {\n")]
    source = (setup + REAL_RENDERER_LIFECYCLE).replace(
        "__ELIGIBLE__", function_body(page, "jobHas3mf")
    ).replace(
        "__FACTORY__", function_body(page, "createThreeMfPreview")
    ).replace(
        "__VIEWER_PATH__", json.dumps(str(ROOT / "app/vendor/view3mf/view3mf-viewer.js"))
    )
    proc = subprocess.run([NODE, "-e", source], capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, f"node exited {proc.returncode}\n{proc.stdout}\n{proc.stderr}"
    assert "real renderer lifecycle passed" in proc.stdout
