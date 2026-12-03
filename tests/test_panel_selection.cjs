// Run with: node --test tests/test_panel_selection.cjs
// Exercise the shipped script with local DOM/MCP stubs, never a live agent.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { test } = require('node:test');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname, '../assets/panel.html'), 'utf8')
  .match(/<script>\s*(\(function \(\) \{[\s\S]*?)<\/script>/)[1]
  .replace(/\}\)\(\);\s*$/, 'globalThis.panel = { applySnapshot, fetchSnapshot, fetchDetail, submitComposer }; })();');
const flush = () => new Promise((resolve) => setImmediate(resolve));

class Element {
  constructor() {
    this.style = {};
    this.value = '';
    this.dataset = {};
    this.classList = { add() {}, remove() {}, toggle() {} };
    this.scrollTop = 0;
    this.scrollHeight = 100;
    this.clientHeight = 100;
    this.handlers = new Map();
  }
  addEventListener(name, callback) {
    this.handlers.set(name, callback);
  }
  fire(name) {
    return this.handlers.get(name)?.();
  }
  getAttribute(name) {
    return this.attrs?.[name] || '';
  }
  setAttribute() {}
  querySelectorAll(selector) {
    if (selector !== '.session-row') return [];
    return Array.from((this.innerHTML || '').matchAll(/data-run="([^"]+)" data-tid="([^"]*)"/g), (m) => {
      const row = new Element();
      row.attrs = { 'data-run': m[1], 'data-tid': m[2] };
      return row;
    });
  }
}

function fixture() {
  const elements = new Map();
  const get = (id) => {
    if (!elements.has(id)) elements.set(id, new Element());
    return elements.get(id);
  };
  const requests = [];
  let app;
  const context = {
    window: { __MCP_EXT_APPS__: { App: class {
      constructor() { app = this; }
      connect() { return new Promise(() => {}); }
      callServerTool(call) {
        return new Promise((resolve) => requests.push({
          ...call, answered: false, respond(data) {
            this.answered = true;
            resolve({ structuredContent: data });
          },
        }));
      }
    } } },
    document: { getElementById: get, addEventListener() {} },
    setTimeout() {}, clearTimeout() {}, setInterval() {}, clearInterval() {},
  };
  // Same elements must be returned for event dispatch on rendered rows.
  const list = get('sessionList');
  let html = '';
  Object.defineProperty(list, 'innerHTML', { get: () => html, set(value) {
    html = value;
    list.rows = Element.prototype.querySelectorAll.call(list, '.session-row');
  } });
  list.querySelectorAll = (selector) => selector === '.session-row' ? list.rows || [] : [];
  vm.runInNewContext(source, context);
  function request(name, criterion = () => true) {
    const found = requests.find((r) => !r.answered && r.name === name && criterion(r.arguments));
    assert.ok(found, 'missing request: ' + name);
    return found;
  }
  return {
    get, requests, request, app, panel: context.panel,
    bound(runs, conversation = 'conv-1') {
      app.ontoolinput({ arguments: { conversation_id: conversation } });
      context.panel.applySnapshot(snapshot(runs, conversation));
    },
    choose(run) {
      const row = list.rows.find((el) => el.getAttribute('data-run') === run.run_dir);
      assert.ok(row);
      row.fire('click');
    },
    type(text) {
      const input = get('composerInput');
      input.value = text;
      input.fire('input');
    },
    async detail(run, verification) {
      request('codex_panel_data', (args) => args.action === 'detail' &&
        (args.run_dir === run.run_dir || args.thread_id === run.thread_id))
        .respond({
          run,
          turns: [{ id: 'turn-' + run.run_dir, assistant_reply: 'Local fixture', status: 'ok', verification }],
        });
      await flush();
    },
  };
}

const A = { run_dir: '/fixture/runs/a', thread_id: 'thread-a', display_title: 'Agent A',
  workdir: '/fixture/repo', sandbox: 'read-only', writer_lock:'unlocked', status: 'ok' };
const B = { ...A, run_dir: '/fixture/runs/b', thread_id: 'thread-b', display_title: 'Agent B' };
const snapshot = (runs = [A, B], conversation = 'conv-1') => ({
  scope: 'current', runs, active_conversation_id: conversation,
  active_conversation_source: 'explicit', review:{schema_version:1,binding:'bound',runs:[]},
  counts: { current_subagents: runs.length, all_subagents: runs.length },
});

