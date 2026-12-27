const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const html = fs.readFileSync('app/index.html', 'utf8');
const code = html.slice(html.indexOf('const aiOptionFields ='), html.indexOf('async function slicePrintOptions()'));
assert(code.startsWith('const aiOptionFields ='));
class Element {
  constructor(tag = '') { this.tag = tag; this.children = []; this.textContent = ''; this.value = 'no'; this.checked = false; this.disabled = false; this.hidden = false; this.events = {}; }
  appendChild(child) { this.children.push(child); }
  replaceChildren() { this.children = []; }
  setAttribute(name, value) { this[name] = value; }
  addEventListener(name, fn) { this.events[name] = fn; }
}
const ids = Object.fromEntries(['aiAdviceReview', 'aiAdviceStatus', 'printOptionsAskAI', 'optSupports', 'optBrim', 'optAutoOrient', 'optShrinkFit', 'supportFins'].map(id => [id, new Element()]));
const requests = [];
let resolveFetch;
const context = vm.createContext({
  document: {getElementById: id => ids[id], createElement: tag => new Element(tag)},
  $: selector => ids[selector.slice(1)],
  printOptionsJobId: 'job/1', printOptionsJob: {id: 'job/1', status: 'awaiting_confirm', filename: 'model.stl'},
  applyPrintOptionsConstraints: () => {},
  fetch: (url, options) => { requests.push([url, options]); return new Promise(resolve => { resolveFetch = resolve; }); },
});
vm.runInContext(`function el(tag, attrs = {}, children = []) { const e = document.createElement(tag); for (const [k,v] of Object.entries(attrs)) { if (k === 'text') e.textContent = v; else e.setAttribute(k,v); } for (const c of children) e.appendChild(c); return e; }\n${code}`, context);
const advice = {summary: '<img src=x onerror=alert(1)>', options: {supports: true, brim: false, auto_orient: true, shrink_to_fit: false, support_fins: false}, suggested_process: 'Process', preset_notes: ['note'], warnings: ['warning']};
const response = data => ({ok: true, json: async () => data});
(async () => {
  const pending = context.askAiAdvice();
  assert.equal(requests[0][0], '/api/jobs/job%2F1/ai-advice');
  assert.equal(requests[0][1].method, 'POST');
  resolveFetch(response(advice));
  await pending;
  assert.equal(ids.aiAdviceReview.hidden, false);
  assert.equal(ids.aiAdviceReview.children[1].textContent, advice.summary);
  assert.equal(ids.optSupports.value, 'no');
  ids.aiAdviceReview.children.at(-1).events.click();
  assert.equal(ids.optSupports.value, 'yes');
  assert.equal(ids.optAutoOrient.value, 'yes');
  assert.equal(requests.length, 1);
  const stale = context.askAiAdvice();
  context.printOptionsJobId = 'another';
  context.clearAiAdvice();
  resolveFetch(response(advice));
  await stale;
  assert.equal(ids.aiAdviceReview.hidden, true);
  context.printOptionsJobId = 'job/1';
  ids.supportFins.disabled = true;
  const conflict = context.askAiAdvice();
  resolveFetch(response({...advice, options: {...advice.options, support_fins: true}}));
  await conflict;
  ids.optSupports.value = 'no';
  ids.aiAdviceReview.children.at(-1).events.click();
  assert.equal(ids.optSupports.value, 'no');
  assert.match(ids.aiAdviceStatus.textContent, /conflict/);
  const invalid = context.askAiAdvice();
  resolveFetch(response({...advice, options: {}}));
  await invalid;
  assert.equal(ids.aiAdviceReview.hidden, true);
  assert.match(ids.aiAdviceStatus.textContent, /invalid advice/);
  console.log('AI advice UI tests passed');
})().catch(error => { console.error(error); process.exitCode = 1; });