test('a late result cannot restore the previous thread after switching', async () => {
  const h = fixture();
  h.bound();
  await h.detail(A);
  h.type('draft A');
  h.panel.fetchDetail(false); // A is refreshing when B is clicked.
  h.choose(B);
  assert.equal(h.get('composerInput').value, '');
  assert.equal(h.get('composerInput').disabled, true);
  await h.panel.submitComposer();
  assert.equal(h.requests.filter((r) => r.name === 'codex_panel_send').length, 0);

  assert.equal(h.requests.filter((r) => !r.answered && r.arguments.action === 'detail').length, 1);
  await h.detail(A); // The previous generation finishes; its reply is discarded.
  assert.equal(h.get('composerInput').disabled, true);
  await h.detail(B); // This request starts only after A completes.
  assert.equal(h.get('topbarTitle').textContent, 'Agent B');
  h.type('use B');
  const sent = h.panel.submitComposer();
  const request = h.request('codex_panel_send');
  assert.equal(request.arguments.thread_id, B.thread_id);
  assert.equal(request.arguments.run_dir, B.run_dir);
  request.respond({ ok: true, delivery: 'dispatch_queue' });
  await sent;
});

test('drafts are kept per target and a writable selection does not carry over', async () => {
  const h = fixture();
  const writable = { ...A, sandbox:'workspace-write' };
  h.bound([writable,B]);
  await h.detail(writable);
  assert.match(h.get('composerSandboxBtn').textContent, /工作区可写/);
  h.get('composerSandboxBtn').fire('click');
  assert.match(h.get('composerSandboxBtn').textContent, /只读/);
  h.type('only for A');
  h.choose(B);
  await h.detail(B);
  assert.match(h.get('composerSandboxBtn').textContent, /只读/);
  assert.equal(h.get('composerSandboxBtn').disabled, true);
  h.get('composerSandboxBtn').fire('click'); // Defend even against a stale click listener.
  assert.match(h.get('composerSandboxBtn').textContent, /只读/);
  assert.equal(h.get('composerInput').value, '');
  h.type('only for B');
  h.choose(writable);
  await h.detail(writable);
  assert.equal(h.get('composerInput').value, 'only for A');
  assert.match(h.get('composerSandboxBtn').textContent, /工作区可写/);
});

test('an earlier send completion does not clear or retarget a different draft', async () => {
  const h = fixture();
  h.bound();
  await h.detail(A);
  h.type('send to A');
  const sent = h.panel.submitComposer();
  const earlier = h.request('codex_panel_send');
  assert.equal(earlier.arguments.thread_id, A.thread_id);
  h.choose(B);
  await h.detail(B);
  // A second panel thread may retain a local draft while A's request resolves.
  h.type('keep in B');
  earlier.respond({ ok: true, run_dir: '/fixture/runs/a2', delivery: 'subagent_started' });
  await sent;
  assert.equal(h.get('composerInput').value, 'keep in B');
  assert.equal(h.get('topbarTitle').textContent, 'Agent B');
});

test('snapshot polls preserve the explicitly requested conversation and workspace', async () => {
  const h = fixture();
  h.app.ontoolinput({ arguments: { conversation_id: 'conv-requested', workdir: '/fixture/pinned' } });
  h.panel.fetchSnapshot();
  const poll = h.request('codex_panel_data', (args) => args.action === 'snapshot');
  assert.equal(poll.arguments.conversation_id, 'conv-requested');
  assert.equal(poll.arguments.workdir, '/fixture/pinned');
  poll.respond(snapshot([B], 'conv-requested'));
  await flush();
});

test('no configured verification is not displayed as a failure or a pass', async () => {
  const h = fixture();
  h.bound([A]);
  await h.detail(A, { status: 'not_configured', checks: [], required_files: [] });
  assert.match(h.get('chatScroll').innerHTML, /未配置验收/);
  assert.doesNotMatch(h.get('chatScroll').innerHTML, /artifact-chip (?:ok|fail)/);
});

test('a response from a previous visit to the same thread is also stale', async () => {
  const h = fixture();
  h.bound();
  await h.detail(A);
  h.panel.fetchDetail(false);
  const olderA = h.request('codex_panel_data', (args) => args.thread_id === A.thread_id);
  h.choose(B);
  h.choose(A);
  assert.equal(h.requests.filter((r) => !r.answered && r.arguments.action === 'detail').length, 1);
  olderA.respond({ run: A, turns: [] });
  await flush();
  assert.notEqual(h.get('topbarTitle').textContent, 'Agent A');
  await h.detail({ ...A, display_title: 'Newest A' });
  assert.equal(h.get('topbarTitle').textContent, 'Newest A');
});

test('automatic selection retains neither the previous target nor its draft', async () => {
  const h = fixture();
  h.bound();
  await h.detail(A);
  h.type('original target only');
  h.bound([B], 'conv-2');
  assert.equal(h.get('composerInput').value, '');
  assert.equal(h.get('composerInput').disabled, true);
  await h.panel.submitComposer();
  assert.equal(h.requests.filter((r) => r.name === 'codex_panel_send').length, 0);
  await h.detail(B);
  assert.equal(h.get('topbarTitle').textContent, 'Agent B');
});

test('passing legacy results without evidence stay neutral, but schema verification is shown', async () => {
  const h = fixture();
  h.bound([A]);
  await h.detail(A, { status: 'passed', checks: [], required_files: [] });
  assert.match(h.get('chatScroll').innerHTML, /验收证据未记录/);
  h.panel.fetchDetail(false);
  await h.detail(A, { status: 'passed', checks: [], required_files: [],
    scope: 'schema, files, image decoding and generation provenance; visual content requires host review' });
  assert.match(h.get('chatScroll').innerHTML, /artifact-chip ok.*已通过配置的检查/);
});

test('an unbound initial view never displays runs guessed from host recency', () => {
  const h = fixture();
  h.panel.applySnapshot({ ...snapshot([A]), active_conversation_source: 'hook_focus',
    review: { schema_version: 1, binding: 'unbound', runs: [] } });
  assert.equal(h.get('scopeText').textContent, '未绑定');
  assert.equal(h.get('sessionList').rows.length, 0);
  assert.ok(h.requests.every((r) => r.arguments.action !== 'detail'));
});

test('a detail read carries the same bound scope and workdir as the list', async () => {
  const h = fixture();
  h.app.ontoolinput({ arguments: { conversation_id: 'conv-a', workdir: '/fixture/owned' } });
  h.panel.applySnapshot({ ...snapshot([A], 'conv-a'), active_conversation_source: 'explicit',
    review: { schema_version: 1, binding: 'bound', runs: [] } });
  const request = h.request('codex_panel_data', (args) => args.action === 'detail');
  assert.equal(request.arguments.scope, 'current');
  assert.equal(request.arguments.workdir, '/fixture/owned');
  assert.equal(request.arguments.conversation_id, 'conv-a');
});

test('mount and unversioned host results cannot opt a view into global history', async () => {
  const h = fixture();
  h.app.ontoolinput({ arguments: { scope: 'all' } });
  h.app.ontoolresult({ structuredContent: {snapshot: { ...snapshot([A]), scope: 'all' }} });
  assert.equal(h.get('sessionList').rows.length, 0);
  assert.equal(h.requests.length, 0);
  h.get('scopeToggleBtn').fire('click');
  const request = h.request('codex_panel_data', (args) => args.action === 'snapshot');
  assert.equal(request.arguments.scope, 'all');
  assert.ok(!request.arguments.conversation_id);
});

test('a same-thread reply for a different run is not a valid composer target', async () => {
  const h = fixture();
  h.bound([A]);
  h.request('codex_panel_data', (args) => args.action === 'detail')
    .respond({ run: { ...B, thread_id: A.thread_id }, turns: [] });
  await flush();
  assert.equal(h.get('composerInput').disabled, true);
  h.type('do not send');
  await h.panel.submitComposer();
  assert.equal(h.requests.filter((r) => r.name === 'codex_panel_send').length, 0);
});

test('terminal execution does not inherit a stale verifying progress phase', () => {
  const h = fixture();
  const run = {...A, run_id:'terminal', status:'ok', phase:'verifying', active:false};
  h.app.ontoolinput({ arguments: { conversation_id: 'conv-1' } });
  h.panel.applySnapshot({ ...snapshot([run]), review: {
    schema_version:1, binding:'bound', runs:[{run_id:'terminal',execution_status:'completed'}],
  } });
  assert.match(h.get('sessionList').innerHTML, /已完成/);
  assert.doesNotMatch(h.get('sessionList').innerHTML, /核验中/);
});

test('known shared or unverified sandbox details cannot dispatch follow-ups', async () => {
  for (const run of [{...A,followup_blocker:'shared_thread'}, {...A,sandbox:''}]) {
    const h = fixture();
    h.bound([run]);
    await h.detail(run);
    assert.equal(h.get('composerInput').disabled, true);
    h.type('do not send');
    await h.panel.submitComposer();
    assert.ok(h.requests.every((r) => r.name !== 'codex_panel_send'));
  }
});

test('push explanation is passive, may exist without a Codex binding, and clears across scopes', () => {
  const h = fixture();
  h.app.ontoolinput({arguments:{conversation_id:'conv-1'}});
  const base = {scope:'current', generated_at:20, active_conversation_id:'', review:{binding:'unbound'}, runs:[]};
  const note = {for_conversation:'conv-1', title:'官方调用前的说明', text:'未核实', observed_at:18};
  h.panel.applySnapshot({...base,push_note:note});
  assert.equal(h.get('pushNote').hidden, false);
  assert.equal(h.get('pushNoteText').textContent, '未核实');
  assert.equal(h.get('composerInput').disabled, true);
  assert.equal(h.requests.length, 0);
  h.app.ontoolinput({arguments:{conversation_id:'conv-2'}});
  assert.equal(h.get('pushNote').hidden, true);
  h.panel.applySnapshot({...base,push_note:note});
  assert.equal(h.get('pushNote').hidden, true);
});
