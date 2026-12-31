// Socket-free DOM and MCP host message checks: node web/tests/goals_inline.cjs
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');
const { descendants, harness, mockLegacyCopy } = require('./dom_harness.cjs');

function mcpHarness(bundle, task, {
  hostContext = {}, hostCapabilities = {}, hostOrigin, dashboardTasks = [task],
  clipboard, language, storage,
  getDashboard = () => ({ view: 'dashboard', tasks: dashboardTasks }),
  getRoles = () => ({ roles: {} }),
  getBrief = () => ({ view: 'brief', task }),
  getDiff = () => ({}),
  rollbackRound = () => ({ ok: true, task }),
  resolveApproval = () => ({ ok: true }),
  recoverTask = () => ({ ok: true }),
  cancelTask = () => ({ ok: true }),
  setUiPreferences = args => ({ ok: true, ui_preferences: { locale: args?.locale } }),
  openSource = () => ({}),
} = {}) {
  const app = harness();
  const { window, document, context, timers, intervals } = app;
  const root = document.getElementById('app-root');
  root.id = 'app-root';
  root.querySelectorAll = selector => {
    if (selector === '[data-dashboard-focus]') return descendants(root).filter(node => node.dataset.dashboardFocus);
    return descendants(root).filter(node => node.dataset.phaseStartedAt);
  };
  root.querySelector = selector => root.querySelectorAll(selector)[0] || null;
  document.getElementById = id => id === root.id ? root : descendants(root).find(node => node.id === id) || null;
  const listenerRegistrations = [];
  document.addEventListener = function (name, listener) {
    listenerRegistrations.push(name);
    window.addEventListener.call(this, name, listener);
  };
  document.querySelector = selector => selector === '.search-input' ? byClass(root, 'search-input')[0] ?? null : null;
  const createElement = document.createElement;
  document.createElement = tag => {
    const element = Object.defineProperty(createElement(tag), 'childElementCount', {
      get() { return this.children.filter(child => child.nodeType === 1).length; },
    });
    element.closest = selector => {
      const selectors = selector.split(',').map(part => part.trim());
      for (let node = element; node; node = node.parent) {
        if (selectors.includes(node.tag) || selectors.includes(`[role='${node.getAttribute('role')}']`) ||
          selectors.some(part => part.startsWith('.') && node.classList.contains(part.slice(1)))) return node;
      }
      return null;
    };
    if (tag === 'input') {
      Object.defineProperty(element, 'isConnected', { get: () => descendants(root).includes(element) });
      element.blur = () => { if (document.activeElement === element) document.activeElement = document.body; };
      element.setSelectionRange = function (start, end, direction) {
        this.selectionStart = start;
        this.selectionEnd = end;
        this.selectionDirection = direction;
      };
    }
    return element;
  };
  const createElementNS = document.createElementNS;
  document.createElementNS = (namespaceURI, tag) => Object.assign(createElementNS(namespaceURI, tag), { namespaceURI });
  Object.assign(window, {
    setTimeout: context.setTimeout, clearTimeout: context.clearTimeout,
    setInterval: context.setInterval, clearInterval: context.clearInterval,
    getComputedStyle: element => ({ visibility: element.style.visibility ?? 'visible' }),
    innerWidth: 540,
    removeEventListener(name) { delete this[name]; },
  });
  document.documentElement.getBoundingClientRect = () => ({ height: 480 });
  const frames = [];
  Object.assign(context, {
    URL, AbortController, TextDecoder, requestAnimationFrame(callback) { frames.push(callback); },
    ResizeObserver: class { observe() {} disconnect() {} },
    navigator: { clipboard, language },
    console: { ...console, debug() {} },
  });
  if (storage) context.localStorage = storage;
  const outgoing = [];
  const attachments = [];
  const messages = [];
  const toolHandlers = {
    list_cli_roles: getRoles,
    app_list_tasks: () => getDashboard(),
    app_get_task_diff: getDiff,
    app_rollback_round: rollbackRound,
    app_resolve_approval: resolveApproval,
    app_retry_task: args => recoverTask('app_retry_task', args),
    app_resume_task: args => recoverTask('app_resume_task', args),
    app_cancel_task: cancelTask,
    app_set_ui_preferences: setUiPreferences,
  };
  // A detached frame drops delayed replies after removeEventListener.
  const receive = message => window.message?.({ source: window.parent, origin: hostOrigin, data: { jsonrpc: '2.0', ...message } });
  const notify = (method, params) => receive({ method: `ui/notifications/${method}`, params });
  window.parent = {
    postMessage({ id, method, params }) {
      if (method === 'ui/initialize') {
        receive({ id, result: {
          protocolVersion: params.protocolVersion, hostInfo: { name: 'Test host', version: '1' },
          hostCapabilities, hostContext,
        } });
      } else if (method === 'tools/call') {
        outgoing.push(params.name);
        const structuredContent = (toolHandlers[params.name] ?? getBrief)(params.arguments);
        Promise.resolve(structuredContent).then(payload =>
          receive({ id, result: { content: [], structuredContent: payload } }));
      } else if (method === 'ui/update-model-context') {
        attachments.push(params.content[0]?.text);
        receive({ id, result: {} });
      } else if (method === 'ui/message') {
        // Record any attempt to send a conversation message from the pane.
        messages.push(params.content[0]?.text);
        receive({ id, result: {} });
      } else if (method === 'com.google.antigravity/toggle-aux-pane') {
        receive({ id, result: openSource(params) });
      }
    },
  };
  bundle.runInContext(context, { displayErrors: false });
  const flush = () => new Promise(resolve => setImmediate(resolve));
  return {
    root, document, window, outgoing, attachments, messages, timers, intervals, flush, listenerRegistrations,
    runFrame: () => frames.splice(0).forEach(callback => callback()),
    input: (args, params) => notify('tool-input', { arguments: args, ...params }),
    partialInput: (args, params) => notify('tool-input-partial', { arguments: args, ...params }),
    result: (structuredContent, params) => notify('tool-result', { content: [], structuredContent, ...params }),
    cancel: params => notify('tool-cancelled', { reason: 'test cancellation', ...params }),
    teardown: () => receive({ id: 23456, method: 'ui/resource-teardown', params: {} }),
    changeHostContext: context => notify('host-context-changed', context),
    button: text => descendants(root).find(node => node.tag === 'button' && node.textContent.trim() === text),
    setHidden(hidden) {
      document.hidden = hidden;
      document.visibilitychange?.();
    },
    async afterFallbackDelay() {
      for (const [id, timer] of timers) {
        if (timer.ms > 150) continue;
        timers.delete(id);
        timer.fn();
      }
      await flush();
    },
  };
}

const html = fs.readFileSync(path.join(__dirname, '../mcp_app.html'), 'utf8');
const bundle = new vm.Script(html.match(/<script>([\s\S]+)<\/script>/)[1], { filename: 'mcp_app.html' });
const { roles } = JSON.parse(fs.readFileSync(path.join(__dirname, '../../agents.json'), 'utf8'));

const byClass = (root, name) => descendants(root).filter(node => node.classList.contains(name));
const activeDiffChip = root => byClass(byClass(root, 'diff-file-chips')[0], 'active')[0];

function assertNoDeliveryControls(root) {
  assert.doesNotMatch(root.textContent, /后台等待|通知主对话/);
  assert.ok(!descendants(root).some(node => node.tag === 'input' && node.type === 'checkbox'));
}

function assertLineIcon(icon) {
  assert.equal(icon.tag, 'svg');
  assert.equal(icon.namespaceURI, 'http://www.w3.org/2000/svg');
  for (const [name, value] of Object.entries({
    viewBox: '0 0 16 16', stroke: 'currentColor', 'stroke-width': '1.6',
    'stroke-linecap': 'round', 'stroke-linejoin': 'round', fill: 'none', 'aria-hidden': 'true',
  })) assert.equal(icon.getAttribute(name), value);
  const [path] = icon.children;
  assert.equal(path.namespaceURI, icon.namespaceURI);
  assert.equal(path.tag, 'path');
  return path.getAttribute('d');
}

function pipelineSteps(root) {
  return Object.fromEntries(byClass(root, 'pipeline-step').map(step => {
    const [detail] = byClass(step, 'pipeline-detail');
    const [status, time] = detail.childNodes;
    assert.equal(status.className, 'pipeline-status');
    if (time) {
      assert.equal(time.className, 'pipeline-time');
      assert.equal(time.tag, 'time');
    }
    assert.equal(detail.childNodes.length, time ? 2 : 1);
    return [byClass(step, 'pipeline-text')[0].firstChild.textContent, {
      detail: status.textContent.replaceAll('\u00a0', ' '),
      ...(time && { time: time.textContent }),
      title: step.title,
      current: step.getAttribute('aria-current'),
    }];
  }));
}

function timedStep(label, detail, timestamp) {
  const exact = new Date(timestamp * 1000).toLocaleTimeString([], {
    hour: '2-digit', minute: '2-digit', second: '2-digit',
  });
  const short = new Date(timestamp * 1000).toTimeString().slice(0, 5);
  return { detail, time: short, title: `${label} · ${detail}（完成于 ${exact}）`, current: undefined };
}

function toggleCheck(row, open) {
  // The in-memory DOM does not perform the browser's native disclosure action.
  row.open = open;
  row.fire('toggle');
}

test('Brief PR tabs precede the content, expose selection, and support keyboard navigation', async () => {
  const subject = 'Show the clean task title';
  const label = `feat(mcp-app): ${subject}`;
  const task = {
    task_id: 'pr-tabs', label, status: 'completed',
    approval: {
      status: 'approved', changed_files: ['src/a.ts'],
      diff_stat: 'src/a.ts | 564 +++---\n 1 file changed, 350 insertions(+), 214 deletions(-)',
    },
    final_message: '执行说明', events_total: 12, events: [{ event_type: 'completed', message: '任务结束' }],
  };
  const app = mcpHarness(bundle, task);
  await app.flush();
  app.result({ view: 'brief', task });
  await app.flush();

  const tabs = () => byClass(app.root, 'pr-tab');
  const panel = () => app.document.getElementById('brief-panel');
  const tab = key => app.document.getElementById('brief-tab-' + key);
  const assertSelected = key => {
    assert.deepEqual(tabs().map(node => [node.getAttribute('aria-selected'), node.tabIndex]),
      tabs().map(node => node === tab(key) ? ['true', 0] : ['false', -1]));
    assert.equal(panel().getAttribute('role'), 'tabpanel');
    assert.equal(panel().getAttribute('aria-labelledby'), tab(key).id);
  };
  const [tablist] = byClass(app.root, 'pr-tabs');
  assert.equal(app.root.children[1], tablist);
  assert.ok(app.root.children[0].classList.contains('brief-header'));
  assert.equal(tablist.getAttribute('role'), 'tablist');
  assert.deepEqual(tabs().map(node => node.textContent.trim()), ['概览', '代码变更 1', '活动轨迹 12']);
  for (const node of tabs()) {
    assert.equal(node.getAttribute('role'), 'tab');
    assert.equal(node.getAttribute('aria-controls'), 'brief-panel');
    assertLineIcon(node.firstChild);
  }
  const [titleRow] = byClass(app.root, 'brief-title-row');
  const [badge, title] = titleRow.children;
  assert.ok(badge.classList.contains('ctype'));
  assert.equal(badge.textContent, 'feat');
  assert.equal(title.tag, 'h1');
  assert.equal(title.textContent, subject);
  assert.equal(title.title, label);
  assertSelected('overview');
  assert.match(panel().textContent, /执行说明.*任务目标/);
  assert.deepEqual(app.outgoing, []);

  tab('diff').fire('click');
  await app.flush();
  assertSelected('diff');
  assert.equal(byClass(panel(), 'brief-overview').length, 0);
  const [stat] = byClass(panel(), 'diff-stat');
  assert.equal(stat.open, false);
  assert.equal(stat.firstChild.textContent.replace(/\s+/g, ' ').trim(), '变更统计 +350 / -214');
  assertLineIcon(stat.firstChild.firstChild);
  toggleCheck(stat, true);
  const [totals] = byClass(stat.firstChild, 'diff-stat-totals');
  assert.equal(byClass(totals, 'stat-add')[0].textContent, '+350');
  assert.equal(byClass(totals, 'stat-del')[0].textContent, '-214');
  assert.equal(byClass(stat, 'diff-stat-path')[0].textContent, 'src/a.ts');
  const [rowValues] = byClass(stat, 'diff-stat-values');
  assert.equal(byClass(rowValues, 'diff-stat-estimate')[0].textContent, '≈');
  assert.equal(byClass(rowValues, 'stat-add')[0].textContent, '+282');
  assert.equal(byClass(rowValues, 'stat-del')[0].textContent, '-282');

  const keypress = tab('diff').fire('keydown', { key: 'ArrowRight' });
  assert.equal(keypress.defaultPrevented, true);
  assertSelected('activity');
  assert.equal(app.document.activeElement, tab('activity'));
  assert.match(panel().textContent, /任务事件流.*任务结束/);
  assert.equal(byClass(panel(), 'diff-stat').length, 0);
  tab('activity').fire('keydown', { key: 'ArrowLeft' });
  assert.equal(byClass(panel(), 'diff-stat')[0].open, true);
  tab('diff').fire('keydown', { key: 'Home' });
  assertSelected('overview');
  assert.deepEqual(app.outgoing, ['app_get_task_diff']);
});

test('Brief Diff totals handle one-sided changes and skip unrecognized or count-free footers', async () => {
  const cases = [
    ['1 file changed, 1 insertion(+)', '+1 / -0'],
    ['2 files changed, 18 deletions(-)', '+0 / -18'],
    ['1 file changed', undefined],
    ['1 file changed, 7 insertions(+)\nUnrecognized footer', undefined],
  ];
  const app = mcpHarness(bundle, {});
  await app.flush();
  for (const [index, [diff_stat, expected]] of cases.entries()) {
    const task = { task_id: `diff-totals-${index}`, status: 'completed', approval: { diff_stat } };
    app.result({ view: 'brief', task });
    await app.flush();
    app.document.getElementById('brief-tab-diff').fire('click');
    await app.flush();
    const [stat] = byClass(app.root, 'diff-stat');
    assert.equal(byClass(stat.firstChild, 'diff-stat-totals')[0]?.textContent.replace(/\s+/g, ' '), expected);
    assert.equal(byClass(stat, 'raw-pre')[0].textContent, diff_stat);
  }
});

test('Brief Diff shows archive warnings only for the affected selection and copies its patch', async () => {
  const changed_files = ['icons.ts', 'large.ts', 'missing.ts'];
  const task = { task_id: 'archive-preview', status: 'completed', approval: { changed_files } };
  const app = mcpHarness(bundle, task, {
    getDiff({ file_path }) {
      const missing = file_path === 'missing.ts';
      const parsedFiles = file_path ? [file_path] : changed_files.slice(0, 2);
      return {
        archive_status: file_path === 'large.ts' ? 'partial' : missing ? 'missing' : 'complete',
        diff: missing ? '' : `patch:${file_path ?? 'all'}\n-old\n+new`,
        truncated: !file_path || file_path === 'large.ts',
        parsed_diff: { files: missing ? [] : parsedFiles.map(path => ({ path, status: 'modified', hunks: [] })) },
      };
    },
  });
  const steps = mockLegacyCopy(app.document);
  await app.flush();
  app.result({ view: 'brief', task });
  await app.flush();
  app.document.getElementById('brief-tab-diff').fire('click');
  await app.flush();
  assert.doesNotMatch(app.root.textContent, /已截断|可能不完整/);
  const copy = app.button('复制 Diff');
  copy.fire('click');
  await app.flush();
  const [command, textarea] = steps.at(-1);
  assert.equal(command, 'copy');
  assert.equal(textarea.value, 'patch:icons.ts\n-old\n+new');
  assert.equal(copy.textContent, '已复制');
  assert.equal(app.document.activeElement, copy);

  app.document.execCommand = () => false;
  copy.fire('click');
  await app.flush();
  assert.equal(copy.textContent, '复制受限');

  app.button('large.ts').fire('click');
  await app.flush();
  assert.match(app.root.textContent, /此文件 Diff 可能不完整/);
  app.button('missing.ts').fire('click');
  await app.flush();
  assert.match(app.root.textContent, /归档中未保留此文件的 Diff/);
  assert.equal(app.button('复制 Diff').disabled, true);
  app.button('全部').fire('click');
  await app.flush();
  assert.match(app.root.textContent, /已截断显示。可在上方切换文件/);
});

test('Brief Diff keeps same-path patches scoped to the selected round and rejects unscoped responses', async () => {
  const task = { task_id: 'round-diff', status: 'completed', rework_count: 1,
    approval: { changed_files: ['shared.ts', 'current.ts'] }, rounds: [
      { round: 1, changed_files: ['shared.ts', 'old-only.ts'], diff_stat: 'shared.ts | 1 +' },
      { round: 2, changed_files: ['shared.ts', 'current.ts'], diff_stat: 'shared.ts | 2 ++' },
    ] };
  const requests = [];
  const app = mcpHarness(bundle, task, {
    getDiff({ file_path, round }) {
      requests.push([file_path, round]);
      const content = round === 1 && file_path === 'shared.ts' ? 'from round one' : 'from round two';
      return {
        ...(round === 1 && file_path === 'shared.ts' ? { round } : {}),
        diff: content,
        parsed_diff: { files: [{ path: file_path, status: 'modified', hunks: [{ lines: [
          { type: 'add', old_line: null, new_line: 1, content },
        ] }] }] },
      };
    },
  });
  await app.flush();
  app.result({ view: 'brief', task });
  await app.flush();
  const tab = key => app.document.getElementById(`brief-tab-${key}`);
  tab('diff').fire('click');
  await app.flush();
  assert.match(app.root.textContent, /R2 · 代码变更.*from round two/);

  tab('overview').fire('click');
  app.button('R1').fire('click');
  tab('diff').fire('click');
  await app.flush();
  assert.match(app.root.textContent, /R1 · 代码变更.*from round one/);
  assert.doesNotMatch(app.root.textContent, /current\.ts|from round two/);

  app.button('old-only.ts').fire('click');
  await app.flush();
  assert.match(app.root.textContent, /未能读取 R1 的 Diff 快照/);
  assert.doesNotMatch(app.root.textContent, /from round two/);
  assert.equal(app.button('复制 Diff').disabled, true);

  tab('overview').fire('click');
  app.button('R2 · 当前').fire('click');
  tab('diff').fire('click');
  await app.flush();
  assert.match(app.root.textContent, /R2 · 代码变更.*from round two/);
  assert.deepEqual(requests, [['shared.ts', undefined], ['shared.ts', 1], ['old-only.ts', 1], ['shared.ts', undefined]]);
});

test('Brief historical round Diff preserves transient errors with retry while handling missing snapshots cleanly', async () => {
  const task = {
    task_id: 'round-diff-err', status: 'completed', rework_count: 1,
    rounds: [
      { round: 1, changed_files: ['a.ts', 'b.ts'], snapshot: ['0'.repeat(40), '1'.repeat(40)] },
      { round: 2, changed_files: ['a.ts'], snapshot: ['0'.repeat(40), '2'.repeat(40)] },
    ],
    approval: { approval_id: 'a-2', status: 'approved', is_pending: false, changed_files: ['a.ts'] },
  };
  let calls = 0;
  const app = mcpHarness(bundle, task, {
    getDiff({ file_path, round }) {
      calls += 1;
      if (round === 1 && file_path === 'a.ts' && calls === 1) return { error: 'daemon timeout' };
      if (round === 1 && file_path === 'b.ts') return { error: 'Round 1 has no recorded snapshot' };
      return {
        round, diff: '+ok',
        parsed_diff: { files: [{ path: file_path, status: 'modified', hunks: [{ lines: [{ type: 'add', old_line: null, new_line: 1, content: 'ok' }] }] }] },
      };
    },
  });
  await app.flush();
  app.result({ view: 'brief', task });
  await app.flush();
  app.button('R1').fire('click');
  app.document.getElementById('brief-tab-diff').fire('click');
  await app.flush();
  assert.match(app.root.textContent, /加载 Diff 失败：daemon timeout/);
  app.button('重试').fire('click');
  await app.flush();
  assert.match(app.root.textContent, /ok/);
  app.button('b.ts').fire('click');
  await app.flush();
  assert.match(app.root.textContent, /未能读取 R1 的 Diff 快照/);
});

test('Brief Diff stat preserves commit notes and selects the matching text, binary, or renamed file', async () => {
  const notes = 'Commits on branch (2):\n123abcd change text\n234bcde rename the file';
  const files = ['src/main.ts', 'assets/icon.bin', 'src/old.ts', 'src/new.ts', 'src/文件.ts', 'very/long/path/other.ts'];
  const task = {
    task_id: 'pr-diff-stats', status: 'completed', approval: {
      changed_files: files,
      diff_stat: [
        notes, '',
        'src/main.ts | 107 +++++++---',
        'assets/icon.bin | Bin 2 -> 7 bytes',
        'src/{old => new}.ts | 0',
        String.raw`"src/\346\226\207\344\273\266.ts" | 1 +`,
        '.../path/other.ts | 2 --',
        '5 files changed, 71 insertions(+), 39 deletions(-)',
      ].join('\n'),
    },
  };
  const requested = [];
  const app = mcpHarness(bundle, task, {
    getDiff({ file_path }) {
      requested.push(file_path);
      return { parsed_diff: { files: [{ path: file_path, status: 'modified', hunks: [] }] } };
    },
  });
  await app.flush();
  app.result({ view: 'brief', task });
  await app.flush();
  const overviewStats = byClass(app.root, 'brief-file-row').map(row => byClass(row, 'brief-file-stat')[0]);
  const [mixed, binaryStat, missing, renamedStat, addedStat, deletedStat] = overviewStats;
  const counts = stat => ['stat-add', 'stat-del'].map(name => byClass(stat, name)[0].textContent);
  assert.match(byClass(app.root, 'brief-file-list')[0].getAttribute('style'), /--diff-stat-number-width: 4ch/);
  assert.deepEqual(counts(mixed), ['+75', '-32']);
  assert.equal(mixed.firstChild.textContent, '≈');
  assert.match(mixed.title, /107 行变动/);
  const [microBar] = byClass(mixed, 'diff-stat-bar');
  assert.equal(microBar.getAttribute('aria-hidden'), 'true');
  assert.deepEqual(microBar.children.map(segment => [segment.className, segment.style.flexGrow]),
    [['diff-stat-add', '7'], ['diff-stat-del', '3']]);
  assert.equal(mixed.parent.children.at(-2), mixed);
  assert.ok(mixed.parent.children.at(-1).classList.contains('brief-file-open'));
  assert.equal(binaryStat.textContent, 'Bin');
  assert.ok(binaryStat.classList.contains('is-plain'));
  assert.equal(binaryStat.title, 'Bin 2 -> 7 bytes');
  assert.equal(missing, undefined);
  assert.equal(renamedStat.textContent, '0');
  assert.ok(renamedStat.classList.contains('is-plain'));
  assert.deepEqual(counts(addedStat), ['+1', '-0']);
  assert.deepEqual(counts(deletedStat), ['+0', '-2']);
  for (const stat of [binaryStat, renamedStat]) assert.equal(byClass(stat, 'diff-stat-bar').length, 0);
  assert.deepEqual(requested, []);
  app.document.getElementById('brief-tab-diff').fire('click');
  await app.flush();

  const stat = () => byClass(app.root, 'diff-stat')[0];
  assert.equal(byClass(stat(), 'raw-pre')[0].textContent, notes);
  const rows = () => byClass(stat(), 'diff-stat-row');
  const [text, binary, rename, quoted, shortened] = rows();
  assert.deepEqual(rows().map(row => row.tag), Array(5).fill('button'));
  assert.match(byClass(stat(), 'diff-stat-list')[0].getAttribute('style'), /--diff-stat-number-width: 4ch/);
  assert.equal(byClass(text, 'diff-stat-estimate')[0].textContent, '≈');
  assert.match(byClass(text, 'diff-stat-values')[0].title, /107 行变动/);
  assert.deepEqual([text, quoted, shortened].map(counts), [['+75', '-32'], ['+1', '-0'], ['+0', '-2']]);
  assert.deepEqual([binary, rename].map(row => byClass(row, 'diff-stat-count')[0].textContent), ['Bin 2 -> 7 bytes', '0']);
  const [bar] = byClass(text, 'diff-stat-bar');
  assert.deepEqual(bar.children.map(segment => [segment.className, segment.style.flexGrow]),
    [['diff-stat-add', '7'], ['diff-stat-del', '3']]);
  for (const row of [binary, rename]) assert.equal(byClass(row, 'diff-stat-bar').length, 0);
  assert.equal(byClass(quoted, 'diff-stat-del').length, 0);
  assert.equal(byClass(shortened, 'diff-stat-add').length, 0);

  toggleCheck(stat(), true);
  for (const [index, file] of [files[1], files[3], files[4], files[5]].entries()) {
    const row = rows()[index + 1];
    row.focus();
    row.fire('click');
    await app.flush();
    assert.equal(stat().open, true);
    assert.equal(app.document.activeElement, rows()[index + 1]);
    assert.equal(activeDiffChip(app.root).title, file);
    assert.equal(byClass(app.root, 'diff-file-path')[0].textContent, file);
    const [totals] = byClass(stat().firstChild, 'diff-stat-totals');
    assert.equal(byClass(totals, 'stat-add')[0].textContent, '+71');
    assert.equal(byClass(totals, 'stat-del')[0].textContent, '-39');
  }
  assert.deepEqual(requested, [files[0], files[1], files[3], files[4], files[5]]);
});

test('Brief CSS uses a vertical stepper, shared refresh sizing, and a wrapping approval toolbar', () => {
  const css = html.match(/<style>([\s\S]+?)<\/style>/)[1];
  assert.match(css, /\.pipeline\s*\{[^}]*display: grid;[^}]*grid-auto-flow: column;[^}]*overflow-x: auto;/);
  assert.match(css, /\.pipeline-step:not\(:last-child\)::after\s*\{[^}]*top: 11px;[^}]*height: 1\.5px;/);
  assert.match(css, /:is\(\.step-current, \.step-idle\) \.pipeline-icon::before\s*\{[^}]*border-radius: 50%;/);
  assert.match(css, /\.step-current \.pipeline-icon::before\s*\{[^}]*background: currentColor;/);
  assert.match(css, /\.pipeline-detail\s*\{[^}]*display: grid;[^}]*justify-items: center;/);
  assert.match(css, /\.dashboard-action\s*\{[^}]*min-height: 32px;/);
  assert.match(css, /\.dashboard-action\.refresh-action\s*\{[^}]*width: 32px;[^}]*height: 32px;/);
  assert.match(css, /\.dashboard-action\.brief-back-btn\s*\{[^}]*min-height: 32px;/);
  assert.match(css, /\.pr-tabs\s*\{[^}]*position: sticky;[^}]*top: 0;[^}]*background: var\(--canvas\);/);
  assert.match(css, /\.pr-tab\[aria-selected="true"\]\s*\{[^}]*border-bottom-color: var\(--text\);/);
  assert.match(css, /\.pr-tab \.count-badge\s*\{[^}]*border: 0;[^}]*background: var\(--tertiary\);/);
  assert.match(css, /\.row-between[^{}]*\{[^}]*flex-wrap: wrap;/);
  assert.doesNotMatch(css, /\.decision-actions\s*\{[^}]*border-top:/);
  assert.match(css, /\.rework-drawer\s*\{[^}]*border-top: 1px solid var\(--hairline\);[^}]*background: transparent;/);
  assert.doesNotMatch(css, /\.diff-stat\[open\][^{]*\.diff-stat-totals\s*\{/);
  assert.match(css, /\.diff-table\.diff-split\s*\{[^}]*table-layout: fixed;[^}]*width: 100%;/);
  assert.match(css, /\.diff-split \.diff-ln-col\s*\{\s*width: 42px;/);
  assert.match(css, /\.diff-split :is\(\.diff-code, \.diff-hunk-row td\)\s*\{\s*white-space: pre-wrap;/);
  assert.match(css, /\.diff-split td\s*\{\s*overflow-wrap: anywhere;/);
  assert.match(css, /\.diff-mode-tabs\s*\{[^}]*padding: 2px;[^}]*border-radius: 8px;[^}]*background: var\(--panel\);/);
  assert.match(css, /\.is-clamped::after\s*\{[^}]*linear-gradient\(transparent, var\(--surface\)\);[^}]*pointer-events: none;/);
  assert.match(css, /\.step-current \.pipeline-icon\s*\{\s*animation: pipeline-halo[^}]+infinite;/);
  const reducedMotion = css.split('@media (prefers-reduced-motion: reduce)').at(-1);
  assert.match(reducedMotion, /\.step-current \.pipeline-icon\s*\{\s*animation: none;/);
  assert.match(reducedMotion, /\.approval-stamp\.is-stamping,[^{]*\{\s*animation: none;/);
  assert.doesNotMatch(css, /font(?:-size)?:[^;]*\b11\.5px/);
});

test('Brief CSS layers the 90x90 approval stamp over the full-width title with theme-aware ink', () => {
  const css = html.match(/<style>([\s\S]+?)<\/style>/)[1];
  assert.match(css, /^\.brief-header \.title-wrap\.has-approval-stamp\s*\{\s*position: relative;\s*\}/m);
  assert.doesNotMatch(css, /\.brief-header \.title-wrap[^{}]*\{[^}]*\b(?:padding-inline-end|min-height):/);

  const stamp = css.match(/^\.approval-stamp\s*\{([^}]+)\}/m)[1];
  assert.match(stamp, /position: absolute;[^}]*z-index: 2;[^}]*inset-inline-end: calc\(10% \+ 18px\);[^}]*top: 44%;/);
  assert.match(stamp, /transform: translateY\(-50%\) rotate\(-14deg\);/);
  assert.match(stamp, /pointer-events: none;[^}]*user-select: none;/);
  assert.match(stamp, /--stamp-opacity: 0\.72;[^}]*opacity: var\(--stamp-opacity\);[^}]*mix-blend-mode: multiply;/);
  assert.match(css, /\.approval-stamp svg\s*\{\s*display: block;\s*width: 90px;\s*height: 90px;\s*\}/);
  assert.match(css, /:root\[data-theme="dark"\] \.approval-stamp\s*\{\s*--stamp-opacity: 0\.74;\s*mix-blend-mode: normal;/);
  assert.match(css, /@media \(prefers-color-scheme: dark\)\s*\{\s*:root:not\(\[data-theme\]\) \.approval-stamp\s*\{\s*--stamp-opacity: 0\.74;\s*mix-blend-mode: normal;/);
  assert.match(css, /@media \(width <= 540px\)\s*\{\s*\.approval-stamp\s*\{\s*inset-inline-end: calc\(10% \+ 6px\);\s*\}\s*\.approval-stamp svg\s*\{\s*width: 74px;\s*height: 74px;/);
  assert.match(css, /\.title-wrap:has\(\.approval-stamp\.is-stamping\)\s*\{\s*overflow-x: clip;\s*overflow-y: visible;/);
  assert.match(css, /\.approval-stamp\.is-stamping\s*\{\s*animation: approval-stamp-slam 380ms/);
  assert.match(css, /@keyframes approval-stamp-slam\s*\{[^]*?\bto\s*\{\s*transform: translateY\(-50%\) scale\(1\) rotate\(-14deg\);\s*opacity: var\(--stamp-opacity\);/);
  assert.match(css, /\.diff-stat-values\.is-plain\s*\{\s*display: inline-flex;\s*\}/);
});

test('Brief changed-file rows open the matching lazy Diff, while the source buttons open the IDE', async () => {
  const files = ['src/main.ts', 'src/with spaces.ts'];
  const longLine = `  ${'x'.repeat(4000)}`;
  const task = {
    task_id: 'pr-files', status: 'completed', approval: { status: 'approved', changed_files: files },
    cli_spec: { repo_root: '/workspace/project' },
  };
  const requested = [];
  const opened = [];
  const app = mcpHarness(bundle, task, {
    hostCapabilities: { updateModelContext: {} },
    openSource(params) { opened.push(params); return {}; },
    getDiff(args) {
      requested.push(args.file_path);
      return {
        changed_files: files,
        parsed_diff: { files: [{
          path: args.file_path, status: 'modified', additions: 1, deletions: 1, hunks: [{
            header: '@@ -1 +1 @@',
            lines: [
              { type: 'del', old_line: 1, content: longLine },
              { type: 'add', new_line: 1, content: 'new' },
            ],
          }],
        }] },
      };
    },
  });
  await app.flush();
  app.result({ view: 'brief', task });
  await app.flush();

  const [titleRow] = byClass(app.root, 'brief-title-row');
  assert.equal(titleRow.children.length, 1);
  assert.equal(titleRow.firstChild.textContent, task.task_id);
  const [filesList] = byClass(app.root, 'brief-file-list');
  const [sectionTitle] = byClass(filesList.parent, 'brief-section-title');
  assert.equal(sectionTitle.textContent, '变更文件 · 2');
  assert.equal(sectionTitle.childElementCount, 0);
  const rows = () => byClass(app.root, 'brief-file-row');
  assert.equal(rows().length, 2);
  const [, second] = rows();
  const [fileLink, openButton] = second.children;
  assert.equal(fileLink.textContent.trim(), files[1]);
  assertLineIcon(fileLink.firstChild);
  const sourceIcon = assertLineIcon(openButton.firstChild);
  assert.match(openButton.getAttribute('aria-label'), /打开源码/);
  fireBubblingEvent(openButton.firstChild.firstChild, 'click');
  await app.flush();
  const tab = key => app.document.getElementById('brief-tab-' + key);
  assert.equal(tab('overview').getAttribute('aria-selected'), 'true');
  assert.deepEqual(opened.map(({ uri }) => uri), ['file:///workspace/project/src/with%20spaces.ts']);
  assert.deepEqual(requested, []);
  assert.match(byClass(app.root, 'toast-banner')[0].textContent, /已在侧边栏打开/);

  rows()[1].fire('click');
  await app.flush();
  assert.equal(tab('diff').getAttribute('aria-selected'), 'true');
  assert.equal(activeDiffChip(app.root).title, files[1]);
  assert.deepEqual(requested, [files[1]]);
  assert.equal(byClass(app.root, 'diff-stat').length, 0);
  assert.equal(byClass(app.root, 'diff-file-path')[0].textContent, files[1]);
  assert.equal(byClass(app.root, 'diff-line').length, 2);
  assert.equal(assertLineIcon(app.button('打开源码').firstChild), sourceIcon);
  app.button('打开源码').fire('click');
  await app.flush();
  assert.equal(opened.at(-1).uri, 'file:///workspace/project/src/with%20spaces.ts');
  assert.equal(tab('diff').getAttribute('aria-selected'), 'true');
  app.button('附带到对话').fire('click');
  await app.flush();
  assert.match(app.attachments[0], /Diff Context.*file=src\/with spaces\.ts/);
  const modeTabs = () => byClass(app.root, 'diff-mode-tabs')[0];
  const modeState = () => modeTabs().children.map(button => [button.textContent, button.getAttribute('aria-pressed')]);
  assert.equal(modeTabs().getAttribute('role'), 'group');
  assert.equal(modeTabs().getAttribute('aria-label'), '切换代码视图');
  const unified = [['单栏', 'true'], ['双栏', 'false']];
  const split = [['单栏', 'false'], ['双栏', 'true']];
  assert.deepEqual(modeState(), unified);
  app.button('双栏').focus();
  app.button('双栏').fire('click');
  assert.deepEqual(modeState(), split);
  assert.equal(app.document.activeElement, app.button('双栏'));
  const [table] = byClass(app.root, 'diff-split');
  const [columns, body] = table.children;
  assert.equal(columns.tag, 'colgroup');
  assert.deepEqual(columns.children.map(col => [col.tag, col.className]),
    [['col', 'diff-ln-col'], ['col', ''], ['col', 'diff-ln-col'], ['col', '']]);
  assert.equal(body.firstChild.firstChild.colSpan, 4);
  const [, leftCode, rightNumber, rightCode] = body.children[1].children;
  assert.equal(leftCode.children[1].textContent, longLine);
  assert.ok(rightNumber.classList.contains('split-div'));
  assert.equal(rightCode.children[1].textContent, 'new');
  assert.equal(byClass(app.root, 'split-add').length, 2);
  app.button('单栏').fire('click');
  assert.deepEqual(modeState(), unified);
  assert.equal(byClass(app.root, 'diff-split').length, 0);
  assert.deepEqual(requested, [files[1]]);
  const [refresh] = byClass(app.root, 'diff-refresh');
  assertLineIcon(refresh.firstChild);
  refresh.fire('click');
  await app.flush();
  assert.deepEqual(requested, [files[1], files[1]]);

  tab('overview').fire('click');
  rows()[0].firstChild.fire('click');
  await app.flush();
  assert.equal(activeDiffChip(app.root).title, files[0]);
  assert.equal(byClass(app.root, 'diff-file-path')[0].textContent, files[0]);
  assert.deepEqual(requested, [files[1], files[1], files[0]]);
});

test('Unified and Split Diff mark only changed text in adjacent line pairs', async () => {
  const path = 'src/words.ts';
  const task = { task_id: 'pr-diff-words', status: 'completed', approval: { changed_files: [path] } };
  const lines = [
    { type: 'del', content: '  const sample = "<old>";' },
    { type: 'del', content: '  const icon = "🚀";' },
    { type: 'del', content: '  const extra = "gone";' },
    { type: 'add', content: '  const sample = "&new;";' },
    { type: 'add', content: '  const icon = "🛠";' },
    { type: 'context', content: '  // a context line' },
    { type: 'del', content: '    first' },
    { type: 'add', content: '    second' },
    { type: 'context', content: '  // another context line' },
    { type: 'del', content: `const previous = "${'x'.repeat(801)}";` },
    { type: 'add', content: `const current = "${'x'.repeat(801)}";` },
    { type: 'context', content: '  // end of the block' },
    { type: 'add', content: '  const standalone = true;' },
  ];
  const app = mcpHarness(bundle, task, {
    getDiff: () => ({ parsed_diff: { files: [{ path, status: 'modified', hunks: [{ lines }] }] } }),
  });
  await app.flush();
  app.result({ view: 'brief', task });
  await app.flush();
  app.document.getElementById('brief-tab-diff').fire('click');
  await app.flush();

  for (const mode of ['单栏', '双栏']) {
    app.button(mode).fire('click');
    const removed = byClass(app.root, 'diff-word-del');
    const inserted = byClass(app.root, 'diff-word-add');
    assert.deepEqual(removed.map(mark => [mark.tag, mark.textContent]), [['mark', '<old>'], ['mark', '🚀']]);
    assert.deepEqual(inserted.map(mark => [mark.tag, mark.textContent]), [['mark', '&new;'], ['mark', '🛠']]);
    for (const mark of [...removed, ...inserted]) {
      const code = mark.parent.children.filter(node => !node.classList.contains('diff-marker'));
      assert.deepEqual(code.map(node => node.tag), ['#text', 'mark', '#text']);
      assert.ok(lines.some(line => line.content === code.map(node => node.textContent).join('')));
    }
  }
  assert.deepEqual(app.outgoing, ['app_get_task_diff']);
});

test('Diff uses chips for two to eight files and a select for nine or more', async () => {
  for (const count of [0, 1, 2, 8, 9]) {
    const files = Array.from({ length: count }, (_, index) => `src/file-${index}.ts`);
    const task = { task_id: `pr-diff-picker-${count}`, status: 'completed', approval: { changed_files: files } };
    const requested = [];
    const app = mcpHarness(bundle, task, { getDiff: ({ file_path }) => { requested.push(file_path); return {}; } });
    await app.flush();
    app.result({ view: 'brief', task });
    await app.flush();
    app.document.getElementById('brief-tab-diff').fire('click');
    await app.flush();
    const [toolbar] = byClass(app.root, 'diff-toolbar');
    const selects = descendants(toolbar).filter(node => node.tag === 'select');
    assert.equal(selects.length, count > 8 ? 1 : 0);
    const [chips] = byClass(toolbar, 'diff-file-chips');
    assert.equal(Boolean(chips), count >= 2 && count <= 8);
    assert.equal(byClass(app.root, 'diff-file-chips').length, Number(Boolean(chips)));
    assert.equal(byClass(toolbar, 'diff-single-path')[0]?.textContent, count === 1 ? files[0] : undefined);
    assert.deepEqual(requested, [files[0]]);

    if (chips) {
      assert.equal(toolbar.firstChild, chips);
      assert.equal(toolbar.children[1].className, 'diff-toolbar-group');
      assert.equal(chips.children.length, count + 1);
      assert.equal(activeDiffChip(app.root).title, files[0]);
      chips.children.at(-1).fire('click');
      await app.flush();
      assert.equal(activeDiffChip(app.root).title, files.at(-1));
      byClass(app.root, 'diff-file-chips')[0].firstChild.fire('click');
      await app.flush();
      assert.deepEqual(requested, [files[0], files.at(-1), undefined]);
    }
    if (selects.length) {
      const [select] = selects;
      assert.deepEqual(select.children.map(option => option.value), ['', ...files]);
      assert.equal(select.value, files[0]);
      select.value = files.at(-1);
      select.fire('change');
      await app.flush();
      assert.equal(byClass(app.root, 'select-input')[0].value, files.at(-1));
      assert.deepEqual(requested, [files[0], files.at(-1)]);
    }
  }
});

test('A late Diff error stays with its file after switching to a different file', async () => {
  const files = ['first.ts', 'second.ts'];
  const task = { task_id: 'pr-diff-race', status: 'completed', approval: { status: 'approved', changed_files: files } };
  let finishFirst;
  const firstLoad = new Promise(resolve => { finishFirst = resolve; });
  const requested = [];
  const app = mcpHarness(bundle, task, {
    getDiff({ file_path }) {
      requested.push(file_path);
      if (requested.length === 1) return firstLoad;
      return { parsed_diff: { files: [{ path: file_path, status: 'modified', hunks: [] }] } };
    },
  });
  await app.flush();
  app.result({ view: 'brief', task });
  await app.flush();
  app.document.getElementById('brief-tab-diff').fire('click');
  await app.flush();
  assert.match(app.root.textContent, /正在加载代码变更/);
  app.button(files[1]).fire('click');
  await app.flush();
  assert.equal(byClass(app.root, 'diff-file-path')[0].textContent, files[1]);

  finishFirst({ error: '读取失败' });
  await app.flush();
  assert.equal(byClass(app.root, 'diff-file-path')[0].textContent, files[1]);
  assert.doesNotMatch(app.root.textContent, /读取失败/);
  app.button(files[0]).fire('click');
  assert.match(app.root.textContent, /加载 Diff 失败：读取失败/);
  app.button('重试').fire('click');
  await app.flush();
  assert.deepEqual(requested, [files[0], files[1], files[0]]);
  assert.equal(byClass(app.root, 'diff-file-path')[0].textContent, files[0]);
});

test('Brief renders one circular approval stamp in the header for each resolved verdict', async () => {
  const resolvedAt = new Date(2026, 10, 27, 16, 4, 5).getTime() / 1000;
  const roundFinishedAt = new Date(2026, 10, 26, 15, 3, 4).getTime() / 1000;
  const finishedAt = new Date(2026, 10, 25, 14, 2, 3).getTime() / 1000;
  const cases = [
    ['approved', '已批准', 'APPROVED', 'ok', { resolved_at: resolvedAt }, '2026-11-27 16:04:05'],
    ['approved', '自动批准', 'AUTO PASS', 'ok', { resolved_at: null }, '2026-11-26 15:03:04',
      { rounds: [{ round: 1, finished_at: roundFinishedAt, ai_review: { decision: 'auto_approved' } }] }],
    ['approved', '自动批准', 'AUTO PASS', 'ok', {}, '2026-11-25 14:02:03',
      { ai_review: { decision: 'auto_approved' }, rounds: [{ round: 1 }] }],
    ['continued', '已放行', 'CONTINUED', 'ok', {}, '2026-11-25 14:02:03'],
    ['rework', '已转返工', 'REWORK', 'warn', {}, '2026-11-25 14:02:03'],
    ['rejected', '已拒绝', 'REJECTED', 'danger', {}, '2026-11-25 14:02:03'],
    ['expired', '已过期', 'EXPIRED', 'muted', {}, '2026-11-25 14:02:03'],
    ['pending', '已过期', 'EXPIRED', 'muted', {}, '2026-11-25 14:02:03'],
    ['escalated', '转人工审批', 'ESCALATED', 'muted', {}, '', { finished_at: null }],
    ['future_verdict', 'future_verdict', 'FUTURE_VER', 'muted', { resolved_at: 1e20 }, ''],
  ];
  const base = { task_id: 'stamp-task', status: 'completed', finished_at: finishedAt };
  const app = mcpHarness(bundle, base);
  await app.flush();
  for (const [status, label, subtitle, tone, fields, fullTime, taskFields] of cases) {
    const approval = { approval_id: 'stamp', status, is_pending: false, resolution_source: 'mcp_app_ui', ...fields };
    app.result({ view: 'brief', task: { ...base, ...taskFields, approval } });
    await app.flush();
    const stamps = byClass(app.root, 'approval-stamp');
    assert.equal(stamps.length, 1);
    const [stamp] = stamps;
    assert.ok(stamp.parent.classList.contains('title-wrap'));
    assert.ok(stamp.parent.classList.contains('has-approval-stamp'));
    assert.ok(stamp.parent.parent.classList.contains('brief-header'));
    assert.ok(stamp.classList.contains(`tone-${tone}`));
    assert.equal(stamp.classList.contains('is-stamping'), false);
    assert.equal(stamp.getAttribute('role'), 'img');
    assert.equal(stamp.getAttribute('aria-label'), `审批结论：${label}`);
    const tooltip = [`审批结论：${label}`, fullTime, 'mcp_app_ui'].filter(Boolean).join(' · ');
    assert.equal(stamp.title, tooltip);
    const [meta] = byClass(stamp.parent, 'brief-meta');
    assert.equal(byClass(meta, 'status-pill')[0].title, tooltip);
    assert.doesNotMatch(app.root.textContent, /来源[:：]|mcp_app_ui/);
    assert.equal(byClass(app.root, 'approval-resolved-strip').length, 0);
    assert.ok(app.document.getElementById('brief-panel').firstChild.classList.contains('brief-overview'));

    const [svg] = stamp.children;
    assert.equal(svg.tag, 'svg');
    assert.ok(descendants(svg).every(node => node.namespaceURI === 'http://www.w3.org/2000/svg'));
    assert.deepEqual(['viewBox', 'width', 'height'].map(name => svg.getAttribute(name)), ['0 0 88 88', '90', '90']);
    const [defs, ink] = svg.children;
    const [filter] = defs.children;
    assert.equal(filter.getAttribute('id'), 'approval-stamp-ink');
    assert.equal(ink.getAttribute('filter'), 'url(#approval-stamp-ink)');
    assert.deepEqual(filter.children.map(node => node.tag), ['feTurbulence', 'feDisplacementMap']);
    assert.equal(filter.children[1].getAttribute('scale'), '0.85');
    const [rings, text] = ink.children;
    assert.deepEqual(rings.children.map(node => node.tag), ['circle', 'circle', 'path']);
    assert.deepEqual(rings.children.slice(0, 2).map(ring => ring.getAttribute('r')), ['40', '35.5']);
    assert.equal(rings.children[1].getAttribute('stroke-dasharray'), '2.2 2.2');
    assert.equal(rings.children[2].getAttribute('d'), 'M12 33h64M12 55h64');
    assert.deepEqual(text.children.map(node => [node.getAttribute('y'), node.textContent]), [
      ['25.5', subtitle], ['49', label], ['67.5', fullTime.slice(-14, -3) || '★ ★ ★'],
    ]);
  }
});

test('Brief keeps the approval stamp visible across tabs and in inline mode', async () => {
  const approval = { approval_id: 'stamp-tabs', status: 'approved', is_pending: false };
  const task = { task_id: 'stamp-tabs', status: 'completed', approval };
  const app = mcpHarness(bundle, task);
  const assertHeaderStamp = () => {
    const [header] = byClass(app.root, 'brief-header');
    const [stamp] = byClass(header, 'approval-stamp');
    assert.equal(stamp.getAttribute('aria-label'), '审批结论：已批准');
    assert.equal(stamp.title, '审批结论：已批准');
    const [meta] = byClass(header, 'brief-meta');
    assert.equal(byClass(meta, 'status-pill')[0].title, stamp.title);
    assert.equal(byClass(app.root, 'approval-stamp').length, 1);
    assert.equal(byClass(app.root, 'approval-resolved-strip').length, 0);
  };
  await app.flush();
  app.result({ view: 'inline', task });
  await app.flush();
  assert.equal(byClass(app.root, 'pr-tabs').length, 0);
  assertHeaderStamp();
  app.button('展开完整简报').fire('click');
  for (const tab of ['diff', 'activity', 'overview']) {
    app.document.getElementById(`brief-tab-${tab}`).fire('click');
    await app.flush();
    assert.equal(app.document.getElementById(`brief-tab-${tab}`).getAttribute('aria-selected'), 'true');
    assertHeaderStamp();
  }
});

test('Brief keeps the live stream above running and queued overviews and moves finished activity into its tab', async () => {
  const timestamp = new Date(2026, 10, 27, 16, 4, 5).getTime() / 1000;
  const midnight = new Date(2026, 10, 28, 0, 1, 2).getTime() / 1000;
  const task = {
    task_id: 'pr-activity', worktree_branch: 'task/activity',
    cli_spec: { repo_root: '/repo', allowed_paths: ['src/', 'lib/<entry>'], forbidden_paths: ['assets/'] },
    steering_messages: [{ seq: 1, instruction: '补充说明' }],
    live_activity: { recent: [{ kind: 'read', source: 'coder', seq: 1, summary: '检查源码', ts: timestamp }] },
    events: [
      { event_type: 'queued', message: '已入队', timestamp },
      { event_type: 'cli_event', message: 'CLI event #1', timestamp: midnight },
    ],
  };
  const app = mcpHarness(bundle, task);
  await app.flush();
  for (const status of ['running', 'queued', 'completed', 'waiting_for_approval']) {
    const live = status === 'running' || status === 'queued';
    const pending = status === 'waiting_for_approval';
    const approval = live ? undefined : {
      approval_id: 'approval-pr', is_pending: pending, status: pending ? 'pending' : 'approved',
      resolution_source: 'mcp_app_ui', escalation_reason: '需人工核对',
    };
    const live_activity = { ...task.live_activity, current_action: live ? '正在检查文件' : '检查源码' };
    app.result({ view: 'brief', task: { ...task, status, approval, live_activity } });
    await app.flush();
    const panel = app.document.getElementById('brief-panel');
    assert.equal(byClass(panel, 'live-activity').length, Number(live));
    assert.equal(panel.classList.contains('brief-activity-tab'), false);
    if (live) assert.equal(panel.firstChild.className, 'card live-activity');
    if (pending) {
      assert.equal(byClass(panel.firstChild, 'status-pill')[0].title, 'mcp_app_ui');
      assert.ok(panel.firstChild.classList.contains('is-pending'));
    }
    assert.equal(byClass(app.root, 'approval-stamp').length, status === 'completed' ? 1 : 0);
    if (status === 'completed') {
      assert.ok(panel.firstChild.classList.contains('approval-resolved-strip'));
      assert.equal(panel.firstChild.textContent, '转人工原因：需人工核对');
    } else {
      const [meta] = byClass(app.root, 'brief-meta');
      assert.equal(byClass(meta, 'status-pill')[0].title ?? '', '');
    }
    assert.doesNotMatch(panel.firstChild.textContent, /来源:|mcp_app_ui/);
    assert.equal(byClass(panel, 'brief-overview').length, 1);

    app.document.getElementById('brief-tab-activity').fire('click');
    assert.ok(app.document.getElementById('brief-panel').classList.contains('brief-activity-tab'));
    const [activity] = byClass(app.root, 'live-activity');
    assert.match(activity.textContent, /实时活动流.*检查源码/);
    assert.deepEqual(byClass(activity, 'live-action').map(action => action.textContent), live ? ['正在检查文件'] : []);
    assert.equal(activity.textContent.match(/检查源码/g).length, 1);
    assert.equal(byClass(activity, 'live-event-rail').length, 1);
    assert.equal(byClass(app.root, 'brief-overview').length, 0);
    assert.match(app.root.textContent, /工作区契约.*repo.*\/repo.*branch.*task\/activity.*allowed.*src\/.*forbidden.*assets\//);
    const [allowed, forbidden] = byClass(app.root, 'contract-paths');
    assert.deepEqual(allowed.children.map(chip => [chip.className, chip.textContent]), [
      ['contract-path-chip mono', 'src/'], ['contract-path-chip mono', 'lib/<entry>'],
    ]);
    assert.deepEqual(forbidden.children.map(chip => [chip.className, chip.textContent]), [
      ['contract-path-chip mono is-forbidden', 'assets/'],
    ]);
    assert.match(app.root.textContent, /历史返工指引.*补充说明.*任务事件流.*已入队/);
    const [row] = byClass(app.root, 'event-item');
    const [time, type, message] = row.children;
    assert.equal(time.tag, 'time');
    assert.equal(time.textContent, '16:04:05');
    assert.equal(time.textContent, byClass(activity, 'live-event-time')[0].textContent);
    assert.equal(time.title, '2026-11-27 16:04:05');
    assert.equal(type.textContent, 'queued');
    assert.equal(message.textContent, '已入队');
    assert.doesNotMatch(app.root.textContent, /CLI event #1/);
    app.button('显示原始流事件').fire('click');
    assert.match(app.root.textContent, /CLI event #1/);
    const [rawRow] = byClass(app.root, 'event-item');
    assert.equal(rawRow.firstChild.textContent, '00:01:02');
    assert.equal(rawRow.firstChild.title, '2026-11-28 00:01:02');
    app.button('隐藏原始流事件').fire('click');
    assert.doesNotMatch(app.root.textContent, /CLI event #1/);
  }
});

test('Brief activity colors event pills and renders empty contract path arrays as chips', async () => {
  const typesByTone = {
    ok: ['completed', 'approval_granted', 'auto_approved', 'precheck_completed', 'host_verify_completed', 'commit_preflight_completed'],
    warn: ['waiting_for_approval', 'rework_requested', 'auto_rework', 'round_rolled_back'],
    danger: ['failed', 'cancelled', 'merge_failed', 'approval_rejected'],
    info: ['started', 'queued'],
    muted: ['custom_event', undefined],
  };
  const cases = Object.entries(typesByTone).flatMap(([tone, types]) => types.map(type => [type, tone]));
  const task = {
    task_id: 'activity-tones', status: 'completed', cli_spec: { allowed_paths: [], forbidden_paths: [] },
    events: cases.map(([event_type]) => ({ event_type })),
  };
  const app = mcpHarness(bundle, task);
  await app.flush();
  app.result({ view: 'brief', task });
  await app.flush();
  app.document.getElementById('brief-tab-activity').fire('click');

  const rows = byClass(app.root, 'event-item');
  assert.deepEqual(rows.map(row => {
    const [, pill] = row.children;
    return [pill.textContent, pill.className];
  }), cases.reverse().map(([type, tone]) => [type ?? 'event', `pill mono ${tone}`]));
  const paths = byClass(app.root, 'contract-paths');
  assert.equal(paths.length, 2);
  for (const group of paths) {
    assert.deepEqual(group.children.map(chip => [chip.className, chip.textContent]), [['contract-path-chip mono', '[]']]);
  }
});

test('Inline Brief shows the decision without PR tabs and expands directly to Diff', async () => {
  const approval = {
    approval_id: 'inline-pr', status: 'pending', is_pending: true, remaining_sec: 65, changed_files: ['src/main.ts'],
  };
  const task = { task_id: 'inline-pr', status: 'waiting_for_approval', approval };
  const app = mcpHarness(bundle, task);
  await app.flush();
  app.result({ view: 'inline', task });
  await app.flush();
  assert.ok(app.button('控制塔'));
  assert.equal(byClass(app.root, 'pr-tabs').length, 0);
  const [spotlight] = byClass(app.root, 'spotlight');
  assert.ok(spotlight.classList.contains('is-pending'));
  const [toolbar] = byClass(spotlight, 'spotlight-toolbar');
  assert.ok(toolbar.classList.contains('row-between'));
  const [head, decisionActions] = toolbar.children;
  assert.ok(head.classList.contains('spotlight-head'));
  assert.equal(byClass(head, 'countdown-pill')[0].textContent, '剩余 01:05');
  assert.ok(decisionActions.classList.contains('decision-actions'));
  const actions = ['批准并合并', '打回返工', '拒绝并丢弃'];
  assert.deepEqual(decisionActions.children.map(button => button.textContent.trim()), actions);
  assert.equal(new Set(decisionActions.children.map(button => assertLineIcon(button.firstChild))).size, 3);
  app.button('打回返工').fire('click');
  const [openSpotlight] = byClass(app.root, 'spotlight');
  const [drawer] = byClass(openSpotlight, 'rework-drawer');
  assert.equal(drawer.parent, openSpotlight);
  assert.equal(app.button('收起返工指引').getAttribute('aria-expanded'), 'true');
  app.button('收起返工指引').fire('click');
  assert.equal(byClass(app.root, 'rework-drawer').length, 0);
  assert.deepEqual(app.outgoing, []);
  app.button('展开代码 Diff（1 文件）').fire('click');
  await app.flush();
  assert.equal(app.document.getElementById('brief-tab-diff').getAttribute('aria-selected'), 'true');
  assert.ok(app.button('返回控制塔'));
  assert.deepEqual(app.outgoing, ['app_get_task_diff']);
});

test('Brief toast shows status or alert and dismisses without replacing the active panel', async () => {
  const task = {
    task_id: 'pr-toast', status: 'failed', kind: 'cli_exec', error: '执行失败', worktree_path: '/worktree',
  };
  const app = mcpHarness(bundle, task, {
    recoverTask: name => name === 'app_resume_task' ? { error: '恢复失败' } : { ok: true },
  });
  await app.flush();
  app.result({ view: 'brief', task });
  await app.flush();

  const icons = [];
  for (const [label, role, text] of [
    ['重新执行', 'status', /已重新排队执行/],
    ['继续执行', 'alert', /恢复失败/],
  ]) {
    const button = app.button(label);
    icons.push(assertLineIcon(button.firstChild));
    button.fire('click');
    await app.flush();
    const panel = app.document.getElementById('brief-panel');
    const [toast] = byClass(app.root, 'toast-banner');
    assert.equal(toast.parent, app.root);
    const [message] = byClass(toast, 'toast-message');
    assert.equal(message.getAttribute('role'), role);
    assert.match(message.textContent, text);
    const [dismiss] = byClass(toast, 'toast-dismiss');
    assert.equal(dismiss.getAttribute('aria-label'), '关闭提示');
    assertLineIcon(dismiss.firstChild);
    dismiss.focus();
    dismiss.fire('click');
    assert.equal(byClass(app.root, 'toast-banner').length, 0);
    assert.equal(app.document.getElementById('brief-panel'), panel);
    assert.equal(app.document.activeElement, byClass(app.root, 'refresh-action')[0]);
  }
  assert.notEqual(icons[0], icons[1]);
});

test('Brief checkpoint restore still requires confirmation and marks the restored round as current', async () => {
  const task = {
    task_id: 'pr-rollback', status: 'waiting_for_approval', rework_count: 1, last_event_seq: 42,
    worktree_path: '/worktree', worktree_exists: true,
    approval: { approval_id: 'current', status: 'pending', is_pending: true, checkpoint_round: 2 },
    rounds: [
      { round: 1, checkpoint_ref: 'checkpoint-1', coder_summary: '第一轮结果' },
      { round: 2, checkpoint_ref: 'checkpoint-2', coder_summary: '第二轮结果' },
    ],
  };
  const restored = {
    ...task, last_event_seq: 43, approval: { ...task.approval, approval_id: 'restored', checkpoint_round: 1 },
  };
  const submitted = [];
  const app = mcpHarness(bundle, task, {
    hostCapabilities: { message: {} },
    rollbackRound(args) { submitted.push({ ...args }); return { ok: true, task: restored }; },
    getBrief: () => ({ view: 'brief', task: restored }),
  });
  await app.flush();
  app.result({ view: 'brief', task });
  await app.flush();
  assert.match(byClass(app.root, 'brief-conclusion')[0].textContent, /第二轮结果/);
  app.button('R1').fire('click');
  assert.match(byClass(app.root, 'brief-conclusion')[0].textContent, /第一轮结果/);
  app.button('恢复 R1 快照并待审批').fire('click');
  await app.flush();
  assert.deepEqual(submitted, []);
  assert.deepEqual(app.outgoing, []);
  app.button('确认恢复 R1 并待审批').fire('click');
  await app.flush();
  assert.equal(submitted.length, 1);
  const { request_id, ...args } = submitted[0];
  assert.ok(request_id);
  assert.deepEqual(args, {
    task_id: task.task_id, target_round: 1, mode: 'prepare_approval', steer_note: null, expected_event_seq: 42,
    protocol_version: 2,
  });
  assert.deepEqual(app.outgoing, ['app_rollback_round', 'app_get_task_brief']);
  assert.equal(app.button('R1 · 当前').getAttribute('aria-pressed'), 'true');
  assert.equal(app.button('R2').getAttribute('aria-pressed'), 'false');
  assert.match(byClass(app.root, 'toast-banner')[0].textContent, /已恢复 R1 快照并生成新审批单/);
  assert.ok(app.button('批准并合并'));
  assert.deepEqual(app.messages, []);
});

test('Brief merge failure can send its evidence straight to rework', async () => {
  const approval = { approval_id: 'merge-failure', status: 'pending', is_pending: true };
  const task = {
    task_id: 'pr-merge-failure', status: 'waiting_for_approval', approval, merge_error: '合并冲突\nsrc/main.ts',
  };
  const submitted = [];
  const app = mcpHarness(bundle, task, {
    hostCapabilities: { message: {} },
    resolveApproval(args) { submitted.push({ ...args }); return { ok: true }; },
  });
  await app.flush();
  app.result({ view: 'brief', task });
  await app.flush();
  const [failure] = byClass(app.root, 'merge-failure');
  assert.equal(failure.getAttribute('role'), 'alert');
  app.button('打回返工').fire('click');
  app.button('带失败原因打回返工').fire('click');
  assert.equal(app.button('正在打回返工…').firstChild.classList.contains('is-spinning'), true);
  assert.equal(app.button('发送返工指令').firstChild.classList.contains('is-spinning'), false);
  assert.equal(app.button('批准并合并').disabled, true);
  await app.flush();
  assert.deepEqual(submitted, [{
    task_id: task.task_id, approval_id: approval.approval_id, decision: 'rework', protocol_version: 2,
    steer_note: '请修复合并失败的原因。\n合并冲突\nsrc/main.ts',
  }]);
  assert.deepEqual(app.messages, []);
});

test('Brief unifies matching approval cancellations and translates known task errors', async () => {
  const cases = [
    ['cancelled', 'rejected', 'approval_rejected', '已拒绝审批并丢弃该任务工作树改动', true],
    ['cancelled', 'pending', 'approval_expired', '审批已过期', true],
    ['failed', 'expired', 'approval_expired', '审批已过期', false],
    ['cancelled', null, 'cancelled_by_user', '任务已手动取消', false],
    ['cancelled', 'rejected', 'approval_rejected: backend unavailable', 'approval_rejected: backend unavailable', false],
    ['cancelled', 'expired', 'approval_rejected', '已拒绝审批并丢弃该任务工作树改动', false],
  ];
  const base = { task_id: 'pr-cancelled', kind: 'cli_exec', thread_id: 'existing-session' };
  const recovered = [];
  const app = mcpHarness(bundle, base, {
    recoverTask(name, args) { recovered.push([name, args.task_id]); return { ok: true }; },
  });
  await app.flush();
  for (const [status, approvalStatus, error, expected, unified] of cases) {
    const approval = approvalStatus ? { approval_id: 'approval-cancelled', status: approvalStatus, is_pending: false } : null;
    if (unified && approvalStatus === 'rejected') approval.escalation_reason = '需人工核对';
    app.result({ view: 'brief', task: { ...base, status, error, approval } });
    await app.flush();
    const strips = byClass(app.root, 'approval-resolved-strip');
    const [strip] = strips;
    const alerts = byClass(app.root, 'alert').filter(alert => alert.classList.contains('danger'));
    assert.equal(strips.length, Number(unified));
    assert.equal(alerts.length, unified ? 0 : 1);
    const stamps = byClass(app.root, 'approval-stamp');
    assert.equal(stamps.length, Number(Boolean(approvalStatus)));
    if (approvalStatus) {
      assert.equal(stamps[0].getAttribute('aria-label'), approvalStatus === 'rejected' ? '审批结论：已拒绝' : '审批结论：已过期');
    }
    const message = unified ? strip : alerts[0];
    assert.ok(message.textContent.includes(expected));
    if (expected !== error) assert.ok(!message.textContent.includes(error));
    for (const label of ['重新执行', '继续执行']) {
      const button = app.button(label);
      assert.ok(descendants(unified ? strip : alerts[0].parent).includes(button));
    }
    if (unified) {
      assert.doesNotMatch(strip.textContent, /审批结论/);
      assert.equal(byClass(strip, 'status-pill').length, 0);
      if (approval.escalation_reason) assert.match(strip.textContent, /转人工原因：需人工核对/);
      app.button(approvalStatus === 'rejected' ? '重新执行' : '继续执行').fire('click');
      await app.flush();
    }
  }
  assert.deepEqual(recovered, [['app_retry_task', base.task_id], ['app_resume_task', base.task_id]]);
});

test('Brief header shows coder and reviewer pills in order and keeps usage in the round summary', async () => {
  const usage = {
    coder: { input_tokens: 100, output_tokens: 20 },
    reviewer: { input_tokens: 50, output_tokens: 10 },
  };
  const active = { round: 3, usage, ai_review: { reviewer_model: 'example-reviewer', reviewer_effort: 'xhigh' } };
  const priorRounds = [
    { round: 1, ai_review: { reviewer_model: 'older-review-model' } },
    { round: 2, ai_review: { model: 'prior-review-model', effort: 'medium' } },
  ];
  const task = {
    task_id: 'header-pills', kind: 'cli_exec', status: 'completed', rework_count: 2, usage,
    cli_spec: { role: 'coder', model: 'example-coder', effort: 'high' },
    ai_review: { reviewer_model: 'task-review-model', reviewer_effort: 'high' },
    rounds: [...priorRounds, active],
  };
  const app = mcpHarness(bundle, task);
  await app.flush();
  const header = () => byClass(app.root, 'top-bar')[0];
  const pills = () => byClass(byClass(header(), 'title-wrap')[0], 'pill').map(pill => pill.textContent);

  app.result({ view: 'brief', task });
  await app.flush();
  assert.equal(byClass(header(), 'header-mark').length, 0);
  assert.ok(app.button('返回控制塔').classList.contains('brief-back-btn'));
  assert.deepEqual(pills(), [
    '已完成', 'header-pills', 'coder · example-coder · high', 'reviewer · example-reviewer · xhigh', '返工 #2',
  ]);
  assert.equal(byClass(header(), 'usage-ledger').length, 0);
  assertLineIcon(app.button('返回控制塔').firstChild);
  const [refresh] = byClass(header(), 'refresh-action');
  assert.equal(refresh.title, '刷新');
  assert.equal(refresh.getAttribute('aria-label'), '刷新');
  assert.equal(refresh.textContent, '');
  assert.equal(refresh.children.length, 1);
  assertLineIcon(refresh.firstChild);
  const [summary] = byClass(app.root, 'brief-overview');
  const [roundLedger] = byClass(summary, 'usage-ledger');
  const [overviewHead] = byClass(summary, 'brief-overview-head');
  const [overviewTitle, roundsControl, ledger] = overviewHead.children;
  assert.equal(overviewTitle.textContent, '执行概览');
  assert.ok(overviewTitle.classList.contains('card-title'));
  assert.deepEqual(roundsControl.children.map(button => button.textContent), ['R1', 'R2', 'R3 · 当前']);
  assert.equal(roundsControl.children.at(-1).getAttribute('aria-pressed'), 'true');
  assert.equal(ledger, roundLedger);
  assert.deepEqual(byClass(roundLedger, 'usage-entry').map(entry => entry.textContent), [
    'Coder 100 in · 20 out', 'Reviewer 50 in · 10 out',
  ]);

  const rounds = [...priorRounds, { ...active, ai_review: { decision: 'pending' } }];
  app.result({ view: 'brief', task: { ...task, rounds } });
  await app.flush();
  assert.equal(pills()[3], 'reviewer · task-review-model · high');

  app.result({ view: 'brief', task: { ...task, rounds, ai_review: null } });
  await app.flush();
  assert.equal(pills()[3], 'reviewer · prior-review-model · medium');

  app.button('R1').fire('click');
  assert.equal(pills()[3], 'reviewer · older-review-model');
});

test('Brief header copies the task ID and shows a success or warning toast', async () => {
  const task = { task_id: 'copy-<task>', label: '复制任务编号', status: 'completed' };
  const copied = [];
  const available = { async writeText(text) { copied.push(text); } };
  const blocked = { async writeText() { throw new DOMException('Clipboard permission denied', 'NotAllowedError'); } };
  const success = `已复制任务 ID：${task.task_id}`;
  const failed = '复制失败，请手动复制任务 ID。';
  const unavailable = '当前环境不支持剪贴板，请手动复制任务 ID。';
  for (const [clipboard, legacyResult, tone, message] of [
    [available, true, 'ok', success],
    [blocked, true, 'ok', success],
    [undefined, true, 'ok', success],
    [blocked, false, 'warn', failed],
    [undefined, false, 'warn', failed],
    [blocked, undefined, 'warn', failed],
    [undefined, undefined, 'warn', unavailable],
  ]) {
    const app = mcpHarness(bundle, task, { clipboard });
    const steps = legacyResult === undefined ? [] : mockLegacyCopy(app.document, legacyResult);
    await app.flush();
    app.result({ view: 'brief', task });
    await app.flush();

    const [button] = byClass(app.root, 'brief-copy-id');
    assert.equal(button.tag, 'button');
    assert.equal(button.type, 'button');
    assert.equal(button.className, 'pill mono muted brief-copy-id');
    assert.equal(button.title, '点击复制任务 ID');
    assert.equal(button.getAttribute('aria-label'), `复制任务 ID：${task.task_id}`);
    assert.equal(button.textContent, task.task_id);
    assertLineIcon(button.firstChild);
    button.focus();
    button.fire('click');
    await app.flush();
    const [toast] = byClass(app.root, 'toast-banner');
    assert.ok(toast.classList.contains(`tone-${tone}`));
    assert.equal(byClass(toast, 'toast-message')[0].textContent.trim(), message);
    if (clipboard !== available && legacyResult !== undefined) {
      const [command, textarea] = steps.at(-1);
      assert.equal(command, 'copy');
      assert.equal(textarea.value, task.task_id);
    } else {
      assert.deepEqual(steps, []);
    }
    assert.equal(app.document.activeElement, byClass(app.root, 'brief-copy-id')[0]);
    assert.equal(app.document.body.children.length, 0);
  }
  assert.deepEqual(copied, [task.task_id]);
});

test('Brief rounds follow the current round while leaving a historical selection in place', async () => {
  const task = {
    task_id: 'follow-round', kind: 'cli_exec', status: 'running', rework_count: 1,
    rounds: [{ round: 1, coder_summary: '第一轮结论' }, { round: 2, coder_summary: '第二轮结论' }],
  };
  let polled = task;
  const app = mcpHarness(bundle, task, { getBrief: () => ({ view: 'brief', task: polled }) });
  await app.flush();
  app.result({ view: 'brief', task });
  await app.flush();

  const buttons = () => byClass(app.root, 'brief-rounds')[0].children.map(button =>
    [button.textContent, button.getAttribute('aria-pressed')]);
  assert.deepEqual(buttons(), [['R1', 'false'], ['R2 · 当前', 'true']]);
  app.button('R1').fire('click');
  polled = { ...task, rework_count: 2 };
  [...app.intervals.values()].find(timer => timer.ms === 3000).fn();
  await app.flush();
  assert.deepEqual(buttons(), [['R1', 'true'], ['R2', 'false'], ['R3 · 当前', 'false']]);
  assert.match(byClass(app.root, 'brief-conclusion')[0].textContent, /第一轮结论/);

  app.button('R3 · 当前').fire('click');
  assert.deepEqual(buttons().at(-1), ['R3 · 当前', 'true']);
  polled = { ...polled, rework_count: 3, rounds: [...polled.rounds, { round: 3 }] };
  [...app.intervals.values()].find(timer => timer.ms === 3000).fn();
  await app.flush();
  assert.deepEqual(buttons(), [['R1', 'false'], ['R2', 'false'], ['R3', 'false'], ['R4 · 当前', 'true']]);
});

test('Brief header adds reviewer metadata only when review data supports it', async () => {
  const task = { task_id: 'header-review', kind: 'cli_exec', status: 'completed' };
  const coder = { role: 'coder', model: 'coder-model' };
  const standalone = { role: 'reviewer', model: 'review-model', effort: 'high', sandbox: 'read-only' };
  const review = { reviewer_model: 'review-model', reviewer_effort: 'high', verdict: 'approve' };
  const app = mcpHarness(bundle, task);
  await app.flush();

  const cases = [
    [{ cli_spec: standalone, ai_review: review }, ['reviewer · review-model · high']],
    [{ cli_spec: { ...coder, auto_review: false } }, ['coder · coder-model']],
    [{ cli_spec: { ...coder, auto_review: true }, ai_review: { decision: 'escalated', escalation_reason: '需人工放行' } },
      ['coder · coder-model']],
    [{ cli_spec: { ...coder, auto_review: false, review_policy: { reviewer_role: '  audit  ' } }, ai_review: { summary: '审查已完成' } },
      ['coder · coder-model', 'audit']],
    [{ cli_spec: coder, ai_review: { decision: 'auto_approved' }, active_round_stage_finished_at: { reviewer: 10 } },
      ['coder · coder-model', 'reviewer']],
  ];
  for (const [details, expected] of cases) {
    app.result({ view: 'brief', task: { ...task, ...details } });
    await app.flush();
    const [header] = byClass(app.root, 'top-bar');
    assert.deepEqual(byClass(header, 'pill').map(pill => pill.textContent), ['已完成', task.task_id, ...expected]);
    assert.deepEqual(byClass(header, 'brief-role-meta').map(pill => pill.textContent), expected);
  }
});

test('Brief live activity renders one SVG rail node and a trailing 24-hour time per row', async () => {
  const cases = [
    ['message', '消息', 'coder', 'Coder', '执行命令 后继续查看任务'],
    ['command', '命令', 'coder', 'Coder', 'git status --short'],
    ['command', '命令', 'coder', 'Coder', '执行命令 git status --short', true],
    ['command', '命令', 'coder', 'Coder', '命令结束 git diff --check'],
    ['edit', '编辑', 'coder', 'Coder', '更新说明'],
    ['read', '读取', 'coder', 'Coder', '查看说明'],
    ['search', '搜索', 'coder', 'Coder', '查找活动记录'],
    ['review', '审查', 'reviewer', 'Reviewer', '检查变更'],
    ['tool', '工具', 'system', '系统', '刷新状态'],
    ['unknown', '活动', 'external', 'external', '同步进度'],
  ];
  const target = 'docs/README.md';
  const ts = new Date(2026, 10, 27, 16, 4, 5).getTime() / 1000;
  const recent = cases.map(([kind, , source, , summary], seq) => ({
    kind, source, summary, seq, ts, target: kind === 'read' ? target : null,
  }));
  const task = { task_id: 'live-activity', status: 'running', live_activity: { phase: 'coding', recent } };
  const app = mcpHarness(bundle, task);
  await app.flush();
  app.result({ view: 'brief', task });
  await app.flush();

  const [list] = byClass(app.root, 'live-event-list');
  assert.equal(list.children.length, cases.length);

  const paths = new Map();
  for (const [index, [kind, label, source, sourceLabel, summaryText, commandStart = false]] of [...cases].reverse().entries()) {
    const row = list.children[index];
    assert.equal(row.children.length, 3);
    assert.equal(row.classList.contains('is-command-start'), commandStart);
    assert.equal(byClass(row, 'pill').length, 0);
    const [rail, detail, time] = row.children;
    assert.equal(rail.className, 'live-event-rail');
    assert.equal(rail.children.length, 1);
    const [icon] = rail.children;
    assert.equal(icon.className, `live-event-icon kind-${kind}`);
    assert.equal(icon.title, `${label} · ${sourceLabel}`);
    assert.equal(icon.getAttribute('aria-label'), label);
    const [svg] = icon.children;
    assert.equal(svg.tag, 'svg');
    for (const [name, value] of Object.entries({
      width: '14.5', height: '14.5', viewBox: '0 0 16 16', stroke: 'currentColor',
      'stroke-width': '1.5', 'stroke-linecap': 'round', 'stroke-linejoin': 'round',
      fill: 'none', 'aria-hidden': 'true',
    })) {
      assert.equal(svg.getAttribute(name), value);
    }
    const iconPath = svg.firstChild.getAttribute('d');
    assert.ok(iconPath);
    paths.set(kind, iconPath);

    assert.equal(detail.className, 'live-event-detail');
    const [sourceNode, summary] = detail.children;
    assert.equal(sourceNode.textContent, sourceLabel);
    assert.equal(sourceNode.className, source === 'reviewer' ? 'live-event-source is-reviewer' : 'live-event-source');
    assert.equal(summary.textContent, summaryText);
    assert.equal(summary.className, kind === 'command' ? 'live-event-summary mono is-command' : 'live-event-summary');
    if (kind === 'read') assert.equal(summary.title, target);

    assert.equal(time.tag, 'time');
    assert.equal(time.className, 'live-event-time muted mono');
    assert.equal(time.textContent, '16:04:05');
    assert.equal(time.title, '2026-11-27 16:04:05');
  }
  assert.equal(paths.get('unknown'), paths.get('tool'));
  assert.equal(new Set(paths.values()).size, 7);
});

test('Brief activity shortens worktree paths and folds only adjacent matching edits', async () => {
  const worktree_path = `/checkout/${'long-directory/'.repeat(8)}worktree`;
  const target = `${worktree_path}/src/code.ts`;
  const external = `${worktree_path}-other/src/code.ts`;
  const summary = `修改文件 ${target}`.slice(0, 119) + '…';
  const edit = (seq, ts, fields = {}) => ({ seq, ts, source: 'coder', kind: 'edit', summary, target, ...fields });
  const recent = [
    edit(1, 12.1), edit(2, 12.5), edit(3, 12.6, { source: 'reviewer' }),
    edit(4, 12.8), edit(5, 13.1),
    edit(6, 13.3, { kind: 'read', summary: `Read ${external}`, target: external }),
    edit(7, 13.4, { summary: `编辑 ${target} 等 3 个文件` }),
    edit(8, 13.5, { summary: `编辑 ${target} 等 3 个文件` }),
  ];
  const task = { task_id: 'compact-activity', status: 'running', worktree_path,
    live_activity: { phase: 'coding', recent, current_action: recent.at(-1).summary } };
  const app = mcpHarness(bundle, task);
  await app.flush();
  app.result({ view: 'brief', task });
  await app.flush();

  const [activity] = byClass(app.root, 'live-activity');
  const rows = byClass(activity, 'live-event');
  assert.equal(rows.length, 7);
  const [deduplicated] = byClass(activity, 'live-event-repeat');
  assert.equal(deduplicated.textContent, '×2');
  assert.equal(byClass(activity, 'live-event-repeat').length, 1);
  const [shortPath] = byClass(rows.at(-1), 'live-event-summary');
  assert.equal(shortPath.textContent, '修改文件 src/code.ts');
  assert.equal(shortPath.title, target);
  assert.equal(byClass(rows[2], 'live-event-summary')[0].textContent, `Read ${external}`);
  assert.equal(byClass(activity, 'live-action')[0].textContent, '编辑 src/code.ts 等 3 个文件');
});

test('Brief activity pairs adjacent matching commands and only shows valid durations', async () => {
  const command = (seq, summary, ts, source = 'coder', target = null) => ({ kind: 'command', seq, summary, ts, source, target });
  const recent = [
    command(1, '执行命令 git status', 0),
    command(3, '执行命令 echo test', 5, 'reviewer'),
    command(2, '命令结束 git status', 1.8),
    command(4, '命令结束 echo test', 6),
    command(5, '执行命令 git diff', 8),
    { kind: 'message', seq: 6, summary: '处理中', ts: 9, source: 'coder' },
    command(7, '命令结束 git diff', 10),
    command(8, '执行命令 npm test…', 12, 'reviewer', 'npm test -- --runInBand'),
    command(9, '命令结束 npm test -- …', 14.25, 'reviewer', 'npm test -- --runInBand'),
    command(10, '执行命令 git log', 17),
    command(11, '命令结束 git log', 16),
    command(12, '执行命令 git show', null),
    command(13, '命令结束 git show', 18),
  ];
  const task = { task_id: 'paired-activity', status: 'completed', live_activity: { current_action: '命令结束 git show', recent } };
  const app = mcpHarness(bundle, task);
  await app.flush();
  app.result({ view: 'brief', task });
  await app.flush();
  app.document.getElementById('brief-tab-activity').fire('click');
  const [activity] = byClass(app.root, 'live-activity');
  assert.equal(byClass(activity, 'live-action').length, 0);
  const rows = byClass(activity, 'live-event');
  assert.deepEqual(rows.map(row => [
    byClass(row, 'live-event-summary')[0].textContent,
    byClass(row, 'live-event-duration')[0]?.textContent ?? null,
    row.classList.contains('is-command-start'),
  ]), [
    ['git show', null, false],
    ['git log', null, false],
    ['npm test -- --runInBand', '2.3s', false],
    ['命令结束 git diff', null, false],
    ['处理中', null, false],
    ['执行命令 git diff', null, true],
    ['命令结束 echo test', null, false],
    ['执行命令 echo test', null, true],
    ['git status', '1.8s', false],
  ]);
  assert.ok(byClass(activity, 'live-event-duration').every(duration => duration.classList.contains('mono')));
  assert.equal(byClass(rows[0], 'live-event-time')[0].textContent, new Date(18_000).toTimeString().slice(0, 8));
});

test('Brief live activity formats local midnight and Unix epoch, with a dash for unavailable times', async () => {
  const midnight = new Date(2026, 10, 27, 0, 1, 2).getTime() / 1000;
  const cases = [midnight, 0, null, undefined, NaN, Infinity, 1e13];
  const recent = cases.map((ts, index) => ({ ts, seq: -index, kind: 'message', source: 'coder', summary: '消息正文' }));
  const task = { task_id: 'live-activity-times', status: 'running', live_activity: { phase: 'coding', recent } };
  const app = mcpHarness(bundle, task);
  await app.flush();
  app.result({ view: 'brief', task });
  await app.flush();

  const [first, epoch, ...unavailable] = byClass(app.root, 'live-event-time');
  assert.equal(first.textContent, '00:01:02');
  assert.equal(epoch.textContent, new Date(0).toTimeString().slice(0, 8));
  assert.equal(unavailable.length, 5);
  for (const time of unavailable) {
    assert.equal(time.textContent, '-');
    assert.ok(!time.title);
  }
});

test('Brief activity CSS keeps separate stream heights and wraps narrow event messages below their type', () => {
  const css = html.match(/<style>([\s\S]+?)<\/style>/)[1];
  assert.match(css, /^\.live-event-list\s*\{[^}]*max-height: 16rem;/m);
  assert.match(css, /\.brief-activity-tab \.live-event-list\s*\{\s*max-height: 30rem;/);
  assert.match(css, /\.live-event\.is-command-start\s*\{\s*opacity: 0\.68;/);
  assert.match(css, /\.live-event\.is-command-start:hover\s*\{\s*opacity: 1;/);
  assert.match(css, /\.brief-meta \.pill\.brief-role-meta\s*\{[^}]*background: transparent;/);
  assert.match(css, /\.contract-path-chip\.is-forbidden\s*\{[^}]*color: var\(--danger-text\);/);
  assert.match(css, /\.event-item\s*\{[^}]*grid-template-columns: auto auto minmax\(0, 1fr\);/);
  assert.match(css, /@media \(width >= 640px\)\s*\{\s*\.event-item\s*\{\s*grid-template-columns: 8ch minmax\(156px, auto\) minmax\(0, 1fr\);\s*\}\s*\.event-item > \.pill\s*\{\s*justify-self: start;/);
  assert.match(css, /@media \(width < 480px\)\s*\{[^}]*grid-template-columns: auto minmax\(0, 1fr\);/);
  assert.match(css, /\.event-item > :last-child\s*\{\s*grid-column: 2 \/ -1;/);
});

test('Brief pipeline uses line icons and dots with labeled steps', async () => {
  const task = {
    task_id: 'pipeline-task', kind: 'cli_exec', status: 'running',
    events: [{ event_type: 'host_verify_started' }],
    active_round_prechecks: { all_passed: false, action: 'warn', passed_count: 1, failed_count: 1, results: [] },
  };
  const app = mcpHarness(bundle, task);
  await app.flush();
  app.result({ view: 'brief', task });
  await app.flush();

  const [rail] = byClass(app.root, 'pipeline');
  const [checkRow] = byClass(app.root, 'check-row');
  const warnPath = assertLineIcon(byClass(checkRow, 'check-icon')[0].firstChild);
  const checkPath = 'm3.25 8 3.1 3.1 6.4-6.2';
  assert.equal(rail.tag, 'ol');
  assert.equal(rail.getAttribute('aria-label'), '执行阶段');
  assert.deepEqual(rail.children.map(step => {
    assert.equal(step.tag, 'li');
    const [icon, text] = step.children;
    assert.ok(icon.classList.contains('pipeline-icon'));
    assert.equal(icon.getAttribute('aria-hidden'), 'true');
    assert.equal(icon.textContent, '');
    assert.ok(text.classList.contains('pipeline-text'));
    const state = step.className.split(' ').find(name => name.startsWith('step-'));
    const [label, detail] = text.children;
    assert.equal(label.tag, 'strong');
    assert.ok(detail.classList.contains('pipeline-detail'));
    assert.ok(detail.classList.contains('mono'));
    const iconPath = icon.firstChild ? assertLineIcon(icon.firstChild) : null;
    return [state, iconPath, label.textContent, detail.textContent.replaceAll('\u00a0', ' '), step.getAttribute('aria-current')];
  }), [
    ['step-done', checkPath, '派单', '已派单', undefined],
    ['step-done', checkPath, 'Coder', '已结束', undefined],
    ['step-warn', warnPath, '增量静态预检', '1 通过 · 1 失败', undefined],
    ['step-current', null, '验证', '验证中', 'step'],
    ['step-idle', null, '人工审批', '待处理', undefined],
  ]);
  assert.equal(byClass(rail, 'pipeline-status')[2].textContent, '1 通过 ·\u00a01 失败');
  assert.equal(checkRow.open, true);

  app.result({ view: 'brief', task: { ...task, status: 'cancelled', events: [], active_round_prechecks: null } });
  await app.flush();
  const [stopped] = byClass(app.root, 'step-stopped');
  assert.equal(assertLineIcon(stopped.firstChild.firstChild), 'm4 4 8 8m0-8-8 8');
  assert.equal(byClass(app.root, 'checks-card').length, 0);
});

test('Brief pipeline finishes Coder as soon as its timestamp arrives during a running round', async () => {
  const coderAt = new Date(2026, 10, 27, 16, 41, 19).getTime() / 1000;
  const task = { task_id: 'coder-stage-time', kind: 'cli_exec', status: 'running' };
  const app = mcpHarness(bundle, task);
  await app.flush();
  for (const coder of [undefined, Infinity, String(coderAt)]) {
    app.result({ view: 'brief', task: { ...task, active_round_stage_finished_at: { coder } } });
    await app.flush();
    assert.deepEqual(pipelineSteps(app.root).Coder, { detail: '执行中', title: undefined, current: 'step' });
  }

  for (const coder of [coderAt, 0]) {
    const stages = { coder };
    app.result({ view: 'brief', task: { ...task, active_round_stage_finished_at: stages } });
    await app.flush();
    assert.deepEqual(pipelineSteps(app.root).Coder, timedStep('Coder', '已结束', coder));

    for (const status of ['failed', 'cancelled']) {
      app.result({ view: 'brief', task: {
        ...task, status, rounds: [{ round: 1, outcome: status, stage_finished_at: stages }],
      } });
      await app.flush();
      assert.deepEqual(pipelineSteps(app.root).Coder, timedStep('Coder', '已中断', coder));
    }
  }
});

test('Brief pipeline uses saved stage times and hides times on current and idle steps', async () => {
  const start = new Date(2026, 10, 27, 16, 40, 19).getTime() / 1000;
  const times = {
    dispatch: start, coder: start + 60, precheck: start + 120, commit_preflight: start + 180,
    verify: start + 240, reviewer: start + 300, decision: start + 420,
  };
  const prechecks = { all_passed: true, passed_count: 1, failed_count: 0, results: [] };
  const preflight = { all_passed: true, results: [] };
  const task = {
    task_id: 'pipeline-times', kind: 'cli_exec', status: 'running', created_at: start - 900,
    cli_spec: { sandbox: 'workspace-write', auto_review: true },
    active_round_prechecks: prechecks, active_round_commit_preflight: preflight,
    active_round_stage_finished_at: times,
    events: [{ event_type: 'host_verify_started', timestamp: start + 200 }],
  };
  const app = mcpHarness(bundle, task);
  await app.flush();
  app.result({ view: 'brief', task });
  await app.flush();
  assert.deepEqual(pipelineSteps(app.root), {
    '派单': timedStep('派单', '已派单', times.dispatch),
    Coder: timedStep('Coder', '已结束', times.coder),
    '增量静态预检': timedStep('增量静态预检', '1 通过 · 0 失败', times.precheck),
    '提交预检': timedStep('提交预检', '已通过', times.commit_preflight),
    '验证': { detail: '验证中', title: undefined, current: 'step' },
    Reviewer: { detail: '待审查', title: undefined, current: undefined },
    '人工审批': { detail: '待处理', title: undefined, current: undefined },
  });

  const round = {
    round: 1, outcome: 'waiting_for_approval', prechecks, commit_preflight: preflight,
    host_verification: { all_passed: true, results: [] },
    ai_review: { verdict: 'approve' }, stage_finished_at: times,
  };
  const approval = { approval_id: 'stage-approval', status: 'pending', is_pending: true };
  const waiting = { ...task, status: 'waiting_for_approval', rounds: [round], approval };
  app.result({ view: 'brief', task: waiting });
  await app.flush();
  const steps = pipelineSteps(app.root);
  assert.deepEqual(steps['验证'], timedStep('验证', '已通过', times.verify));
  assert.equal(steps['验证'].time, '16:44');
  assert.deepEqual(steps.Reviewer, timedStep('Reviewer', '建议批准', times.reviewer));
  assert.deepEqual(steps['人工审批'], { detail: '待审批', title: undefined, current: 'step' });

  const approved = {
    ...waiting, status: 'completed',
    approval: { ...approval, status: 'approved', is_pending: false, resolved_at: times.decision + 60 },
  };
  app.result({ view: 'brief', task: approved });
  await app.flush();
  assert.deepEqual(pipelineSteps(app.root)['完成'], timedStep('完成', '已批准', times.decision));

  app.result({ view: 'brief', task: { ...approved, rounds: [{ ...round, stage_finished_at: undefined }] } });
  await app.flush();
  assert.deepEqual(pipelineSteps(app.root)['完成'], timedStep('完成', '已批准', approved.approval.resolved_at));
});

test('Brief pipeline shows the decision for the current approval and the historical round', async () => {
  const start = new Date(2026, 10, 27, 16, 40, 19).getTime() / 1000;
  const reworkAt = start + 120;
  const supersededAt = start + 240;
  const approvedAt = start + 360;
  const rounds = [
    { round: 1, outcome: 'waiting_for_approval', finished_at: start + 60, stage_finished_at: { decision: start + 90 } },
    { round: 2, outcome: 'waiting_for_approval', finished_at: start + 180 },
  ];
  const rework = {
    approval_id: 'a1', round: 1, status: 'rework', resolved_at: reworkAt,
    created_at: rounds[0].finished_at, resolution_source: 'mcp_app_ui', trusted: true,
  };
  const task = {
    task_id: 'restored-approval-times', kind: 'cli_exec', status: 'waiting_for_approval', rework_count: 1,
    rounds, approval_history: [rework], approval: { approval_id: 'a2', status: 'pending', is_pending: true },
  };
  const app = mcpHarness(bundle, task);
  await app.flush();
  app.result({ view: 'brief', task });
  await app.flush();

  app.button('R1').fire('click');
  assert.deepEqual(pipelineSteps(app.root)['返工'], timedStep('返工', '已转入返工', reworkAt));
  app.button('R2 · 当前').fire('click');

  app.result({ view: 'brief', task: {
    ...task, status: 'completed',
    approval: { approval_id: 'a3', status: 'approved', checkpoint_round: 1, resolved_at: approvedAt + 60 },
    approval_history: [
      rework,
      { ...rework, approval_id: 'a2', round: 2, status: 'superseded', resolved_at: supersededAt,
        created_at: rounds[1].finished_at, trusted: false },
      { ...rework, approval_id: 'a3', status: 'approved', resolved_at: approvedAt, created_at: supersededAt },
    ],
  } });
  await app.flush();
  assert.deepEqual(pipelineSteps(app.root)['完成'], timedStep('完成', '已批准', approvedAt));
  app.button('R2').fire('click');
  assert.deepEqual(pipelineSteps(app.root)['人工审批'], timedStep('人工审批', '曾进入审批', supersededAt));
  app.button('R1 · 当前').fire('click');
  assert.deepEqual(pipelineSteps(app.root)['完成'], timedStep('完成', '已批准', approvedAt));
});

test('Brief pipeline attributes restored-round rework to the approval even when the rework count matches another round', async () => {
  const start = new Date(2026, 10, 27, 16, 40, 19).getTime() / 1000;
  const supersededAt = start + 240;
  const restoredReworkAt = start + 360;
  const task = {
    task_id: 'restored-rework', kind: 'cli_exec', status: 'queued', rework_count: 2,
    rounds: [
      { round: 1, outcome: 'waiting_for_approval', finished_at: start + 60 },
      { round: 2, outcome: 'waiting_for_approval', finished_at: start + 180 },
    ],
    events: [
      { event_type: 'rework_requested', timestamp: start + 120, data: { approval_id: 'a1', rework_count: 1 } },
      { event_type: 'rework_requested', timestamp: restoredReworkAt, data: { approval_id: 'a3', rework_count: 2 } },
    ],
    approval_history: [
      { approval_id: 'a1', round: 1, status: 'rework', resolved_at: start + 120,
        created_at: start + 60, resolution_source: 'mcp_app_ui', trusted: true },
      { approval_id: 'a2', round: 2, status: 'superseded', resolved_at: supersededAt,
        created_at: start + 180, resolution_source: 'mcp_app_ui', trusted: false },
      { approval_id: 'a3', round: 1, status: 'rework', resolved_at: restoredReworkAt,
        created_at: supersededAt, resolution_source: 'mcp_app_ui', trusted: true },
    ],
  };
  const app = mcpHarness(bundle, task);
  await app.flush();
  app.result({ view: 'brief', task });
  await app.flush();

  app.button('R1').fire('click');
  assert.deepEqual(pipelineSteps(app.root)['返工'], timedStep('返工', '已转入返工', restoredReworkAt));
  app.button('R2').fire('click');
  const steps = pipelineSteps(app.root);
  assert.equal(steps['返工'], undefined);
  assert.deepEqual(steps['人工审批'], timedStep('人工审批', '曾进入审批', supersededAt));

  app.result({ view: 'brief', task: {
    ...task, approval_history: task.approval_history.filter(entry => entry.round === 1),
  } });
  await app.flush();
  app.button('R2').fire('click');
  assert.equal(pipelineSteps(app.root)['返工'], undefined);
  assert.equal(pipelineSteps(app.root)['人工审批'].detail, '曾进入审批');
});

test('Brief pipeline uses the rework event time for legacy approvals and leaves missing times blank', async () => {
  const waitingAt = new Date(2026, 10, 27, 10).getTime() / 1000;
  const reworkAt = new Date(2026, 10, 27, 15).getTime() / 1000;
  const first = { round: 1, outcome: 'waiting_for_approval', finished_at: waitingAt };
  const task = {
    task_id: 'legacy-rework-time', kind: 'cli_exec', status: 'queued', rework_count: 1, rounds: [first],
  };
  const app = mcpHarness(bundle, task);
  await app.flush();

  const reworkEvents = [
    { event_type: 'rework_requested', data: { approval_id: 'a1', rework_count: 1 } },
    { event_type: 'round_rolled_back', data: { mode: 'rework', previous_approval_id: 'a1', target_round: 1 } },
  ];
  for (const event of reworkEvents) {
    app.result({ view: 'brief', task: { ...task, events: [{ ...event, timestamp: reworkAt }] } });
    await app.flush();
    app.button('R1').fire('click');
    assert.deepEqual(pipelineSteps(app.root)['返工'], timedStep('返工', '已转入返工', reworkAt));
  }

  app.result({ view: 'brief', task });
  await app.flush();
  app.button('R1').fire('click');
  assert.deepEqual(pipelineSteps(app.root)['人工审批'], { detail: '曾进入审批', title: undefined, current: undefined });

  app.result({ view: 'brief', task: { ...task, rounds: [{ ...first, outcome: 'rework_requested' }] } });
  await app.flush();
  app.button('R1').fire('click');
  assert.deepEqual(pipelineSteps(app.root)['返工'], { detail: '已转入返工', title: undefined, current: undefined });
});

test('Brief pipeline dates cancellation after the round entered approval, even after approval expires', async () => {
  const waitingAt = new Date(2026, 10, 27, 10).getTime() / 1000;
  const cancelledAt = new Date(2026, 10, 27, 15).getTime() / 1000;
  const olderCancel = { event_type: 'cancelled', timestamp: waitingAt - 60 };
  const task = {
    task_id: 'cancelled-after-approval', kind: 'cli_exec', status: 'cancelled', rework_count: 1,
    rounds: [
      { round: 1, outcome: 'cancelled', finished_at: olderCancel.timestamp },
      { round: 2, outcome: 'waiting_for_approval', finished_at: waitingAt },
    ],
    approval: { approval_id: 'a2', status: 'pending', is_pending: true, created_at: waitingAt },
    events: [olderCancel, { event_type: 'cancelled', timestamp: cancelledAt }],
  };
  const app = mcpHarness(bundle, task);
  await app.flush();

  for (const is_pending of [true, false]) {
    app.result({ view: 'brief', task: { ...task, approval: { ...task.approval, is_pending } } });
    await app.flush();
    const steps = pipelineSteps(app.root);
    assert.equal(steps['人工审批'], undefined);
    assert.deepEqual(steps['执行结束'], timedStep('执行结束', '已取消', cancelledAt));
  }

  app.result({ view: 'brief', task: {
    ...task, approval: { ...task.approval, is_pending: false }, events: [olderCancel],
  } });
  await app.flush();
  assert.deepEqual(pipelineSteps(app.root)['执行结束'], { detail: '已取消', title: undefined, current: undefined });
});

test('Brief pipeline requires a matching approval event to date a legacy round cancellation', async () => {
  const at = (hour, minute = 0) => new Date(2026, 10, 27, hour, minute).getTime() / 1000;
  const priorApproval = { event_type: 'waiting_for_approval', timestamp: at(10), data: { approval_id: 'a1' } };
  const priorCancel = { event_type: 'cancelled', timestamp: at(11) };
  const beforeApproval = { event_type: 'cancelled', timestamp: at(14, 15) };
  const approvalEvent = { event_type: 'waiting_for_approval', timestamp: at(14, 30), data: { approval_id: 'a2' } };
  const cancelEvent = { event_type: 'cancelled', timestamp: at(15) };
  const task = {
    task_id: 'legacy-cancelled-after-approval', kind: 'cli_exec', status: 'cancelled', rework_count: 1,
    rounds: [
      { round: 1, outcome: 'cancelled' },
      { round: 2, outcome: 'waiting_for_approval', started_at: at(14) },
    ],
    approval: { approval_id: 'a2', status: 'pending', is_pending: false },
  };
  const app = mcpHarness(bundle, task);
  await app.flush();

  const undated = { detail: '已取消', title: undefined, current: undefined };
  const cases = [
    [[priorApproval, priorCancel, approvalEvent], undated],
    [[priorApproval, priorCancel, beforeApproval, approvalEvent], undated],
    [[priorApproval, priorCancel, cancelEvent], undated],
    [[priorApproval, priorCancel, beforeApproval, approvalEvent, cancelEvent], timedStep('执行结束', '已取消', at(15))],
  ];
  for (const [events, expected] of cases) {
    app.result({ view: 'brief', task: { ...task, events } });
    await app.flush();
    assert.deepEqual(pipelineSteps(app.root)['执行结束'], expected);
  }
});

test('Brief pipeline dates cancellation after restoring a failed checkpoint', async () => {
  const failureAt = new Date(2026, 10, 27, 10).getTime() / 1000;
  const restoredAt = new Date(2026, 10, 27, 14).getTime() / 1000;
  const cancelledAt = new Date(2026, 10, 27, 15).getTime() / 1000;
  const task = {
    task_id: 'cancelled-restored-failure', kind: 'cli_exec', status: 'cancelled', rework_count: 0,
    rounds: [{ round: 1, outcome: 'failed', finished_at: failureAt, stage_finished_at: { decision: failureAt } }],
    approval: { approval_id: 'restored-a1', status: 'pending', is_pending: false, checkpoint_round: 1, created_at: restoredAt },
    events: [
      { event_type: 'cancelled', timestamp: restoredAt - 60 },
      { event_type: 'round_rolled_back', timestamp: restoredAt,
        data: { mode: 'prepare_approval', approval_id: 'restored-a1', target_round: 1 } },
      { event_type: 'cancelled', timestamp: cancelledAt },
    ],
  };
  const app = mcpHarness(bundle, task);
  await app.flush();
  app.result({ view: 'brief', task });
  await app.flush();
  assert.deepEqual(pipelineSteps(app.root)['执行结束'], timedStep('执行结束', '已取消', cancelledAt));

  app.result({ view: 'brief', task: { ...task, approval: { ...task.approval, created_at: undefined } } });
  await app.flush();
  assert.deepEqual(pipelineSteps(app.root)['执行结束'], timedStep('执行结束', '已取消', cancelledAt));

  app.result({ view: 'brief', task: { ...task, events: task.events.slice(0, -1) } });
  await app.flush();
  assert.deepEqual(pipelineSteps(app.root)['执行结束'], { detail: '已取消', title: undefined, current: undefined });

  app.result({ view: 'brief', task: { ...task, approval: undefined, status: 'queued', rework_count: 1 } });
  await app.flush();
  app.button('R1').fire('click');
  assert.deepEqual(pipelineSteps(app.root)['执行结束'], timedStep('执行结束', '失败', failureAt));
});

test('Brief pipeline keeps the original failure time when a restored approval requests rework', async () => {
  const failureAt = new Date(2026, 10, 27, 10).getTime() / 1000;
  const decisionAt = failureAt - 60;
  const reworkAt = new Date(2026, 10, 27, 15).getTime() / 1000;
  const task = {
    task_id: 'restored-failure', kind: 'cli_exec', status: 'queued', rework_count: 1,
    approval_history: [{ approval_id: 'restored-a1', round: 1, status: 'rework', resolved_at: reworkAt }],
    events: [{ event_type: 'rework_requested', timestamp: reworkAt, data: { approval_id: 'restored-a1', rework_count: 1 } }],
  };
  const app = mcpHarness(bundle, task);
  await app.flush();

  for (const stage_finished_at of [{ decision: decisionAt }, undefined]) {
    app.result({ view: 'brief', task: {
      ...task, rounds: [{ round: 1, outcome: 'failed', finished_at: failureAt, stage_finished_at }],
    } });
    await app.flush();
    app.button('R1').fire('click');
    const steps = pipelineSteps(app.root);
    assert.equal(steps['返工'], undefined);
    assert.deepEqual(steps['执行结束'], timedStep('执行结束', '失败', stage_finished_at?.decision ?? failureAt));
  }

  app.result({ view: 'brief', task: {
    ...task, status: 'failed', rework_count: 0,
    approval: { approval_id: 'pending-a1', status: 'pending', is_pending: false },
    rounds: [{ round: 1, outcome: 'failed', finished_at: failureAt }],
  } });
  await app.flush();
  const steps = pipelineSteps(app.root);
  assert.equal(steps['人工审批'], undefined);
  assert.deepEqual(steps['执行结束'], timedStep('执行结束', '失败', failureAt));
});

test('Brief pipeline links legacy restored rework to the rollback approval instead of the rework count', async () => {
  const start = new Date(2026, 10, 27, 10).getTime() / 1000;
  const reworkAt = start + 240;
  const task = {
    task_id: 'legacy-restored-round', kind: 'cli_exec', status: 'queued', rework_count: 2,
    rounds: [
      { round: 1, outcome: 'waiting_for_approval', finished_at: start },
      { round: 2, outcome: 'waiting_for_approval', finished_at: start + 120 },
    ],
    events: [
      { event_type: 'rework_requested', timestamp: start + 60, data: { approval_id: 'a1', rework_count: 1 } },
      { event_type: 'round_rolled_back', timestamp: start + 180,
        data: { mode: 'prepare_approval', approval_id: 'a3', previous_approval_id: 'a2', target_round: 1 } },
      { event_type: 'rework_requested', timestamp: reworkAt, data: { approval_id: 'a3', rework_count: 2 } },
    ],
  };
  const app = mcpHarness(bundle, task);
  await app.flush();
  app.result({ view: 'brief', task });
  await app.flush();
  app.button('R1').fire('click');
  assert.deepEqual(pipelineSteps(app.root)['返工'], timedStep('返工', '已转入返工', reworkAt));
  app.button('R2').fire('click');
  const steps = pipelineSteps(app.root);
  assert.equal(steps['返工'], undefined);
  assert.deepEqual(steps['人工审批'], { detail: '曾进入审批', title: undefined, current: undefined });
});

test('Brief pipeline keeps the automatic rework time after its restored approval is superseded', async () => {
  const start = new Date(2026, 10, 27, 16, 40, 19).getTime() / 1000;
  const autoReworkAt = start + 60;
  const restoredAt = start + 180;
  const supersededAt = start + 240;
  const task = {
    task_id: 'restored-auto-rework', kind: 'cli_exec', status: 'waiting_for_approval', rework_count: 1,
    approval: { approval_id: 'a3', status: 'pending', is_pending: true, checkpoint_round: 2 },
    rounds: [
      { round: 1, outcome: 'auto_rework', finished_at: autoReworkAt, stage_finished_at: { decision: autoReworkAt } },
      { round: 2, outcome: 'waiting_for_approval', finished_at: start + 120 },
    ],
    approval_history: [
      { approval_id: 'a1', round: 2, status: 'superseded', resolved_at: restoredAt,
        created_at: start + 120, resolution_source: 'mcp_app_ui', trusted: false },
      { approval_id: 'a2', round: 1, status: 'superseded', resolved_at: supersededAt,
        created_at: restoredAt, resolution_source: 'mcp_app_ui', trusted: false },
    ],
  };
  const app = mcpHarness(bundle, task);
  await app.flush();
  app.result({ view: 'brief', task });
  await app.flush();

  app.button('R1').fire('click');
  assert.deepEqual(pipelineSteps(app.root)['返工'], timedStep('返工', '已转入返工', autoReworkAt));
});

test('Brief pipeline preserves legacy rework when history only records a different approval in the same round', async () => {
  const start = new Date(2026, 10, 27, 16, 40, 19).getTime() / 1000;
  const originalReworkAt = start + 120;
  const task = {
    task_id: 'legacy-restored-rework', kind: 'cli_exec', status: 'waiting_for_approval', rework_count: 1,
    approval: { approval_id: 'a3', status: 'pending', is_pending: true, checkpoint_round: 2 },
    rounds: [
      { round: 1, outcome: 'waiting_for_approval', finished_at: start + 60, stage_finished_at: { decision: originalReworkAt } },
      { round: 2, outcome: 'waiting_for_approval', finished_at: start + 180 },
    ],
    events: [
      { event_type: 'rework_requested', timestamp: originalReworkAt + 1, data: { approval_id: 'a1', rework_count: 1 } },
    ],
    approval_history: [
      { approval_id: 'a2', round: 1, status: 'superseded', resolved_at: start + 300,
        created_at: start + 240, resolution_source: 'mcp_app_ui', trusted: false },
    ],
  };
  const app = mcpHarness(bundle, task);
  await app.flush();
  app.result({ view: 'brief', task });
  await app.flush();

  app.button('R1').fire('click');
  assert.deepEqual(pipelineSteps(app.root)['返工'], timedStep('返工', '已转入返工', originalReworkAt));

  app.result({ view: 'brief', task: {
    ...task, approval_history: [{ ...task.approval_history[0], approval_id: 'a1' }],
  } });
  await app.flush();
  app.button('R1').fire('click');
  const steps = pipelineSteps(app.root);
  assert.equal(steps['返工'], undefined);
  assert.deepEqual(steps['人工审批'], timedStep('人工审批', '曾进入审批', start + 300));
});

test('Brief pipeline keeps a resolved rollback approval on the round that owned it', async () => {
  const start = new Date(2026, 10, 27, 16, 40, 19).getTime() / 1000;
  const reworkAt = start + 120;
  const completionAt = start + 240;
  const task = {
    task_id: 'previous-round-approval', kind: 'cli_exec', status: 'completed', rework_count: 1,
    approval: { approval_id: 'a1', status: 'rework', resolved_at: reworkAt },
    approval_history: [
      { approval_id: 'a1', round: 1, status: 'rework', resolved_at: reworkAt,
        created_at: start + 60, resolution_source: 'mcp_app_ui', trusted: false },
    ],
    rounds: [
      { round: 1, outcome: 'waiting_for_approval', finished_at: start + 60 },
      { round: 2, outcome: 'completed', finished_at: completionAt },
    ],
  };
  const app = mcpHarness(bundle, task);
  await app.flush();
  app.result({ view: 'brief', task });
  await app.flush();

  const steps = pipelineSteps(app.root);
  assert.equal(steps['人工审批'], undefined);
  assert.deepEqual(steps['完成'], timedStep('完成', '执行结束', completionAt));
  app.button('R1').fire('click');
  assert.deepEqual(pipelineSteps(app.root)['返工'], timedStep('返工', '已转入返工', reworkAt));

  app.result({ view: 'brief', task: { ...task, approval_history: undefined } });
  await app.flush();
  assert.equal(pipelineSteps(app.root)['人工审批'], undefined);
  assert.deepEqual(pipelineSteps(app.root)['完成'], timedStep('完成', '执行结束', completionAt));
});

test('Brief pipeline falls back to old round events and leaves missing times blank', async () => {
  const start = new Date(2026, 10, 27, 0, 1, 23).getTime() / 1000;
  const events = [
    { event_type: 'cli_event', timestamp: start + 20 },
    { event_type: 'precheck_started', timestamp: start + 60 },
    { event_type: 'precheck_completed', timestamp: start + 120 },
    { event_type: 'commit_preflight_completed', timestamp: start + 150 },
    { event_type: 'host_verify_completed', timestamp: start + 180, data: { all_passed: true } },
    { event_type: 'reviewer_event', timestamp: start + 240 },
    { event_type: 'reviewer_event', timestamp: start + 300 },
    { event_type: 'reviewer_event', timestamp: start + 400 },
  ];
  const first = {
    round: 1, outcome: 'auto_rework', finished_at: start + 360, ai_review: { verdict: 'rework' },
    prechecks: { all_passed: true, passed_count: 1, failed_count: 0, results: [] },
    commit_preflight: { all_passed: false, action: 'escalate', results: [] },
  };
  const task = {
    task_id: 'legacy-pipeline-times', kind: 'cli_exec', status: 'completed', rework_count: 1, created_at: start,
    events, rounds: [first, { round: 2, started_at: start + 380, outcome: 'completed' }],
  };
  const app = mcpHarness(bundle, task);
  await app.flush();
  app.result({ view: 'brief', task });
  await app.flush();
  let steps = pipelineSteps(app.root);
  assert.deepEqual(steps['派单'], timedStep('派单', '已派单', start + 380));
  assert.deepEqual(steps['完成'], { detail: '执行结束', title: undefined, current: undefined });
  app.button('R1').fire('click');
  steps = pipelineSteps(app.root);
  assert.deepEqual(steps, {
    '派单': timedStep('派单', '已派单', start),
    Coder: timedStep('Coder', '已结束', start + 60),
    '增量静态预检': timedStep('增量静态预检', '1 通过 · 0 失败', start + 120),
    '提交预检': timedStep('提交预检', '需人工处理', start + 150),
    '验证': timedStep('验证', '已通过', start + 180),
    Reviewer: timedStep('Reviewer', '建议返工', start + 300),
    '返工': timedStep('返工', '已转入返工', first.finished_at),
  });
  assert.equal(steps['派单'].time, '00:01');

  app.result({ view: 'brief', task: {
    ...task, approval_history: [{
      approval_id: 'review-gate', round: 1, status: 'continued', resolved_at: start + 150,
      created_at: start + 120, resolution_source: 'mcp_app_ui', trusted: true,
    }],
  } });
  await app.flush();
  app.button('R1').fire('click');
  assert.deepEqual(pipelineSteps(app.root)['返工'], timedStep('返工', '已转入返工', first.finished_at));
});

test('Brief groups all check evidence below the execution conclusion', async () => {
  const approval = { approval_id: 'decision-card', status: 'pending', is_pending: true };
  const review = {
    verdict: 'escalate', decision: 'escalated', risk_level: 'medium',
    reviewer_model: 'review-model', reviewer_effort: 'high',
    summary: '**请复核变更**', escalation_reason: '需要人工判断验证结果', rework_instruction: '修复检查失败',
  };
  const task = {
    task_id: 'checks-task', kind: 'cli_exec', status: 'waiting_for_approval', approval,
    ai_review: review,
    rounds: [{
      round: 1, coder_summary: 'Coder 原始交付说明', ai_review: review,
      prechecks: {
        all_passed: true, passed_count: 2, failed_count: 0,
        results: [
          { name: 'lint', command: ['lint', 'src/main.ts'], matched_files: ['src/main.ts'], passed: true, duration_sec: 1.2, output_tail: 'lint output' },
          { name: 'format', command: ['format'], matched_files: ['src/main.ts'], passed: true, duration_sec: 2.6, output_tail: 'format output' },
        ],
      },
      commit_preflight: {
        all_passed: true, commit_subject: 'fix: check brief',
        results: [{ name: 'commit-msg', passed: true, output_tail: 'hook output' }],
      },
      host_verification: {
        all_passed: false, passed_count: 1, total: 2,
        results: [
          { command: ['node', 'pass.cjs'], passed: true, returncode: 0, duration_sec: 0.2, output_tail: 'passed command output' },
          { command: 'node fail.cjs', passed: false, returncode: 1, duration_sec: 0.5, output_tail: 'failed command output' },
        ],
      },
      usage: { reviewer: { input_tokens: 120, output_tokens: 40, cached_input_tokens: 0, duration_sec: 4.2 } },
    }],
  };
  const app = mcpHarness(bundle, task, { hostCapabilities: { updateModelContext: {} } });
  await app.flush();
  app.result({ view: 'brief', task });
  await app.flush();

  const [card] = byClass(app.root, 'checks-card');
  const [coder] = byClass(app.root, 'brief-conclusion');
  assert.equal(card.parent, coder.parent);
  assert.equal(card.parent.children.at(-2), coder);
  assert.equal(coder.firstChild.className, 'rich-text');
  assert.match(coder.textContent, /Coder 原始交付说明/);
  assert.doesNotMatch(coder.textContent, /执行结论/);
  const [checkTitle, checkList] = card.children;
  assert.equal(checkTitle.textContent, '自动化检查');
  assert.ok(checkTitle.classList.contains('brief-section-title'));
  assert.ok(checkList.classList.contains('check-list'));
  const rows = () => byClass(app.root, 'check-row');
  assert.deepEqual(checkList.children, rows());
  const [precheck, preflight, host, reviewer] = rows();
  assert.deepEqual(rows().map(row => [row.tag, row.open, byClass(row, 'check-title')[0].textContent]), [
    ['details', false, '增量静态预检'], ['details', false, '提交预检'],
    ['details', true, '宿主机验证'], ['details', true, 'AI 审查'],
  ]);
  const checkIcons = rows().map(row => assertLineIcon(byClass(row, 'check-icon')[0].firstChild));
  assert.equal(checkIcons[0], checkIcons[1]);
  assert.equal(new Set(checkIcons).size, 3);
  assert.match(precheck.firstChild.textContent, /增量静态预检.*2 通过 · 0 失败.*3\.8s/);
  assert.match(precheck.children[1].textContent, /\$ lint src\/main\.ts.*命中文件：src\/main\.ts.*lint output/);
  assert.match(preflight.children[1].textContent, /fix: check brief.*commit-msg.*通过.*hook output/);
  assert.match(host.firstChild.textContent, /宿主机验证.*1\/2 未通过.*0\.7s/);
  assert.match(host.children[1].textContent, /\$ node fail\.cjs.*失败.*退出码 1 · 0\.5s.*failed command output/);
  assert.match(reviewer.firstChild.textContent, /中风险 · 建议转人工.*4\.2s/);
  assert.match(reviewer.children[1].textContent, /\$ review-model · effort=high · 120 in · 40 out tokens.*请复核变更.*修复检查失败/);
  const callouts = byClass(app.root, 'escalation-callout');
  assert.equal(callouts.length, 2);
  for (const callout of callouts) {
    assert.match(callout.textContent, /转人工原因：.*需要人工判断验证结果/);
  }

  const hostAttachments = descendants(host).filter(node => node.tag === 'button');
  assert.equal(hostAttachments.length, 3);
  toggleCheck(host, false);
  const event = hostAttachments[0].fire('click');
  assert.equal(event.defaultPrevented, true);
  assert.equal(event.propagationStopped, true);
  await app.flush();
  assert.equal(rows()[2].open, false);
  assert.match(app.root.textContent, /已附带到下一条消息/);
  assert.match(app.attachments[0], /failed command output/);
  assert.doesNotMatch(app.attachments[0], /passed command output/);

  toggleCheck(rows()[2], true);
  const commandAttach = descendants(rows()[2].children[1]).find(node => node.tag === 'button');
  commandAttach.fire('click');
  await app.flush();
  assert.match(app.attachments[1], /passed command output/);
  assert.doesNotMatch(app.attachments[1], /failed command output/);
  assert.equal(rows()[2].open, true);

  const [round] = task.rounds;
  const verification = round.host_verification;
  const approved = { verdict: 'approve', summary: '审查已通过' };
  app.result({ view: 'brief', task: { ...task, ai_review: approved, rounds: [{
    ...round, ai_review: approved,
    host_verification: {
      ...verification, all_passed: true, passed_count: 2,
      results: verification.results.map((result, index) => ({
        ...result, passed: true, returncode: 0, output_tail: `passing output ${index + 1}`,
      })),
    },
  }] } });
  await app.flush();
  assert.deepEqual(rows().map(row => row.open), [false, false, false, false]);
  assert.match(rows()[2].firstChild.textContent, /2\/2 通过/);
  descendants(rows()[2].firstChild).find(node => node.tag === 'button').fire('click');
  await app.flush();
  assert.match(app.attachments[2], /passing output 1[\s\S]*passing output 2/);
  assert.equal(rows()[2].open, false);
});

test('Brief review badge distinguishes the reviewer verdict from the policy decision', async () => {
  const task = { task_id: 'review-policy-split', kind: 'cli_exec', status: 'waiting_for_approval' };
  const app = mcpHarness(bundle, task);
  await app.flush();

  const cases = [
    [{ verdict: 'approve', decision: 'escalated', risk_level: 'high', escalation_reason: '高风险需人工复核' },
      '高风险 · Reviewer 建议批准 · 策略已转人工'],
    [{ decision: 'escalated', escalation_reason: '命中受保护路径' }, '策略已转人工'],
    [{ verdict: 'approve', decision: 'auto_rework', rework_instruction: '修复预检失败' }, 'Reviewer 建议批准 · 自动返工'],
  ];
  for (const [ai_review, expectedBadge] of cases) {
    app.result({ view: 'brief', task: { ...task, ai_review } });
    await app.flush();
    const [row] = byClass(app.root, 'check-row');
    assert.match(row.firstChild.textContent, /AI 审查/);
    assert.equal(byClass(row, 'check-badge')[0].textContent, expectedBadge);
  }
});

test('Brief check disclosure choices persist through polling and reset for another round or task', async () => {
  const oldRound = {
    round: 1, outcome: 'auto_rework',
    ai_review: { verdict: 'rework', rework_instruction: '调整上轮代码' },
  };
  const task = {
    task_id: 'poll-checks', kind: 'cli_exec', status: 'running', rework_count: 1, rounds: [oldRound],
    active_round_prechecks: { all_passed: true, passed_count: 1, failed_count: 0, results: [] },
    active_round_commit_preflight: { all_passed: false, commit_subject: 'fix: summary', reason: 'hook needs work', results: [] },
  };
  let polledTask = task;
  const app = mcpHarness(bundle, task, { getBrief: () => ({ view: 'brief', task: polledTask }) });
  await app.flush();
  app.result({ view: 'brief', task });
  await app.flush();

  const rows = () => byClass(app.root, 'check-row');
  const open = () => rows().map(row => row.open);
  assert.deepEqual(open(), [false, true]);
  assert.match(rows()[1].children[1].textContent, /hook needs work/);
  assert.equal(app.button('附带'), undefined);
  rows()[1].fire('toggle'); // The browser may dispatch an event for the initial open state.
  toggleCheck(rows()[0], true);
  const poll = [...app.intervals.values()].find(timer => timer.ms === 3000);
  assert.ok(poll);
  polledTask = {
    ...task, active_round_commit_preflight: { ...task.active_round_commit_preflight, all_passed: true },
  };
  poll.fn();
  await app.flush();
  assert.deepEqual(app.outgoing, ['app_get_task_brief']);
  assert.deepEqual(open(), [true, false]);

  app.button('R1').fire('click');
  assert.match(rows()[0].textContent, /调整上轮代码/);
  assert.deepEqual(open(), [true]);
  toggleCheck(rows()[0], false);
  app.button('R2 · 当前').fire('click');
  assert.deepEqual(open(), [false, false]);
  assert.equal(byClass(app.root, 'checks-card')[0].firstChild.textContent, '自动化检查');
  assert.equal(rows().length, 2);

  toggleCheck(rows()[0], true);
  app.result({ view: 'brief', task: { ...task, task_id: 'another-task' } });
  await app.flush();
  assert.deepEqual(open(), [false, true]);
});

test('MCP goal shows the user request for researcher and reviewer tasks', async () => {
  const legacyReviewerPrefix = '请以对抗式挑刺视角进行全面的纯只读审查，不得修改文件。'
    + '切勿轻信 coder 的自述总结，须以原始需求、工作区 diff 与客观验证证据为准。'
    + '接近时限前及时收束审查，预留时间在超时前输出结构化的最终审阅结论。';
  const paragraphs = ['请进行全面的只读审查，重点检查退款是否会重复入账。', '请输出结构化的最终审阅结论。'];
  const task = { task_id: 'review-task', kind: 'cli_exec', status: 'completed' };
  const app = mcpHarness(bundle, task);
  await app.flush();
  for (const [role, prefix] of [
    ['reviewer', roles.reviewer.prompt_prefix], ['reviewer', legacyReviewerPrefix], ['researcher', roles.researcher.prompt_prefix],
  ]) {
    const cli_spec = { role, sandbox: 'read-only', prompt: [prefix, ...paragraphs].join('\r\n\r\n') };
    app.result({ view: 'brief', task: { ...task, cli_spec } });
    await app.flush();
    const goal = byClass(app.root, 'card').find(card => card.firstChild?.textContent === '任务目标');
    assert.ok(goal);
    assert.deepEqual(goal.children[1].children.map(node => node.textContent), paragraphs);
    if (role === 'researcher') assert.equal(pipelineSteps(app.root)['只读调研'].detail, '已结束');
  }
});

async function testMcpApp() {
  const shortGoal = '修'.repeat(359) + '🚀';
  const longGoal = shortGoal + '\n\n**完整目标结尾**';
  const task = {
    task_id: 'wait-task', label: '工作区任务', kind: 'cli_exec', status: 'running',
    cli_spec: { prompt: roles.coder.prompt_prefix + '\r\n\r\n' + longGoal },
    live_activity: {
      phase: 'coding', phase_started_at: Date.now() / 1000 - 10,
      current_action: '检查任务状态', recent: [{ kind: 'read', summary: '详细活动记录' }],
    },
  };
  const app = mcpHarness(bundle, task);
  await app.flush();
  app.input({ task_id: task.task_id });
  await app.flush();
  await app.afterFallbackDelay();
  assert.deepEqual(app.outgoing, []);
  assert.equal(app.intervals.size, 0);
  assert.equal(app.root.children.length, 1);
  assert.match(app.root.textContent, /正在等待任务 wait-task 状态更新/);

  app.result({ view: 'inline', timed_out: true, task });
  await app.flush();
  assert.equal(app.root.children.length, 1);
  assert.match(app.root.textContent, /工作区任务.*Coder 编码中.*耗时 00:\d\d.*检查任务状态/);
  assert.doesNotMatch(app.root.textContent, /实时活动流|详细活动记录|执行概览|控制塔/);
  assert.equal(app.intervals.size, 0);
  assert.deepEqual(app.outgoing, []);

  app.result({ view: 'inline', timed_out: true, task: { ...task, status: 'queued', live_activity: { phase: 'queued' } } });
  await app.flush();
  assert.match(app.root.textContent, /排队中/);
  assert.equal(app.intervals.size, 0);
  app.result({ view: 'inline', timed_out: true, task });
  await app.flush();

  app.button('展开简报').fire('click');
  assert.match(app.root.textContent, /实时活动流/);
  assert.match(app.root.textContent, /任务目标/);
  assert.match(app.root.textContent, new RegExp(shortGoal + '…', 'u'));
  assert.doesNotMatch(app.root.textContent, /完整目标结尾|请在隔离工作区中清晰地实现需求/);
  const toggle = () => byClass(app.root, 'goal-toggle')[0];
  const assertToggle = expanded => {
    const button = toggle();
    const label = expanded ? '收起目标' : '展开完整目标';
    assert.equal(button.title, label);
    assert.equal(button.getAttribute('aria-label'), label);
    assert.equal(button.getAttribute('aria-expanded'), String(expanded));
    const goal = app.document.getElementById(button.getAttribute('aria-controls'));
    assert.equal(goal.id, 'brief-goal-body');
    assert.equal(goal.classList.contains('is-clamped'), !expanded);
    assert.equal(button.textContent, '');
    assert.equal(button.children.length, 1);
    assert.equal(assertLineIcon(button.firstChild), 'm3.75 6 4.25 4.25L12.25 6');
  };
  assertToggle(false);
  const chevron = toggle().firstChild;
  toggle().fire('click');
  assertToggle(true);
  assert.equal(toggle().firstChild, chevron);
  assert.match(app.root.textContent, /完整目标结尾/);
  const poll = [...app.intervals.values()].find(timer => timer.ms === 3000);
  assert.ok(poll);
  poll.fn();
  await app.flush();
  assert.deepEqual(app.outgoing, ['app_get_task_brief']);
  assert.match(app.root.textContent, /完整目标结尾/);
  assertToggle(true);
  toggle().fire('click');
  assert.doesNotMatch(app.root.textContent, /完整目标结尾/);
  assertToggle(false);
  toggle().fire('click');

  app.result({ view: 'brief', task: { ...task, task_id: 'next-task' } });
  await app.flush();
  assertToggle(false);
  app.result({ view: 'brief', task: { ...task, cli_spec: { prompt: shortGoal } } });
  await app.flush();
  assert.ok(app.root.textContent.includes(shortGoal));
  assert.equal(toggle(), undefined);
  assert.equal(byClass(app.root, 'is-clamped').length, 0);

  const approval = { approval_id: 'approval', status: 'pending', is_pending: true, remaining_sec: 60 };
  app.result({ view: 'inline', timed_out: false, task: { ...task, status: 'waiting_for_approval', approval } });
  await app.flush();
  assert.ok(app.button('批准并合并'));
  assert.ok(app.button('展开完整简报'));
  assert.ok(![...app.intervals.values()].some(timer => timer.ms === 3000));
  app.button('展开完整简报').fire('click');
  assertToggle(false);

  app.result({ view: 'inline', timed_out: false, task: { ...task, status: 'completed' } });
  await app.flush();
  assert.match(app.root.textContent, /已完成.*执行概览/);
  assert.equal(app.intervals.size, 0);

  app.result({ view: 'inline', timed_out: false, task: { ...task, status: 'waiting_for_approval', approval } });
  await app.flush();
  app.cancel();
  await app.flush();
  app.result({ view: 'dashboard', tasks: [task] });
  await app.flush();
  assert.match(app.root.textContent, /已取消/);
  assert.equal(app.intervals.size, 0);
  assert.deepEqual(app.outgoing, ['app_get_task_brief']);

  const cancelled = mcpHarness(bundle, task);
  await cancelled.flush();
  cancelled.input({ task_id: task.task_id });
  cancelled.cancel();
  await cancelled.flush();
  await cancelled.afterFallbackDelay();
  assert.match(cancelled.root.textContent, /wait-task.*已取消/);
  assert.deepEqual(cancelled.outgoing, []);

  const standalone = mcpHarness(bundle, task);
  await standalone.flush();
  await standalone.afterFallbackDelay();
  assert.deepEqual(standalone.outgoing, ['app_list_tasks']);
  assert.equal(byClass(standalone.root, 'dashboard-header').length, 1);
  assert.ok([...standalone.intervals.values()].some(timer => timer.ms === 3000));
}

for (const initialTasks of [[], [{ task_id: 'finished-task', status: 'completed' }]]) {
  test(`Dashboard with ${initialTasks.length ? 'only finished tasks' : 'no tasks'} polls for new approvals`, async () => {
    const task = { task_id: 'new-approval', label: '新待审任务', status: 'waiting_for_approval' };
    let tasks = initialTasks;
    const app = mcpHarness(bundle, task, { getDashboard: () => ({ view: 'dashboard', tasks }) });
    await app.flush();
    await app.afterFallbackDelay();

    assert.equal(app.button('实时同步').getAttribute('aria-pressed'), 'true');
    assert.deepEqual([...app.intervals.values()].map(timer => timer.ms), [5000]);
    assert.equal(byClass(app.root, 'task-card').length, initialTasks.length);

    tasks = [...initialTasks, task];
    const [poll] = app.intervals.values();
    poll.fn();
    await app.flush();

    assert.deepEqual(app.outgoing, ['app_list_tasks', 'app_list_tasks']);
    const approval = byClass(app.root, 'task-card').find(card => card.dataset.taskId === task.task_id);
    assert.match(approval?.textContent ?? '', /新待审任务.*待审批/);
    assert.deepEqual([...app.intervals.values()].map(timer => timer.ms), [3000]);
  });
}

for (const [failure, message] of [
  [{ daemon_unreachable: true }, 'Mode B 守护进程未运行'],
  [{ error: '暂时无法获取任务' }, '暂时无法获取任务'],
]) {
  test(`Dashboard keeps polling after ${Object.keys(failure)[0]} and recovers`, async () => {
    const task = { task_id: 'running-task', label: '恢复显示的任务', status: 'running' };
    const healthy = { view: 'dashboard', tasks: [task] };
    let payload = healthy;
    const app = mcpHarness(bundle, task, { getDashboard: () => payload });
    await app.flush();
    app.result(healthy);
    await app.flush();

    const [activePoll] = app.intervals.values();
    assert.equal(activePoll?.ms, 3000);
    payload = { view: 'dashboard', ...failure };
    activePoll.fn();
    await app.flush();

    assert.ok(app.root.textContent.includes(message));
    assert.equal(byClass(app.root, 'task-card').length, 0);
    assert.deepEqual([...app.intervals.values()].map(timer => timer.ms), [5000]);

    payload = healthy;
    const [idlePoll] = app.intervals.values();
    idlePoll.fn();
    await app.flush();

    assert.deepEqual(app.outgoing, ['app_list_tasks', 'app_list_tasks']);
    assert.ok(!app.root.textContent.includes(message));
    assert.match(byClass(app.root, 'task-card')[0].textContent, /恢复显示的任务/);
    assert.deepEqual([...app.intervals.values()].map(timer => timer.ms), [3000]);
  });
}

test('Turning dashboard auto-refresh back on refreshes immediately and resumes polling', async () => {
  const task = { task_id: 'running-task', status: 'running' };
  const app = mcpHarness(bundle, task);
  await app.flush();
  app.result({ view: 'dashboard', tasks: [task] });
  await app.flush();

  const toolbarLabels = () => byClass(app.root, 'top-bar-right')[0].children.map(button => button.textContent.trim());
  assert.equal(byClass(byClass(app.root, 'top-bar')[0], 'brand-logo').length, 1);
  assert.deepEqual(toolbarLabels(), ['派单前检查', '清理历史', '实时同步', '', 'EN']);
  assert.deepEqual([...app.intervals.values()].map(timer => timer.ms), [3000]);
  const sync = () => app.button('实时同步');
  assert.equal(sync().getAttribute('aria-pressed'), 'true');
  assert.equal(sync().title, '自动刷新已开启');
  sync().fire('click');
  assert.deepEqual(toolbarLabels(), ['派单前检查', '清理历史', '实时同步', '', 'EN']);
  assert.equal(sync().getAttribute('aria-pressed'), 'false');
  assert.equal(sync().title, '自动刷新已关闭');
  assert.equal(app.intervals.size, 0);
  assert.deepEqual(app.outgoing, []);

  sync().fire('click');
  await app.flush();
  assert.deepEqual(app.outgoing, ['app_list_tasks']);
  assert.equal(sync().getAttribute('aria-pressed'), 'true');
  assert.deepEqual([...app.intervals.values()].map(timer => timer.ms), [3000]);
});

test('Dashboard uses the repository SVG offline and exposes daemon details in the status pill', async () => {
  const app = mcpHarness(bundle, {}, { dashboardTasks: [] });
  await app.flush();
  const daemon = { pid: 2301, base_url: 'http://127.0.0.1:18923' };
  app.result({ view: 'dashboard', daemon, tasks: [] });
  await app.flush();

  const [logo] = byClass(app.root, 'brand-logo');
  assert.equal(byClass(app.root, 'top-title')[0].textContent, 'Ajia Harness');
  assert.equal(logo.tag, 'img');
  assert.equal(logo.alt, 'Ajia Harness');
  assert.match(logo.src, /^data:image\/svg\+xml(?:;base64)?,/);
  const svg = await fetch(logo.src);
  assert.equal(await svg.text(), fs.readFileSync(path.join(__dirname, '../../assets/logo.svg'), 'utf8'));
  const [pill] = byClass(app.root, 'daemon-pill');
  assert.equal(pill.textContent, '服务在线');
  assert.ok(pill.classList.contains('is-online'));
  assert.equal(pill.title, `PID ${daemon.pid} · ${daemon.base_url}`);
  assert.doesNotMatch(app.root.textContent, /PID|127\.0\.0\.1/);
  const [refresh] = byClass(app.root, 'refresh-action');
  assert.equal(refresh.title, '刷新');
  assert.equal(refresh.getAttribute('aria-label'), '刷新');
  assert.equal(refresh.textContent, '');
  assert.equal(refresh.children.length, 1);
  assert.notEqual(assertLineIcon(refresh.firstChild), assertLineIcon(app.button('清理历史').firstChild));
  refresh.fire('click');
  await app.flush();
  assert.deepEqual(app.outgoing, ['app_list_tasks']);

  app.result({ view: 'dashboard', daemon_unreachable: true, daemon_url: daemon.base_url });
  await app.flush();
  const [offline] = byClass(app.root, 'daemon-pill');
  assert.equal(offline.textContent, '服务离线');
  assert.ok(offline.classList.contains('is-offline'));
  assert.equal(app.button('清理历史').disabled, true);
});

function assertDaemonConflict(root, error) {
  assert.match(root.textContent, /Mode B 守护进程版本或目录冲突/);
  assert.ok(root.textContent.includes(error));
  assert.doesNotMatch(root.textContent, /Mode B 守护进程未运行|无法连接 Mode B 守护进程/);
  const [commands] = byClass(root, 'raw-pre');
  assert.equal(commands.tag, 'pre');
  assert.equal(commands.textContent, 'python3 ctl.py daemon-stop\npython3 ctl.py daemon-start');
}

test('MCP dashboard routes a daemon conflict and offers restart commands', async () => {
  const app = mcpHarness(bundle, {});
  await app.flush();
  const error = 'Mode B daemon version mismatch: running 0.3.0, expected 0.3.5';
  app.result({ daemon_conflict: true, error });
  await app.flush();

  assertDaemonConflict(app.root, error);
  assert.equal(byClass(app.root, 'card-title')[0].textContent, 'Mode B 守护进程版本或目录冲突');
  assert.match(app.root.textContent, /请重启守护进程，然后点击刷新/);
  const [pill] = byClass(app.root, 'daemon-pill');
  assert.equal(pill.textContent, '服务冲突');
  assert.ok(pill.classList.contains('is-offline'));
  assert.equal(app.button('清理历史').disabled, true);

  app.result({ view: 'dashboard', daemon_unreachable: true });
  await app.flush();
  assert.match(app.root.textContent, /服务离线.*Mode B 守护进程未运行/);
  assert.equal(byClass(app.root, 'raw-pre')[0].textContent, 'python3 ctl.py daemon-start');
});

test('MCP brief preserves a daemon conflict in the fallback for errors without a view', async () => {
  const task = { task_id: 'daemon-conflict-task' };
  const app = mcpHarness(bundle, task);
  await app.flush();
  app.input({ task_id: task.task_id });
  const error = 'Mode B daemon conflict: running daemon uses data_dir=/other-profile';
  app.result({ daemon_conflict: true, error });
  await app.flush();

  const [alert] = byClass(app.root, 'alert');
  assert.ok(alert.classList.contains('danger'));
  assertDaemonConflict(alert, error);

  const daemonUrl = 'http://127.0.0.1:18924';
  app.result({ view: 'brief', daemon_unreachable: true, daemon_url: daemonUrl });
  await app.flush();
  assert.ok(app.root.textContent.includes(`无法连接 Mode B 守护进程（${daemonUrl}）。请确认守护进程已启动。`));
  assert.equal(byClass(app.root, 'raw-pre').length, 0);
});

test('Dashboard renders Commit badges and combines all status segments with live search', async () => {
  const tasks = [
    { task_id: 'job-waiting', status: 'waiting_for_approval', title: 'feat(api): 新增线路' },
    { task_id: 'job-running', status: 'running', label: 'fix: 修复线路', final_message: 'Timeout in worker' },
    { task_id: 'job-queued', status: 'queued', label: '等待执行' },
    { task_id: 'job-completed', status: 'completed', label: 'polish(mcp-app): 新增历史摘要', final_message: '显示任务详情' },
    { task_id: 'job-failed', status: 'failed', label: 'fix(no subject):', error: 'Timeout in backend' },
    { task_id: 'job-cancelled', status: 'cancelled', label: '已停止' },
  ];
  const app = mcpHarness(bundle, tasks[0], { dashboardTasks: tasks });
  await app.flush();
  await app.afterFallbackDelay();

  const cards = () => byClass(app.root, 'task-card');
  const ids = () => cards().map(card => card.dataset.taskId);
  const input = () => byClass(app.root, 'search-input')[0];
  const tab = key => byClass(app.root, 'seg-tab').find(button => button.dataset.dashboardFocus === `filter-${key}`);
  const expectedBadges = [
    [0, 'feat', 'feat(api)', '新增线路'],
    [1, 'fix', undefined, '修复线路'],
    [3, 'polish', 'polish(mcp-app)', '新增历史摘要'],
  ];
  for (const [index, type, hint, subject] of expectedBadges) {
    const card = cards()[index];
    const [badge] = byClass(card, 'ctype');
    const [heading] = byClass(card, 'card-title');
    assert.ok(badge.classList.contains(type));
    assert.equal(badge.textContent, type);
    assert.equal(badge.title, hint);
    assert.equal(heading.textContent, subject);
    assert.equal(heading.title, tasks[index].title ?? tasks[index].label);
  }
  assert.equal(byClass(cards()[4], 'ctype')[0].textContent, 'task');
  assert.equal(byClass(cards()[4], 'card-title')[0].textContent, tasks[4].label);

  for (const [key, expected] of [
    ['waiting_for_approval', ['job-waiting']],
    ['running', ['job-running', 'job-queued']],
    ['completed', ['job-completed']],
    ['failed', ['job-failed']],
    ['cancelled', ['job-cancelled']],
  ]) {
    const button = tab(key);
    button.focus();
    button.fire('click');
    assert.equal(tab(key).getAttribute('aria-pressed'), 'true');
    assert.equal(tab('all').getAttribute('aria-pressed'), 'false');
    assert.equal(app.document.activeElement, tab(key));
    assert.deepEqual(ids(), expected);
  }
  tab('all').fire('click');
  assert.equal(byClass(tab('all'), 'seg-count')[0].textContent, '6');
  assert.equal(tab('queued'), undefined);
  assert.equal(tab('running').textContent, '进行中2');
  assert.ok(byClass(tab('running'), 'seg-count')[0].classList.contains('tone-info'));
  assert.ok(byClass(tab('waiting_for_approval'), 'seg-count')[0].classList.contains('tone-warn'));
  assert.equal(input().placeholder, '搜索任务标题、ID 或摘要…');
  assert.equal(input().getAttribute('aria-label'), '搜索任务标题、ID 或摘要');

  function search(query, expected) {
    const field = input();
    field.focus();
    field.value = query;
    field.setSelectionRange(1, 2, 'backward');
    field.fire('input');
    assert.deepEqual(ids(), expected);
    assert.equal(app.document.activeElement, input());
    assert.equal(input().value, query);
    assert.deepEqual([input().selectionStart, input().selectionEnd, input().selectionDirection], [1, 2, 'backward']);
  }

  search('新增', ['job-waiting', 'job-completed']);
  search('job-QUEUED', ['job-queued']);
  search('  TIMEOUT ', ['job-running', 'job-failed']);
  tab('failed').focus();
  tab('failed').fire('click');
  assert.deepEqual(ids(), ['job-failed']);
  search('worker', []);
  const [empty] = byClass(app.root, 'dashboard-empty');
  assert.equal(empty.firstChild.textContent, '当前筛选条件下没有任务。');
  assert.equal(empty.firstChild.getAttribute('role'), 'status');
  const clearFilters = app.button('清空筛选');
  clearFilters.focus();
  clearFilters.fire('click');
  assert.equal(tab('all').getAttribute('aria-pressed'), 'true');
  assert.equal(input().value, '');
  assert.equal(app.document.activeElement, input());
  assert.deepEqual(ids(), tasks.map(task => task.task_id));
  assert.equal(app.button('清空筛选'), undefined);
  search('worker', ['job-running']);

  input().focus();
  input().setSelectionRange(3, 3, 'none');
  [...app.intervals.values()].find(timer => timer.ms === 3000).fn();
  await app.flush();
  assert.deepEqual(ids(), ['job-running']);
  assert.equal(input().value, 'worker');
  assert.equal(app.document.activeElement, input());
  assert.deepEqual([input().selectionStart, input().selectionEnd], [3, 3]);
  input().value = '';
  input().fire('input');
  assert.deepEqual(ids(), tasks.map(task => task.task_id));

  const composing = input();
  composing.fire('compositionstart');
  composing.value = '历史';
  composing.fire('input', { isComposing: true });
  [...app.intervals.values()].find(timer => timer.ms === 3000).fn();
  await app.flush();
  assert.equal(input(), composing);
  assert.equal(app.document.activeElement, composing);
  assert.equal(ids().length, tasks.length);
  composing.fire('compositionend');
  await app.afterFallbackDelay();
  assert.deepEqual(ids(), ['job-completed']);
  assert.equal(app.document.activeElement, input());
});

test('Dashboard keeps the global empty state free of the clear filters action', async () => {
  const app = mcpHarness(bundle, {}, { dashboardTasks: [] });
  await app.flush();
  app.result({ view: 'dashboard', tasks: [] });
  await app.flush();
  const [search] = byClass(app.root, 'search-input');
  search.value = '不存在';
  search.fire('input');
  assert.match(byClass(app.root, 'dashboard-empty')[0].textContent, /当前没有 CLI 任务/);
  assert.equal(app.button('清空筛选'), undefined);
});

test('Dashboard hides empty secondary filters unless selected and sums the server active counts', async () => {
  const queued = { task_id: 'queued', status: 'queued' };
  const app = mcpHarness(bundle, queued);
  const segments = () => byClass(app.root, 'seg-tab');
  const labels = () => segments().map(button => button.textContent);
  const core = ['全部5', '待审批0', '进行中5', '已完成0'];
  const counts = { total: 5, queued: 3, running: 2, waiting_for_approval: 0, completed: 0, failed: 0, cancelled: 0 };
  await app.flush();
  app.result({ view: 'dashboard', tasks: [queued], counts });
  await app.flush();
  assert.deepEqual(labels(), core);
  assert.equal(byClass(segments()[1], 'seg-count')[0].classList.contains('tone-warn'), false);

  for (const [status, label] of [['failed', '失败'], ['cancelled', '已取消']]) {
    app.result({ view: 'dashboard', tasks: [queued, { task_id: status, status }], counts: { ...counts, total: 6, [status]: 1 } });
    await app.flush();
    const button = segments().at(-1);
    assert.equal(button.textContent, label + '1');
    button.focus();
    button.fire('click');
    assert.equal(byClass(app.root, 'history-row').length, 1);

    app.result({ view: 'dashboard', tasks: [queued], counts });
    await app.flush();
    assert.deepEqual(labels(), [...core, label + '0']);
    const selected = segments().at(-1);
    assert.equal(selected.getAttribute('aria-pressed'), 'true');
    assert.equal(app.document.activeElement, selected);
    assert.equal(byClass(app.root, 'history-row').length, 0);
    segments()[0].fire('click');
    assert.deepEqual(labels(), core);
  }
});

test('Dashboard refreshes on visibility restore when loaded with auto-refresh enabled', async () => {
  const task = { task_id: 'running-task', status: 'running' };
  const app = mcpHarness(bundle, task);
  await app.flush();
  app.setHidden(true);
  app.setHidden(false);
  await app.flush();
  assert.equal(app.intervals.size, 0);
  assert.deepEqual(app.outgoing, []);

  app.result({ view: 'dashboard', tasks: [task] });
  await app.flush();
  app.setHidden(true);
  const [poll] = app.intervals.values();
  poll.fn();
  await app.flush();
  assert.deepEqual(app.outgoing, []);

  app.setHidden(false);
  await app.flush();
  assert.deepEqual(app.outgoing, ['app_list_tasks']);

  app.button('实时同步').fire('click');
  app.setHidden(true);
  app.setHidden(false);
  await app.flush();
  assert.deepEqual(app.outgoing, ['app_list_tasks']);
});

test('Active briefs refresh on visibility restore', async () => {
  for (const status of ['running', 'queued', 'completed']) {
    const task = { task_id: 'visibility-brief', status };
    const app = mcpHarness(bundle, task);
    await app.flush();
    app.result({ view: 'brief', task });
    await app.flush();
    app.setHidden(true);
    await app.flush();
    assert.deepEqual(app.outgoing, []);

    app.setHidden(false);
    await app.flush();
    assert.deepEqual(app.outgoing, status === 'completed' ? [] : ['app_get_task_brief']);
  }
});

function fireBubblingEvent(target, name, props) {
  // The shared DOM stub dispatches to one element at a time.
  let event = { target, ...props };
  for (let node = target; node && !event.propagationStopped; node = node.parent) {
    event = node.fire(name, event);
  }
  return event;
}

test('Approval escalation reason is prominent in Brief and Dashboard and stays in the approval record', async () => {
  const reason = '策略需人工复核：\n请确认变更是否符合发布要求。';
  const approval = { approval_id: 'approval-reason', status: 'pending', is_pending: true, escalation_reason: `  ${reason}  ` };
  const task = {
    task_id: 'pending-escalation', status: 'waiting_for_approval', approval, ai_review: null,
    final_message: '已准备好变更',
  };
  const completed = { ...task, task_id: 'completed-escalation', status: 'completed',
    approval: { ...approval, status: 'approved', is_pending: false } };
  const app = mcpHarness(bundle, task);
  await app.flush();

  app.result({ view: 'brief', task });
  await app.flush();
  const [spotlight] = byClass(app.root, 'spotlight');
  assert.equal(byClass(spotlight, 'card-title')[0].textContent, '需要审批');
  const [callout] = byClass(spotlight, 'escalation-callout');
  assert.equal(callout.textContent.trim(), `转人工原因： ${reason}`);
  assert.equal(callout.getAttribute('role'), 'alert');
  assert.ok(callout.classList.contains('warn'));
  assertLineIcon(byClass(callout, 'escalation-icon')[0].firstChild);

  app.result({ view: 'brief', task: completed });
  await app.flush();
  const [strip] = byClass(app.root, 'approval-resolved-strip');
  assert.equal(byClass(app.root, 'spotlight').length, 0);
  assert.equal(byClass(strip, 'approval-evidence')[0].textContent, `转人工原因：${reason}`);
  assert.equal(strip.textContent, `转人工原因：${reason}`);
  assert.equal(byClass(app.root, 'approval-stamp').length, 1);

  app.result({ view: 'dashboard', tasks: [task, completed] });
  await app.flush();
  const [pendingCard, completedCard] = byClass(app.root, 'task-card');
  const [bar] = byClass(pendingCard, 'task-escalation-reason');
  assert.equal(pendingCard.children[2], bar);
  assert.ok(bar.classList.contains('tone-warn'));
  assert.equal(bar.textContent.trim(), `转人工原因： ${reason}`);
  assertLineIcon(byClass(bar, 'task-escalation-icon')[0].firstChild);
  assert.equal(bar.title, `转人工原因：${reason}`);
  assert.equal(byClass(pendingCard, 'task-excerpt')[0].textContent, task.final_message);
  assert.equal(byClass(completedCard, 'task-escalation-reason').length, 0);
  assert.equal(byClass(completedCard, 'task-excerpt')[0].textContent, '策略需人工复核： 请确认变更是否符合发布要求。');
});

test('Brief and Dashboard explain manual approval and avoid duplicate Dashboard summaries', async () => {
  const reason = '未启用自动审查，需人工审阅变更并决定是否合并';
  const fallback = '等待人工审阅变更并决定是否合并';
  const approval = { approval_id: 'approval-manual', status: 'pending', is_pending: true };
  const task = {
    task_id: 'pending-manual', status: 'waiting_for_approval', approval, final_message: ` ${reason} `,
  };
  const app = mcpHarness(bundle, task);
  await app.flush();
  for (const [record, text, excerpt] of [
    [task, fallback, task.final_message],
    [{ ...task, cli_spec: { prompt: '执行摘要' } }, reason, '执行摘要'],
    [{ ...task, cli_spec: { auto_review: true } }, fallback, task.final_message],
    [{ ...task, cli_spec: { auto_review: true, review_policy: { enabled: false } } }, reason, undefined],
    [{ ...task, cli_spec: { auto_review: false, prompt: reason } }, reason, undefined],
    [{ ...task, cli_spec: { auto_review: false }, approval: { ...approval, checkpoint_round: 2 } },
      '已回退至第 2 轮检查点，等待人工审阅并决定是否合并', task.final_message],
  ]) {
    app.result({ view: 'brief', task: record });
    await app.flush();
    const [spotlight] = byClass(app.root, 'spotlight');
    const [callout] = byClass(spotlight, 'escalation-callout');
    assert.ok(callout.classList.contains('is-manual'));
    assert.equal(callout.classList.contains('info'), false);
    assert.equal(callout.textContent.trim(), `待审批原因： ${text}`);
    assertLineIcon(byClass(callout, 'escalation-icon')[0].firstChild);
    assert.equal(callout.getAttribute('role'), undefined);

    app.result({ view: 'dashboard', tasks: [record] });
    await app.flush();
    const [card] = byClass(app.root, 'task-card');
    const [bar] = byClass(card, 'task-escalation-reason');
    assert.ok(bar.classList.contains('is-manual'));
    assert.equal(bar.classList.contains('tone-info'), false);
    assert.equal(bar.textContent.trim(), `待审批原因： ${text}`);
    assertLineIcon(byClass(bar, 'task-escalation-icon')[0].firstChild);
    assert.equal(byClass(card, 'task-excerpt')[0]?.textContent, excerpt);
  }
});

test('Brief preserves explicit escalation alongside existing gate and merge warnings', async () => {
  const approval = { approval_id: 'approval-warning', status: 'pending', is_pending: true };
  const task = { task_id: 'pending-warning', status: 'waiting_for_approval', approval };
  const app = mcpHarness(bundle, task);
  await app.flush();
  for (const [fields, warning, reason] of [
    [{ approval: { ...approval, review_bypassed: true, missing_gates: ['host_verification', 'ai_review'] } },
      'review-gate-warning', '被前置策略拦截，尚未完成：宿主机验证、AI 审查'],
    [{ merge_error: '  合并冲突  ' }, 'merge-failure', '合并失败：合并冲突'],
  ]) {
    const record = { ...task, ...fields };
    app.result({ view: 'brief', task: record });
    await app.flush();
    const [spotlight] = byClass(app.root, 'spotlight');
    assert.equal(byClass(spotlight, warning).length, 1);
    assert.equal(byClass(spotlight, 'escalation-callout').length, 0);

    app.result({ view: 'dashboard', tasks: [record] });
    await app.flush();
    assert.equal(byClass(app.root, 'task-escalation-reason')[0].textContent.trim(), `转人工原因： ${reason}`);

    app.result({ view: 'brief', task: {
      ...record, approval: { ...record.approval, escalation_reason: '  ' },
      rounds: [{ round: 1, ai_review: { escalation_reason: '本轮需人工判断' } }],
      ai_review: { escalation_reason: '任务级原因' },
    } });
    await app.flush();
    const [explicitSpotlight] = byClass(app.root, 'spotlight');
    assert.equal(byClass(explicitSpotlight, warning).length, 1);
    assert.equal(byClass(explicitSpotlight, 'escalation-callout')[0].textContent.trim(), '转人工原因： 本轮需人工判断');
  }
});

test('Standalone dashboard opens briefs from the whole card with mouse or keyboard', async () => {
  const year = new Date().getFullYear();
  const createdAt = new Date(year, 0, 2, 0, 4, 5).getTime() / 1000;
  const updatedAt = createdAt + 60;
  const tasks = ['waiting_for_approval', 'running', 'queued', 'completed', 'failed', 'cancelled'].map(status => ({
    task_id: status, label: `任务 ${status}`, kind: 'cli_exec', status, created_at: createdAt,
    cli_spec: { role: 'coder', model: 'example-coder', effort: 'high', prompt: '执行摘要' },
  }));
  const [waiting, running, , completed, failed, cancelled] = tasks;
  Object.assign(waiting, {
    title: '这是一段可能超过两行的任务标题，用来确认悬停时仍能看到完整的标题。'.repeat(3),
    created_at: new Date(year - 1, 11, 31, 23, 59, 58).getTime() / 1000,
    updated_at: updatedAt, worktree_branch: 'task/card-metadata', rework_count: 3,
    approval: { approval_id: 'approval', status: 'pending', is_pending: true, changed_files: ['a.txt', 'b.txt'] },
    usage: { total: { input_tokens: 1_100_000, output_tokens: 100_000, cache_hit_rate: 0.95, duration_sec: 60 } },
  });
  running.live_activity = { phase: 'coding', phase_started_at: updatedAt };
  Object.assign(completed, {
    title: 'polish(mcp-app): 优化历史列表',
    final_message: [
      '  ## **【通过】**',
      '- 更新 [`src/main.ts`](https://example.test/src_(new)/main.ts)',
      '  1. __核对__ <内容>',
      '| 检查 | 结果 |',
      '| :--- | ---: |',
      '| [单测](/results) |   通过 |',
    ].join('\r\n'),
    approval: { changed_files: ['a', 'b', 'c', 'd', 'e'] },
    rounds: [{ changed_files: ['older'] }],
  });
  Object.assign(failed, {
    worktree_path: '/worktree',
    rounds: [{ changed_files: ['old'] }, { changed_files: ['latest-a', 'latest-b'] }],
  });
  Object.assign(cancelled, {
    thread_id: 'thread',
    approval: { changed_files: [] },
    rounds: [{ changed_files: ['past'] }],
  });
  const briefRequests = [];
  const app = mcpHarness(bundle, waiting, {
    dashboardTasks: tasks,
    getBrief(args) {
      briefRequests.push({ ...args });
      return { view: 'brief', task: tasks.find(task => task.task_id === args.task_id) };
    },
  });
  await app.flush();
  await app.afterFallbackDelay();
  const findCards = () => byClass(app.root, 'task-card');
  const cards = findCards();
  assert.deepEqual(byClass(app.root, 'section-label').map(label => label.textContent), [
    '待审批 · 1', '进行中 · 2', '历史记录 · 3',
  ]);
  assert.equal(byClass(app.root, 'count-badge').length, 0);
  assert.equal(cards.length, tasks.length);
  for (const [index, card] of cards.entries()) {
    const task = tasks[index];
    assert.equal(card.tag, 'article');
    assert.ok(card.classList.contains('card-clickable'));
    const [link] = byClass(card, 'task-open');
    assert.equal(card.getAttribute('role'), undefined);
    assert.equal(link.getAttribute('role'), 'link');
    assert.equal(link.tabIndex, 0);
    assert.equal(link.parent.tag, 'h3');
    assert.equal(card.title, undefined);
    assert.equal(card.getAttribute('title'), undefined);
    assert.equal(link.getAttribute('aria-label'),
      (task === waiting ? '打开任务简报：' : '查看任务详情：') + (task.title || task.label));
    assert.equal(byClass(card, 'task-title-btn').length, 0);
    const history = index >= 3;
    assert.equal(card.classList.contains('is-focus'), !history);
    assert.equal(card.classList.contains('history-row'), history);
    const [heading] = byClass(card, 'card-title');
    const [time] = byClass(card, 'task-meta-time');
    assert.equal(heading.tag, 'h3');
    assert.equal(heading.textContent, task === completed ? '优化历史列表' : task.title || task.label);
    assert.equal(heading.title, task.title || task.label);
    if (!history) {
      const [titleRow] = byClass(card, 'task-title-row');
      const [chevron] = byClass(card, 'task-title-chevron');
      assert.deepEqual(titleRow.children, [heading, chevron]);
      assertLineIcon(chevron.firstChild);

      const [subrow] = byClass(card, 'task-card-subrow');
      const details = [...subrow.children];
      const status = details.shift();
      assert.ok(status.classList.contains('pill') && status.classList.contains('status-pill'));
      assert.equal(status.classList.contains('is-live'), task === running || task.status === 'queued');
      if (task === running) {
        const clock = details.shift();
        assert.equal(status.textContent, 'Coder 编码中');
        assert.ok(clock.classList.contains('phase-clock'));
        assert.equal(clock.dataset.phaseStartedAt, String(updatedAt));
      }
      const [taskId] = byClass(card, 'task-id');
      assert.deepEqual(details, [taskId, time]);
      assert.equal(taskId.textContent, task.task_id);
    } else {
      const [status, main] = card.children;
      const [meta] = byClass(card, 'history-meta');
      assert.deepEqual(card.children, [status, main, ...byClass(card, 'task-card-actions'), meta]);
      assert.equal(status.getAttribute('aria-label'), ['已完成', '失败', '已取消'][index - 3]);
      assertLineIcon(status.firstChild);
      const [summary] = byClass(card, 'task-excerpt');
      assert.deepEqual(main.children, [...byClass(card, 'ctype'), heading, summary]);
      assert.equal(summary.textContent, task === completed ? '【通过】 更新 src/main.ts 核对 <内容> 检查 结果 单测 通过' : '执行摘要');
      assert.equal(summary.children.length, 0);
      assert.equal(byClass(card, 'task-title-chevron').length, 0);
      assert.equal(byClass(card, 'task-id').length, 0);
      const files = byClass(meta, 'history-files');
      assert.deepEqual(files.map(node => node.textContent), task === completed ? ['5 文件'] : task === failed ? ['2 文件'] : []);
      assert.deepEqual(meta.children, [...files, time]);
    }
    assert.equal(time.textContent, task === waiting ? `${year - 1}-12-31 23:59` : '01-02 00:04');
    assert.equal(time.title, task === waiting ? `${year - 1}-12-31 23:59:58` : `${year}-01-02 00:04:05`);
    assert.equal(byClass(card, 'task-meta').length, 0);
    assert.equal(byClass(card, 'usage-badge').length, 0);
    assert.doesNotMatch(card.textContent, /gpt-6\.2-sol|task\/card-metadata|返工 #3|2 个文件|1\.2m tok/);
    assert.equal(byClass(card, 'task-progress').length, 0);
    const buttons = descendants(card).filter(node => node.tag === 'button');
    const [actions] = byClass(card, 'task-card-actions');
    const canRecover = task.status === 'failed' || task.status === 'cancelled';
    const canStop = task.status === 'queued' || task.status === 'running';
    assert.deepEqual(buttons.map(button => button.textContent.trim()),
      canRecover ? ['重新执行', '继续执行'] : canStop ? ['停止并取消'] : []);
    assert.ok(buttons.every(button => button.type === 'button'));
    assert.deepEqual(actions?.children, canRecover || canStop ? buttons : undefined);
  }

  const modifiers = [{ metaKey: true }, { ctrlKey: true }, { shiftKey: true }, { altKey: true }];
  for (const props of [...modifiers, { button: 1 }, { button: 2 }]) {
    fireBubblingEvent(cards[0], 'click', { button: 0, ...props });
  }
  for (const props of [...modifiers, { repeat: true }]) {
    assert.equal(fireBubblingEvent(cards[0], 'keydown', { key: 'Enter', ...props }).defaultPrevented, undefined);
  }
  assert.equal(cards[0].fire('keydown', { key: 'Tab' }).defaultPrevented, undefined);
  await app.flush();
  assert.deepEqual(app.outgoing, ['app_list_tasks']);

  const activations = [
    ...['task-card', 'task-card-head', 'card-title', 'task-card-subrow', 'task-id', 'task-meta-time', 'task-escalation-reason', 'task-excerpt']
      .map(part => ({ part })),
    { key: 'Enter' },
    { key: ' ' },
  ];
  for (const { part, key } of activations) {
    const before = briefRequests.length;
    const [card] = findCards();
    if (part) {
      const [target] = byClass(card, part);
      assert.ok(target, part);
      fireBubblingEvent(target, 'click', { button: 0 });
    } else {
      byClass(card, 'task-open')[0].focus();
      const event = fireBubblingEvent(app.document.activeElement, 'keydown', { key });
      assert.equal(event.defaultPrevented, true);
    }
    await app.flush();
    assert.deepEqual(briefRequests.slice(before), [{ task_id: waiting.task_id, approval_id: 'approval' }]);
    assert.ok(app.button('批准并合并'));
    app.button('返回控制塔').fire('click');
    await app.flush();
  }

  const [list] = byClass(app.root, 'history-list');
  assert.deepEqual(list.children, findCards().slice(3));
  assert.equal(new Set(list.children.map(card => byClass(card, 'history-status')[0].firstChild.firstChild.getAttribute('d'))).size, 3);

  app.button('折叠').focus();
  app.button('折叠').fire('click');
  assert.equal(app.button('展开').getAttribute('aria-expanded'), 'false');
  assert.equal(app.document.activeElement, app.button('展开'));
  assert.equal(byClass(app.root, 'history-list')[0].hidden, true);
  assert.equal(byClass(app.root, 'history-row').length, 0);
  app.button('展开').fire('click');
  assert.equal(app.button('折叠').getAttribute('aria-expanded'), 'true');

  for (const [id, trigger] of [['running', 'click'], ['completed', 'click'], ['failed', 'Enter'], ['cancelled', ' ']]) {
    const before = briefRequests.length;
    const card = findCards().find(node => node.dataset.taskId === id);
    if (trigger === 'click') {
      fireBubblingEvent(byClass(card, 'task-excerpt')[0], 'click', { button: 0 });
    } else {
      byClass(card, 'task-open')[0].focus();
      const event = fireBubblingEvent(app.document.activeElement, 'keydown', { key: trigger });
      assert.equal(event.defaultPrevented, true);
    }
    await app.flush();
    assert.deepEqual(briefRequests.slice(before), [{ task_id: id }]);
    app.button('返回控制塔').fire('click');
    await app.flush();
  }
});

test('Dashboard omits redundant IDs, shows a dash for unavailable creation dates, and keeps non-CLI progress', async () => {
  const tasks = [
    { task_id: 'mock-task', kind: 'mock', status: 'running', progress: 0.35, updated_at: 1_700_000_000 },
    { task_id: 'same-label', label: 'same-label', status: 'completed', created_at: null },
    { task_id: 'invalid-date', status: 'failed', kind: 'mock', created_at: Number.MAX_VALUE },
  ];
  const app = mcpHarness(bundle, tasks[0]);
  await app.flush();
  app.result({ view: 'dashboard', tasks });
  await app.flush();

  const cards = byClass(app.root, 'task-card');
  assert.deepEqual(cards.map(card => byClass(card, 'card-title')[0].textContent), tasks.map(task => task.task_id));
  for (const card of cards) {
    assert.equal(byClass(card, 'card-title')[0].title, card.dataset.taskId);
    const [metadata] = byClass(card, card.classList.contains('history-row') ? 'history-meta' : 'task-card-subrow');
    const [time] = byClass(card, 'task-meta-time');
    assert.deepEqual(metadata.children, [...byClass(card, 'status-pill'), time]);
    assert.equal(time.textContent, '-');
    assert.equal(time.title, '');
  }
  const [progress] = byClass(cards[0], 'task-progress');
  assert.equal(byClass(progress, 'progress-wrap')[0].getAttribute('aria-valuenow'), '35');
});

test('Dashboard groups visible history by local day and supplies role badges for plain titles', async () => {
  const now = new Date();
  const day = offset => new Date(now.getFullYear(), now.getMonth(), now.getDate() + offset).getTime() / 1000;
  const tasks = [
    { task_id: 'older', label: '整理归档', created_at: day(-2) },
    { task_id: 'review-title', label: 'review: 今日复核', created_at: day(0) },
    { task_id: 'invalid', label: 'Research earlier results', created_at: Infinity },
    { task_id: 'research-role', label: '整理调研结果', cli_spec: { role: 'researcher' }, created_at: day(0) - 1 },
    { task_id: 'review-role', label: '今日检查', cli_spec: { role: 'reviewer' }, created_at: day(0) },
    { task_id: 'no-date', label: 'Reviewer report', created_at: null },
    { task_id: 'commit', label: 'feat(ui): 今日更新', cli_spec: { role: 'reviewer' }, created_at: day(0) },
  ].map(task => ({ ...task, status: 'completed' }));
  const app = mcpHarness(bundle, tasks[0]);
  await app.flush();
  app.result({ view: 'dashboard', tasks });
  await app.flush();

  const history = () => byClass(app.root, 'history-list')[0];
  assert.deepEqual(history().children.map(node => node.dataset.taskId ?? node.textContent), [
    '今天', 'review-title', 'review-role', 'commit', '昨天', 'research-role', '更早', 'older', 'invalid', 'no-date',
  ]);
  for (const divider of byClass(history(), 'history-date-divider')) {
    assert.equal(divider.getAttribute('tabindex'), undefined);
    assert.equal(divider.handlers.click, undefined);
  }
  const rows = () => byClass(history(), 'history-row');
  assert.deepEqual(rows().map(row => byClass(row, 'ctype')[0].className), [
    'ctype review', 'ctype review', 'ctype feat', 'ctype research', 'ctype task', 'ctype research', 'ctype review',
  ]);
  assert.ok(rows().every(row => byClass(row, 'task-open')[0].tabIndex === 0));
  assert.equal(byClass(rows()[0], 'card-title')[0].textContent, '今日复核');

  const [input] = byClass(app.root, 'search-input');
  input.value = '今日';
  input.fire('input');
  assert.equal(byClass(history(), 'history-date-divider').length, 0);
  assert.deepEqual(rows().map(row => row.dataset.taskId), ['review-title', 'review-role', 'commit']);
});

test('Dashboard slash focuses visible search and Escape clears or blurs it', async () => {
  const tasks = [
    { task_id: 'matched', label: '修复超时', status: 'completed' },
    { task_id: 'other', label: '整理目录', status: 'completed' },
  ];
  const app = mcpHarness(bundle, tasks[0]);
  await app.flush();
  app.result({ view: 'dashboard', tasks });
  await app.flush();

  const input = () => byClass(app.root, 'search-input')[0];
  const [kbd] = byClass(app.root, 'search-kbd');
  assert.equal(kbd.tag, 'kbd');
  assert.equal(kbd.textContent, '/');
  const slash = (props = {}) => {
    const event = { key: '/', preventDefault() { this.defaultPrevented = true; }, ...props };
    app.document.keydown(event);
    return event.defaultPrevented;
  };

  const refresh = byClass(app.root, 'refresh-action')[0];
  refresh.focus();
  for (const modifier of ['ctrlKey', 'metaKey', 'altKey', 'isComposing']) {
    assert.equal(slash({ [modifier]: true }), undefined);
    assert.equal(app.document.activeElement, refresh);
  }
  for (const tag of ['input', 'textarea', 'select', 'div']) {
    const editable = app.root.appendChild(app.document.createElement(tag));
    if (tag === 'div') editable.isContentEditable = true;
    editable.focus();
    assert.equal(slash(), undefined);
    assert.equal(app.document.activeElement, editable);
    editable.remove();
  }
  refresh.focus();
  input().parent.hidden = true;
  assert.equal(slash(), undefined);
  input().parent.hidden = false;
  input().style.visibility = 'hidden';
  assert.equal(slash(), undefined);
  input().style.visibility = 'visible';
  assert.equal(slash(), true);
  assert.equal(app.document.activeElement, input());
  const focused = input();
  focused.value = '/';
  focused.fire('input', { inputType: 'insertText' });
  assert.equal(input(), focused);
  assert.equal(input().value, '');
  assert.equal(byClass(app.root, 'history-row').length, 2);
  assert.equal(slash(), undefined);

  refresh.focus();
  assert.equal(slash(), true);
  app.runFrame();
  input().value = '/';
  input().fire('input', { inputType: 'insertText' });
  assert.equal(input().value, '/');
  assert.equal(byClass(app.root, 'history-row').length, 0);

  input().value = '超时';
  input().fire('input');
  assert.equal(byClass(app.root, 'history-row').length, 1);
  assert.equal(input().fire('keydown', { key: 'Escape' }).defaultPrevented, true);
  assert.equal(input().value, '');
  assert.equal(byClass(app.root, 'history-row').length, 2);
  assert.equal(app.document.activeElement, input());
  assert.equal(input().fire('keydown', { key: 'Escape' }).defaultPrevented, true);
  assert.equal(app.document.activeElement, app.document.body);
  assert.deepEqual(app.listenerRegistrations.filter(name => name === 'keydown'), ['keydown']);

  app.result({ view: 'brief', task: tasks[0] });
  await app.flush();
  assert.equal(input(), undefined);
  assert.equal(slash(), undefined);
});

test('Dashboard CSS keeps history times aligned and moves recovery actions below on narrow screens', () => {
  const css = html.match(/<style>([\s\S]+?)<\/style>/)[1];
  assert.match(css, /\.history-row\s*\{[^}]*grid-template-columns:\s*18px minmax\(0, 1fr\) auto;/);
  assert.match(css, /\.history-main\s*\{[^}]*display:\s*flex;[^}]*align-items:\s*center;/);
  assert.match(css, /\.history-main \.card-title, \.history-main \.task-excerpt\s*\{[^}]*text-overflow:\s*ellipsis;[^}]*white-space:\s*nowrap;/);
  assert.match(css, /\.history-meta \.task-meta-time\s*\{[^}]*min-width:\s*11ch;[^}]*text-align:\s*end;/);
  assert.match(css, /\.history-main \.card-title\s*\{[^}]*-webkit-line-clamp:\s*2;[^}]*white-space:\s*normal;/);
  assert.match(css, /\.history-row > \.history-meta\s*\{\s*grid-area:\s*2 \/ 2;/);
  assert.match(css, /\.history-row > \.task-card-actions\s*\{[^}]*grid-area:\s*3 \/ 2;[^}]*justify-content:\s*flex-start;/);
  assert.match(css, /\.history-row:is\(:hover, :focus-within\)\s*\{\s*background:\s*var\(--surface-hover\);/);
  assert.match(css, /\bbody\s*\{[^}]*font-variant-numeric: tabular-nums;/);
  assert.match(css, /\.seg-count\s*\{[^}]*font-variant-numeric: tabular-nums;/);
  assert.match(css, /\.seg-tab\[aria-pressed="true"\], \.brief-rounds \.chip-btn\.active\s*\{\s*box-shadow: var\(--rim\), 0 1px 2px light-dark\(/);
});

test('Dashboard shows a relative path for the current edit and still finds the full path in search', async () => {
  const worktree_path = '/repo/runtime/worktrees/task-001';
  const target = `${worktree_path}/src/main.ts`;
  const summary = `修改文件 ${target}`;
  const task = { task_id: 'live-dashboard-path', kind: 'cli_exec', status: 'running', worktree_path,
    live_activity: { phase: 'coding', current_action: summary, recent: [{ summary, target, kind: 'edit' }] } };
  const app = mcpHarness(bundle, task);
  await app.flush();
  app.result({ view: 'dashboard', tasks: [task] });
  await app.flush();
  const [excerpt] = byClass(app.root, 'live-action');
  assert.equal(excerpt.textContent, '修改文件 src/main.ts');
  assert.equal(excerpt.title, summary);
  const [search] = byClass(app.root, 'search-input');
  search.value = '/repo/runtime';
  search.fire('input');
  assert.equal(byClass(app.root, 'task-card').length, 1);
});

test('Dashboard translates known history reasons and keeps other error messages', async () => {
  const cases = [
    ['cancelled', 'approval_rejected', '已拒绝合并'],
    ['failed', 'approval_expired', '审批已过期'],
    ['cancelled', 'cancelled_by_user', '已手动取消'],
    ['failed', 'approval_rejected: backend unavailable', 'approval_rejected: backend unavailable'],
  ];
  const tasks = cases.map(([status, error], index) => ({ task_id: `history-reason-${index}`, status, error }));
  const app = mcpHarness(bundle, tasks[0]);
  await app.flush();
  app.result({ view: 'dashboard', tasks });
  await app.flush();

  const rows = byClass(app.root, 'history-row');
  assert.deepEqual(rows.map(row => byClass(row, 'task-excerpt')[0].textContent), cases.map(([, , text]) => text));
});

test('Dashboard translates review report fields while keeping the report and existing search terms', async () => {
  const legacy = '结论。 `verdict="rework"`, risk_level="medium", tests_passed=false。发现缺陷。';
  const tasks = [
    { task_id: 'legacy-review', label: 'review: 历史任务', final_message: legacy },
    { task_id: 'structured-review', cli_spec: { role: 'reviewer' }, final_message: '检查完成。',
      ai_review: { verdict: 'rework', risk_level: 'high', tests_passed: false },
      rounds: [{ ai_review: { verdict: 'approve', risk_level: 'low', tests_passed: true } }] },
    { task_id: 'other-task', label: '文档示例', final_message: legacy },
  ].map(task => ({ ...task, status: 'completed' }));
  const app = mcpHarness(bundle, tasks[0]);
  await app.flush();
  app.result({ view: 'dashboard', tasks });
  await app.flush();
  const summaries = () => byClass(app.root, 'task-excerpt').map(node => node.textContent);
  assert.deepEqual(summaries(), [
    '结论。 建议返工 · 中风险 · 测试真实性审查未通过。发现缺陷。',
    '建议批准 · 低风险 · 测试真实性审查通过 · 检查完成。',
    legacy.replaceAll('`', ''),
  ]);
  const [search] = byClass(app.root, 'search-input');
  search.value = '测试真实性审查未通过';
  search.fire('input');
  assert.equal(summaries().length, 1);
  search.value = 'risk_level';
  search.fire('input');
  assert.equal(summaries().length, 2);
});

test('Dashboard recovery buttons handle clicks and keyboard activation without opening a brief', async () => {
  const tasks = [
    { task_id: 'failed', kind: 'cli_exec', status: 'failed', worktree_path: '/worktree' },
    { task_id: 'cancelled', kind: 'cli_exec', status: 'cancelled', thread_id: 'thread' },
  ];
  const requests = [];
  const app = mcpHarness(bundle, tasks[0], {
    dashboardTasks: tasks,
    recoverTask(name, args) {
      requests.push({ name, args: { ...args } });
      return { ok: true };
    },
  });
  await app.flush();
  app.result({ view: 'dashboard', tasks });
  await app.flush();

  for (const task of tasks) {
    for (const [label, name, args] of [
      ['重新执行', 'app_retry_task', { task_id: task.task_id }],
      ['继续执行', 'app_resume_task', { task_id: task.task_id, instruction: null }],
    ]) {
      for (const trigger of ['click', 'Enter', ' ']) {
        const card = byClass(app.root, 'task-card').find(node => node.dataset.taskId === task.task_id);
        const button = descendants(card).find(node => node.tag === 'button' && node.textContent.trim() === label);
        const before = app.outgoing.length;
        // Check the card's own guard even if an inner click reaches it.
        card.fire('click', { target: button, button: 0 });
        if (trigger !== 'click') {
          const event = fireBubblingEvent(button, 'keydown', { key: trigger });
          assert.equal(event.defaultPrevented, undefined);
        }
        assert.deepEqual(app.outgoing.slice(before), []);
        // The stub needs an explicit click for the browser's native button activation.
        const click = fireBubblingEvent(button, 'click', { button: 0 });
        assert.equal(click.propagationStopped, true);
        await app.flush();
        assert.deepEqual(app.outgoing.slice(before), [name, 'app_list_tasks']);
        assert.deepEqual(requests.at(-1), { name, args });
        assert.equal(app.button('返回控制塔'), undefined);
        const [toast] = byClass(app.root, 'toast-banner');
        assert.match(toast.textContent, new RegExp(task.task_id));
        assert.equal(byClass(toast, 'toast-message')[0].getAttribute('role'), 'status');
      }
    }
  }

  const [dismiss] = byClass(app.root, 'toast-dismiss');
  dismiss.focus();
  dismiss.fire('click');
  assert.equal(byClass(app.root, 'toast-banner').length, 0);
  assert.equal(app.document.activeElement, byClass(app.root, 'refresh-action')[0]);
});

for (const [locale, stop, confirm, warning, stopping, done, cancelled] of [
  ['zh-CN', '停止并取消', '确认停止', '再次点击「确认停止」将中止当前任务。', '正在停止…', '任务已停止并取消。', '已取消'],
  ['en-US', 'Stop & Cancel', 'Confirm Stop', 'Click Confirm Stop to stop this task.', 'Stopping…', 'Task stopped and cancelled.', 'Cancelled'],
]) {
  for (const view of ['brief', 'dashboard']) {
    test(`${view} Stop and Cancel confirms before sending the app tool in ${locale}`, async () => {
      let task = { task_id: 'stop-me', label: 'Stop me', kind: 'cli_exec', status: view === 'brief' ? 'running' : 'queued' };
      let finish;
      const calls = [];
      const app = mcpHarness(bundle, task, {
        hostContext: { locale },
        getBrief: () => ({ view: 'brief', task }),
        getDashboard: () => ({ view: 'dashboard', tasks: [task] }),
        cancelTask(args) {
          calls.push({ ...args });
          return new Promise(resolve => { finish = resolve; });
        },
      });
      await app.flush();
      app.result(view === 'brief' ? { view, task } : { view, tasks: [task] });
      await app.flush();

      const button = app.button(stop);
      button.focus();
      assert.equal(fireBubblingEvent(button, 'click', { button: 0 }).propagationStopped, true);
      const armed = app.button(confirm);
      assert.equal(app.document.activeElement, armed);
      assert.equal(byClass(app.root, 'cancel-task-warning')[0].textContent, warning);
      assert.equal(armed.fire('keydown', { key: 'Enter', repeat: true }).defaultPrevented, true);
      assert.equal(armed.fire('keydown', { key: ' ', repeat: true }).defaultPrevented, true);
      assert.deepEqual(app.outgoing, []);

      assert.equal(fireBubblingEvent(armed, 'click', { button: 0 }).propagationStopped, true);
      await app.flush();
      assert.equal(app.button(stopping).disabled, true);
      app.button(stopping).fire('click');
      assert.deepEqual(app.outgoing, ['app_cancel_task']);
      assert.deepEqual(calls, [{ task_id: task.task_id }]);

      task = { ...task, status: 'cancelled' };
      finish({ ok: true, task });
      await app.flush();
      assert.deepEqual(app.outgoing, ['app_cancel_task', view === 'brief' ? 'app_get_task_brief' : 'app_list_tasks']);
      const status = view === 'brief' ? byClass(app.root, 'status-pill')[0].textContent
        : byClass(app.root, 'history-status')[0].getAttribute('aria-label');
      assert.equal(status, cancelled);
      assert.equal(byClass(app.root, 'toast-message')[0].textContent.trim(), done);
      assert.equal(app.button(stop), undefined);
      assert.equal(app.button(confirm), undefined);
      assert.equal(byClass(app.root, `${view}-header`).length, 1);
    });
  }
}

function mockDashboardSelection({ root, document, window }) {
  const query = root.querySelectorAll;
  root.querySelectorAll = selector => selector === '.task-card' ? byClass(root, 'task-card') : query(selector);
  root.contains = node => descendants(root).includes(node);
  const createElement = document.createElement;
  document.createElement = tag => {
    const element = createElement(tag);
    if (tag === 'article') {
      element.querySelector = selector => byClass(element, selector.slice(1))[0] ?? null;
    }
    if (tag === 'h3' || tag === 'span') {
      const { get, set } = Object.getOwnPropertyDescriptor(Object.getPrototypeOf(element), 'textContent');
      Object.defineProperty(element, 'textContent', {
        get,
        set(value) {
          set.call(this, value);
          if (!['task-open', 'task-id'].some(name => this.classList.contains(name))) return;
          const text = document.createTextNode(value);
          set.call(this, '');
          this.appendChild(text);
          text.parentElement = this;
        },
      });
    }
    return element;
  };
  const selection = {
    setBaseAndExtent(anchorNode, anchorOffset, focusNode, focusOffset) {
      assert.ok(root.contains(anchorNode) && root.contains(focusNode));
      Object.assign(this, { anchorNode, anchorOffset, focusNode, focusOffset });
    },
    toString() {
      if (!root.contains(this.anchorNode) || !root.contains(this.focusNode)) return '';
      const nodes = descendants(root);
      const text = node => node.nodeType === 3 ? node.textContent : '';
      const offsetInRoot = (node, offset) => {
        const preceding = nodes.slice(0, nodes.indexOf(node)).map(text).join('').length;
        const within = node.nodeType === 3 ? offset : node.childNodes.slice(0, offset).flatMap(descendants).map(text).join('').length;
        return preceding + within;
      };
      const anchor = offsetInRoot(this.anchorNode, this.anchorOffset);
      const focus = offsetInRoot(this.focusNode, this.focusOffset);
      return nodes.map(text).join('').slice(Math.min(anchor, focus), Math.max(anchor, focus));
    },
  };
  window.getSelection = () => selection;
  return selection;
}

test('Dashboard polling preserves title, title-to-chevron, and task ID selections while updating the cards', async () => {
  const task = { task_id: 'selection-task', label: '选中这段标题', kind: 'cli_exec', status: 'running' };
  const other = { ...task, task_id: 'other-task' };
  const app = mcpHarness(bundle, task, { dashboardTasks: [other, task] });
  const selection = mockDashboardSelection(app);
  await app.flush();
  await app.afterFallbackDelay();

  const taskCard = () => byClass(app.root, 'task-card').find(card => card.dataset.taskId === task.task_id);
  const pointNode = (field) => {
    const [element] = byClass(taskCard(), field === 'card-title' ? 'task-open' : field);
    return ['task-title-row', 'task-title-chevron', 'history-main'].includes(field) ? element : element.firstChild;
  };
  const cases = [
    { field: 'card-title', anchor: 1, focus: 4, selected: '中这段', status: 'waiting_for_approval' },
    { field: 'task-id', anchor: 9, focus: 1, selected: 'election', status: 'queued' },
    { field: 'card-title', endField: 'task-title-chevron', anchor: 4, focus: 1, selected: '标题', status: 'running' },
    { field: 'card-title', endField: 'task-title-row', anchor: 4, focus: 2, selected: '标题', status: 'running' },
    { field: 'card-title', anchor: 4, focus: 6, selected: '标题', status: 'completed' },
    { field: 'card-title', endField: 'history-main', anchor: 4, focus: 2, selected: '标题', status: 'failed' },
  ];
  for (const [index, { field, endField = field, anchor, focus, selected, status }] of cases.entries()) {
    byClass(taskCard(), 'task-open')[0].focus();
    const beforeAnchor = pointNode(field);
    const beforeFocus = pointNode(endField);
    selection.setBaseAndExtent(beforeAnchor, anchor, beforeFocus, focus);
    assert.equal(selection.toString(), selected);

    const poll = [...app.intervals.values()].find(timer => timer.ms === 3000);
    assert.ok(poll);
    task.status = status;
    if (endField !== 'history-main') task.final_message = `轮询更新 ${index + 1}`;
    poll.fn();
    await app.flush();

    const afterAnchor = pointNode(field);
    const afterFocus = pointNode(endField);
    assert.equal(app.document.activeElement, byClass(taskCard(), 'task-open')[0]);
    assert.notEqual(afterAnchor, beforeAnchor);
    assert.notEqual(afterFocus, beforeFocus);
    assert.equal(byClass(taskCard(), 'task-excerpt')[0].textContent, task.final_message);
    assert.equal(selection.toString(), selected, `selection after refresh for ${field} to ${endField}`);
    assert.equal(selection.anchorNode, afterAnchor);
    assert.equal(selection.focusNode, afterFocus);
    assert.equal(selection.anchorOffset, anchor);
    assert.equal(selection.focusOffset, focus);
    const target = afterFocus.nodeType === 3 ? afterFocus.parentElement : afterFocus;
    fireBubblingEvent(target, 'click', { button: 0 });
    for (const key of ['Enter', ' ']) {
      const event = fireBubblingEvent(taskCard(), 'keydown', { key });
      assert.equal(event.defaultPrevented, undefined);
    }
    assert.equal(selection.toString(), selected);
    await app.flush();
    assert.equal(app.button('返回控制塔'), undefined);
    assert.deepEqual(app.outgoing, Array(index + 2).fill('app_list_tasks'));
  }
});

test('A wait identified by the host or partial arguments bypasses the dashboard fallback', async () => {
  const task = { task_id: 'slow-task', label: '任务', status: 'running' };
  const hostContext = { toolInfo: { tool: { name: 'wait_cli_task', inputSchema: { type: 'object' } } } };
  for (const options of [{ hostContext }, {}]) {
    const app = mcpHarness(bundle, task, options);
    await app.flush();
    if (options.hostContext) {
      await app.afterFallbackDelay();
      assert.match(app.root.textContent, /等待任务状态更新/);
    }
    app.partialInput({ task_id: task.task_id });
    await app.flush();
    await app.afterFallbackDelay();
    assert.deepEqual(app.outgoing, []);
    assert.equal(app.intervals.size, 0);
    assert.match(app.root.textContent, /正在等待任务 slow-task 状态更新/);
    app.input({ task_id: task.task_id });
    await app.flush();
    app.result({ view: 'inline', timed_out: true, task });
    await app.flush();
    assert.ok(app.button('展开简报'));
    assert.deepEqual(app.outgoing, []);
  }

  const standalone = mcpHarness(bundle, task, {
    hostContext: { toolInfo: { tool: { name: 'open_harness_ui', inputSchema: { type: 'object' } } } },
  });
  await standalone.flush();
  standalone.partialInput({});
  await standalone.flush();
  await standalone.afterFallbackDelay();
  assert.deepEqual(standalone.outgoing, []);
  standalone.input({});
  await standalone.flush();
  await standalone.afterFallbackDelay();
  assert.deepEqual(standalone.outgoing, ['app_list_tasks']);
  assert.equal(byClass(standalone.root, 'dashboard-header').length, 1);

  standalone.partialInput({});
  await standalone.flush();
  assert.equal(standalone.intervals.size, 0);
  standalone.input({});
  await standalone.flush();
  assert.equal(byClass(standalone.root, 'dashboard-header').length, 1);
  assert.ok([...standalone.intervals.values()].some(timer => timer.ms === 3000));
  assert.deepEqual(standalone.outgoing, ['app_list_tasks']);
});

test('A host-identified open_harness_ui waits for late complete input with no partial chunks', async () => {
  const task = { task_id: 'late-open', label: '延迟打开的任务', status: 'running' };
  const hostContext = { toolInfo: { tool: { name: 'open_harness_ui', inputSchema: { type: 'object' } } } };
  const app = mcpHarness(bundle, task, { hostContext });
  await app.flush();
  await app.afterFallbackDelay();
  assert.equal(byClass(app.root, 'dashboard-header').length, 0);
  assert.deepEqual(app.outgoing, []);
  assert.equal(app.intervals.size, 0);

  app.input({ task_id: task.task_id });
  await app.flush();
  assert.match(app.root.textContent, /正在等待任务 late-open 状态更新/);
  assert.deepEqual(app.outgoing, []);
  assert.equal(app.intervals.size, 0);
  app.result({ view: 'brief', task });
  await app.flush();
  assert.match(app.root.textContent, /延迟打开的任务/);
  assert.ok(app.button('返回控制塔'));
  assert.ok([...app.intervals.values()].some(timer => timer.ms === 3000));
  assert.deepEqual(app.outgoing, []);
});

test('An explicit brief view without a task ID waits for the host result', async () => {
  const task = { task_id: 'result-task', label: '结果中的任务', status: 'running' };
  const app = mcpHarness(bundle, task);
  await app.flush();
  app.input({ view: 'brief' });
  await app.flush();
  await app.afterFallbackDelay();
  assert.equal(byClass(app.root, 'dashboard-header').length, 0);
  assert.deepEqual(app.outgoing, []);
  assert.equal(app.intervals.size, 0);
  app.result({ view: 'brief', task });
  await app.flush();
  assert.match(app.root.textContent, /结果中的任务/);
  assert.ok(app.button('返回控制塔'));
});

test('A partial brief request suppresses fallback before its task ID arrives', async () => {
  const task = { task_id: 'slow-brief', label: '任务简报', status: 'running' };
  const app = mcpHarness(bundle, task, {
    hostContext: { toolInfo: { tool: { name: 'open_harness_ui', inputSchema: { type: 'object' } } } },
  });
  await app.flush();
  app.partialInput({ view: 'brief' });
  await app.flush();
  await app.afterFallbackDelay();
  assert.deepEqual(app.outgoing, []);
  assert.equal(app.intervals.size, 0);
  assert.match(app.root.textContent, /正在等待任务状态更新/);

  app.input({ view: 'brief', task_id: task.task_id });
  await app.flush();
  assert.match(app.root.textContent, /正在等待任务 slow-brief 状态更新/);
  app.result({ view: 'brief', task });
  await app.flush();
  assert.ok(app.button('返回控制塔'));
  assert.ok([...app.intervals.values()].some(timer => timer.ms === 3000));
  assert.deepEqual(app.outgoing, []);
});

test('Cancellation survives late complete input and a running brief result', async () => {
  const task = { task_id: 'cancelled-brief', label: '取消前的任务', status: 'running' };
  const app = mcpHarness(bundle, task);
  await app.flush();
  app.partialInput({ task_id: task.task_id });
  await app.flush();
  app.cancel();
  await app.flush();
  const cancelledText = app.root.textContent;
  assert.match(cancelledText, /cancelled-brief.*已取消/);

  app.partialInput({ task_id: 'late-partial' });
  app.input({ task_id: task.task_id });
  await app.flush();
  assert.equal(app.root.textContent, cancelledText);
  app.result({ view: 'brief', task });
  await app.flush();
  await app.afterFallbackDelay();
  assert.equal(app.root.textContent, cancelledText);
  assert.equal(app.intervals.size, 0);
  assert.deepEqual(app.outgoing, []);
});

test('A reused panel opens a new call and can retry a previously cancelled task', async () => {
  const taskA = { task_id: 'task-a', label: '任务 A 的简报', status: 'running' };
  const taskB = { task_id: 'task-b', label: '任务 B 的简报', status: 'running' };
  const hostContext = id => ({ toolInfo: { id, tool: { name: 'open_harness_ui', inputSchema: { type: 'object' } } } });
  const app = mcpHarness(bundle, taskA, { hostContext: hostContext('call-a') });
  await app.flush();

  app.input({ task_id: taskA.task_id });
  app.cancel();
  await app.flush();
  assert.match(app.root.textContent, /task-a.*已取消/);
  const cancelledText = app.root.textContent;
  app.partialInput({ task_id: taskB.task_id }, { id: 'call-a' });
  app.input({ task_id: taskB.task_id });
  app.result({ view: 'brief', task: taskA });
  await app.flush();
  assert.equal(app.root.textContent, cancelledText);

  app.changeHostContext(hostContext('call-b'));
  await app.flush();
  assert.match(app.root.textContent, /正在等待任务状态更新/);
  const waitingText = app.root.textContent;
  app.partialInput({ task_id: taskA.task_id }, { _meta: { toolCallId: 'call-a' } });
  app.input({ task_id: taskA.task_id }, { id: 'call-a' });
  app.cancel({ _meta: { callId: 'call-a' } });
  app.result({ view: 'brief', task: taskA });
  await app.flush();
  assert.equal(app.root.textContent, waitingText);

  app.input({ task_id: taskB.task_id }, { _meta: { toolCallId: 'call-b' } });
  await app.flush();
  assert.match(app.root.textContent, /正在等待任务 task-b 状态更新/);
  app.result({ view: 'brief', task: taskB });
  await app.flush();
  assert.match(app.root.textContent, /任务 B 的简报/);
  const briefB = app.root.textContent;
  app.partialInput({ task_id: taskA.task_id });
  await app.flush();
  assert.equal(app.root.textContent, briefB);
  app.input({ task_id: taskA.task_id });
  app.result({ view: 'brief', task: taskA }, { _meta: { callId: 'call-a' } });
  app.result({ view: 'brief', task: taskA });
  await app.flush();
  assert.equal(app.root.textContent, briefB);

  app.changeHostContext(hostContext('call-c'));
  app.input({ task_id: taskA.task_id });
  await app.flush();
  assert.match(app.root.textContent, /正在等待任务 task-a 状态更新/);
  const retryText = app.root.textContent;
  app.result({ view: 'brief', task: taskA }, { id: 'call-a' });
  app.result({ view: 'brief', task: taskA }, { _meta: { callId: 'call-a' } });
  await app.flush();
  assert.equal(app.root.textContent, retryText);
  app.result({ view: 'brief', task: taskA });
  await app.flush();
  assert.match(app.root.textContent, /任务 A 的简报/);
  assert.deepEqual(app.outgoing, []);
});

test('With IDs only in host context, an untagged new task replaces a tentative cancelled task', async () => {
  const taskA = { task_id: 'context-a', label: '取消的任务 A', status: 'running' };
  const taskB = { task_id: 'context-b', label: '新任务 B', status: 'running' };
  const hostContext = id => ({ toolInfo: { id, tool: { name: 'open_harness_ui', inputSchema: { type: 'object' } } } });
  for (const inputFirst of [true, false]) {
    const app = mcpHarness(bundle, taskA, { hostContext: hostContext('call-a') });
    await app.flush();
    app.input({ task_id: taskA.task_id });
    app.cancel();
    app.changeHostContext(hostContext('call-b'));
    app.input({ task_id: taskA.task_id });
    app.result({ view: 'brief', task: taskA });
    await app.flush();

    if (inputFirst) {
      app.input({ task_id: taskB.task_id });
      await app.flush();
      assert.match(app.root.textContent, /正在等待任务 context-b 状态更新/);
    }
    app.result({ view: 'brief', task: taskB });
    if (!inputFirst) app.input({ task_id: taskB.task_id });
    await app.flush();
    const briefB = app.root.textContent;
    assert.match(briefB, /新任务 B/);

    app.partialInput({ task_id: taskA.task_id });
    app.input({ task_id: taskA.task_id });
    app.result({ view: 'brief', task: taskA });
    await app.flush();
    assert.equal(app.root.textContent, briefB);

    app.changeHostContext(hostContext('call-c'));
    app.input({ task_id: taskA.task_id });
    app.result({ view: 'brief', task: taskA });
    await app.flush();
    assert.match(app.root.textContent, /取消的任务 A/);
  }
});

test('With context-only IDs, an unknown cancelled task cannot lock the next call', async () => {
  const taskA = { task_id: 'unknown-a', label: '迟到的未知任务 A', status: 'running' };
  const taskB = { task_id: 'unknown-b', label: '应打开的任务 B', status: 'running' };
  const hostContext = id => ({ toolInfo: { id, tool: { name: 'open_harness_ui', inputSchema: { type: 'object' } } } });
  const app = mcpHarness(bundle, taskA, { hostContext: hostContext('call-a') });
  await app.flush();
  app.cancel();
  await app.flush();
  assert.match(app.root.textContent, /工具调用已取消/);

  app.changeHostContext(hostContext('call-b'));
  app.input({ task_id: taskA.task_id });
  app.result({ view: 'brief', task: taskA });
  app.input({ task_id: taskB.task_id });
  app.result({ view: 'brief', task: taskB });
  await app.flush();
  const briefB = app.root.textContent;
  assert.match(briefB, /应打开的任务 B/);

  app.input({ task_id: taskA.task_id });
  app.result({ view: 'brief', task: taskA });
  await app.flush();
  assert.equal(app.root.textContent, briefB);
});

test('An untagged dashboard input or result can replace a tentative cancelled task', async () => {
  const taskA = { task_id: 'dashboard-a', label: '迟到的任务 A', status: 'waiting_for_approval' };
  const hostContext = id => ({ toolInfo: { id, tool: { name: 'open_harness_ui', inputSchema: { type: 'object' } } } });
  for (const inputFirst of [true, false]) {
    const app = mcpHarness(bundle, taskA, { hostContext: hostContext('call-a') });
    await app.flush();
    app.input({ task_id: taskA.task_id });
    app.cancel();
    app.changeHostContext(hostContext('call-dashboard'));
    app.input({ task_id: taskA.task_id });
    app.result({ view: 'brief', task: taskA });
    await app.flush();

    if (inputFirst) {
      app.input({});
      await app.flush();
      assert.match(app.root.textContent, /正在加载 Ajia Harness 控制塔/);
    }
    app.result({ view: 'dashboard', tasks: [] });
    if (!inputFirst) app.input({});
    await app.flush();
    const dashboard = app.root.textContent;
    assert.equal(byClass(app.root, 'dashboard-header').length, 1);
    assert.doesNotMatch(dashboard, /正在加载|迟到的任务 A/);

    app.input({ task_id: taskA.task_id });
    app.result({ view: 'brief', task: taskA });
    await app.flush();
    assert.equal(app.root.textContent, dashboard);
  }
});

test('An early untagged result for a cancelled task replays only when the new input requests it', async () => {
  const taskA = { task_id: 'retry-a', label: '重试的任务 A', status: 'running' };
  const taskB = { task_id: 'retry-b', label: '另一任务 B', status: 'running' };
  const hostContext = id => ({ toolInfo: { id, tool: { name: 'open_harness_ui', inputSchema: { type: 'object' } } } });
  for (const destination of ['same-task', 'different-task', 'different-call']) {
    const app = mcpHarness(bundle, taskA, { hostContext: hostContext('call-a') });
    await app.flush();
    app.input({ task_id: taskA.task_id });
    app.cancel();
    app.changeHostContext(hostContext('call-c'));
    app.result({ view: 'brief', task: taskA });
    await app.flush();
    assert.match(app.root.textContent, /正在等待任务状态更新/);

    const task = destination === 'different-task' ? taskB : taskA;
    const id = destination === 'different-call' ? 'call-d' : 'call-c';
    if (destination === 'different-call') app.changeHostContext(hostContext(id));
    app.input({ task_id: task.task_id }, { id });
    await app.flush();
    if (destination === 'same-task') {
      assert.match(app.root.textContent, /重试的任务 A/);
    } else {
      assert.match(app.root.textContent, new RegExp(`正在等待任务 ${task.task_id} 状态更新`));
      app.result({ view: 'brief', task }, { id });
      await app.flush();
      assert.ok(app.root.textContent.includes(task.label));
    }
  }
});

test('A tagged input or result corrects a target inferred from late untagged notifications', async () => {
  const taskA = { task_id: 'stale-a', label: '旧任务 A', status: 'running' };
  const taskB = { task_id: 'confirmed-b', label: '正确任务 B', status: 'running' };
  const hostContext = id => ({ toolInfo: { id, tool: { name: 'open_harness_ui', inputSchema: { type: 'object' } } } });
  for (const taggedInput of [true, false]) {
    const app = mcpHarness(bundle, taskA, { hostContext: hostContext('call-a') });
    await app.flush();
    app.input({ task_id: taskA.task_id });
    app.cancel();
    app.changeHostContext(hostContext('call-b'));
    app.input({ task_id: taskA.task_id });
    app.result({ view: 'brief', task: taskA });
    await app.flush();

    if (taggedInput) {
      app.input({ task_id: taskB.task_id }, { _meta: { toolCallId: 'call-b' } });
      await app.flush();
      assert.match(app.root.textContent, /正在等待任务 confirmed-b 状态更新/);
    }
    app.result({ view: 'brief', task: taskB }, { id: 'call-b' });
    await app.flush();
    assert.match(app.root.textContent, /正确任务 B/);
    assert.doesNotMatch(app.root.textContent, /旧任务 A/);

    app.changeHostContext(hostContext('call-c'));
    app.input({ task_id: taskA.task_id }, { id: 'call-c' });
    app.result({ view: 'brief', task: taskA });
    await app.flush();
    assert.match(app.root.textContent, /旧任务 A/);
  }
});

test('Untagged errors with no task ID cannot replace an open task brief', async () => {
  const taskA = { task_id: 'error-a', label: '旧任务 A', status: 'running' };
  const taskB = { task_id: 'error-b', label: '当前任务 B', status: 'running' };
  const hostContext = id => ({ toolInfo: { id, tool: { name: 'open_harness_ui', inputSchema: { type: 'object' } } } });
  const app = mcpHarness(bundle, taskA, { hostContext: hostContext('call-a') });
  await app.flush();
  app.input({ task_id: taskA.task_id });
  app.cancel();
  app.changeHostContext(hostContext('call-b'));
  app.input({ task_id: taskB.task_id }, { id: 'call-b' });
  app.result(undefined, { isError: true, content: [{ type: 'text', text: '任务 B 暂时无法加载' }] });
  await app.flush();
  assert.match(app.root.textContent, /任务 B 暂时无法加载/);

  app.result({ view: 'brief', task: taskB });
  await app.flush();
  const briefB = app.root.textContent;
  assert.match(briefB, /当前任务 B/);
  app.result(undefined, { isError: true, content: [{ type: 'text', text: '找不到任务 A' }] });
  await app.flush();
  assert.equal(app.root.textContent, briefB);
  app.result({ view: 'brief', error: '找不到任务 A' }, { isError: true });
  await app.flush();
  assert.equal(app.root.textContent, briefB);

  app.result({ view: 'brief', error: '任务 B 已不可用' }, { id: 'call-b', isError: true });
  await app.flush();
  assert.match(app.root.textContent, /任务 B 已不可用/);
});

test('Late notifications stay isolated when a call is cancelled before its first input', async () => {
  const taskA = { task_id: 'unannounced-a', label: '取消前未收到的任务', status: 'running' };
  const taskB = { task_id: 'next-b', label: '新调用打开的任务', status: 'running' };
  const tool = { name: 'open_harness_ui', inputSchema: { type: 'object' } };
  for (const lateInput of ['input', 'partialInput', null]) {
    const app = mcpHarness(bundle, taskA, { hostContext: { toolInfo: { id: 'call-a', tool } } });
    await app.flush();

    app.cancel();
    await app.flush();
    const cancelled = app.root.textContent;
    assert.match(cancelled, /工具调用已取消/);
    if (lateInput) {
      app[lateInput]({ task_id: taskA.task_id });
      await app.flush();
      assert.equal(app.root.textContent, cancelled);
    }

    app.changeHostContext({ toolInfo: { id: 'call-b', tool } });
    if (lateInput) app.result({ view: 'brief', task: taskA });
    await app.flush();
    assert.match(app.root.textContent, /正在等待任务状态更新/);

    app.result({ view: 'brief', task: taskB }, { id: 'call-b' });
    await app.flush();
    assert.match(app.root.textContent, /新调用打开的任务/);
    const briefB = app.root.textContent;
    app.partialInput({ task_id: taskA.task_id });
    app.input({ task_id: taskA.task_id });
    app.result({ view: 'brief', task: taskA });
    await app.flush();
    assert.equal(app.root.textContent, briefB);
  }
});

test('A new call replays tagged notifications that arrived before its host context', async () => {
  const taskA = { task_id: 'cancelled-a', label: '已取消的任务', status: 'running' };
  const taskB = { task_id: 'early-b', label: '提前到达的简报', status: 'running' };
  const tool = { name: 'open_harness_ui', inputSchema: { type: 'object' } };
  for (const order of [['input'], ['input', 'result'], ['result', 'input']]) {
    const app = mcpHarness(bundle, taskA, { hostContext: { toolInfo: { id: 'call-a', tool } } });
    await app.flush();
    app.input({ task_id: taskA.task_id });
    app.cancel();
    await app.flush();

    const result = { view: 'brief', task: taskB };
    for (const notification of order) {
      if (notification === 'input') app.input({ task_id: taskB.task_id }, { _meta: { toolCallId: 'call-b' } });
      else app.result(result, { id: 'call-b' });
    }
    await app.flush();
    assert.match(app.root.textContent, /cancelled-a.*已取消/);

    app.changeHostContext({ toolInfo: { id: 'call-b', tool } });
    await app.flush();
    if (!order.includes('result')) {
      assert.match(app.root.textContent, /正在等待任务 early-b 状态更新/);
      app.result(result, { id: 'call-b' });
      await app.flush();
    }
    assert.match(app.root.textContent, /提前到达的简报/);
    assert.deepEqual(app.outgoing, []);
  }
});

test('A queued taskless 404 survives its same-call input arriving after the result', async () => {
  const taskA = { task_id: 'early-error-a', label: '已取消的任务 A', status: 'running' };
  const taskB = { task_id: 'early-error-b', label: '新任务 B', status: 'running' };
  const hostContext = id => ({ toolInfo: { id, tool: { name: 'open_harness_ui', inputSchema: { type: 'object' } } } });
  const app = mcpHarness(bundle, taskA, { hostContext: hostContext('call-a') });
  await app.flush();
  app.input({ task_id: taskA.task_id });
  app.cancel();

  app.result(undefined, {
    id: 'call-b', isError: true,
    content: [{ type: 'text', text: JSON.stringify({ error: '404 找不到任务' }) }],
  });
  app.input({ task_id: taskB.task_id }, { _meta: { toolCallId: 'call-b' } });
  await app.flush();
  assert.match(app.root.textContent, /early-error-a.*已取消/);

  app.changeHostContext(hostContext('call-b'));
  await app.flush();
  await app.afterFallbackDelay();
  assert.match(app.root.textContent, /任务 early-error-b.*加载任务简报失败：404 找不到任务/);
  assert.ok(app.button('返回控制塔').classList.contains('brief-back-btn'));
  assert.doesNotMatch(app.root.textContent, /正在等待/);
  assert.deepEqual(app.outgoing, []);

  app.changeHostContext(hostContext('call-c'));
  app.input({ task_id: taskB.task_id });
  await app.flush();
  assert.match(app.root.textContent, /正在等待任务 early-error-b 状态更新/);
  app.result({ view: 'brief', task: taskB });
  await app.flush();
  assert.match(app.root.textContent, /新任务 B/);
});

test('A confirmed taskless error cannot be overwritten by an error without identifiers', async () => {
  const taskA = { task_id: 'old-error-a', status: 'running' };
  const hostContext = id => ({ toolInfo: { id, tool: { name: 'open_harness_ui', inputSchema: { type: 'object' } } } });
  const app = mcpHarness(bundle, taskA, { hostContext: hostContext('call-a') });
  await app.flush();
  app.input({ task_id: taskA.task_id });
  app.cancel();
  app.changeHostContext(hostContext('call-b'));
  app.input({ task_id: 'missing-b' }, { id: 'call-b' });
  app.result({ view: 'brief', error: '404 找不到任务 B' }, { id: 'call-b', isError: true });
  await app.flush();
  const errorB = app.root.textContent;
  assert.match(errorB, /任务 missing-b.*404 找不到任务 B/);

  app.result(undefined, { isError: true, content: [{ type: 'text', text: '找不到任务 A' }] });
  await app.flush();
  assert.equal(app.root.textContent, errorB);
  app.result({ view: 'brief', error: '任务 A 的另一个错误' }, { isError: true });
  await app.flush();
  assert.equal(app.root.textContent, errorB);
});

test('Returning to the dashboard while a brief is refreshing ignores the late brief', async () => {
  const task = { task_id: 'refreshing-task', label: '刷新中的任务', status: 'running' };
  let finishBrief;
  const pendingBrief = new Promise(resolve => { finishBrief = resolve; });
  const app = mcpHarness(bundle, task, { getBrief: () => pendingBrief });
  await app.flush();
  app.result({ view: 'brief', task });
  await app.flush();
  byClass(app.root, 'refresh-action')[0].fire('click');
  await app.flush();
  assert.deepEqual(app.outgoing, ['app_get_task_brief']);
  app.button('返回控制塔').fire('click');
  await app.flush();
  assert.deepEqual(app.outgoing, ['app_get_task_brief', 'app_list_tasks']);
  assert.equal(byClass(app.root, 'dashboard-header').length, 1);

  finishBrief({ view: 'brief', task: { ...task, label: '旧简报响应' } });
  await app.flush();
  assert.equal(byClass(app.root, 'dashboard-header').length, 1);
  assert.doesNotMatch(app.root.textContent, /旧简报响应|执行概览/);
  assert.ok([...app.intervals.values()].some(timer => timer.ms === 3000));
});

test('An inline timeout while waiting for completed keeps approval actions visible', async () => {
  const approval = { approval_id: 'approval', status: 'pending', is_pending: true };
  const task = { task_id: 'approval-task', label: '等待审批', status: 'waiting_for_approval', approval };
  const app = mcpHarness(bundle, task);
  await app.flush();
  app.input({ task_id: task.task_id, statuses: ['completed'] });
  await app.flush();
  app.result({ view: 'inline', timed_out: true, task });
  await app.flush();
  assert.ok(app.button('批准并合并'));
  assert.ok(app.button('展开完整简报'));
  assert.ok(![...app.intervals.values()].some(timer => timer.ms === 3000));
  assert.deepEqual(app.outgoing, []);
});

for (const [decision, taskStatus, approvalStatus, loadingLabel, activeText, outcome] of [
  ['approve', 'completed', 'approved', '正在合并…', /正在批准并合并变更/, /已批准并合并变更/],
  ['rework', 'queued', null, '正在发送返工…', /正在提交返工指引/, /已打回返工/],
  ['reject', 'cancelled', 'rejected', '正在丢弃…', /正在拒绝审批/, /已拒绝审批并丢弃/],
  ['continue_review', 'queued', 'continued', '正在放行…', /正在放行以继续后台验证与审查/, /已放行/],
]) {
  test(`Brief renders resolving, settled, and refreshed states once for ${decision}`, async () => {
    const label = 'fix: update brief';
    const continuing = decision === 'continue_review';
    const approval = {
      approval_id: 'subject-approval', status: 'pending', is_pending: true, commit_subject: label,
      ...(continuing ? { review_bypassed: true, can_continue_review: true } : {}),
    };
    const task = { task_id: 'subject-task', label, kind: 'cli_exec', status: 'waiting_for_approval', approval };
    const submitted = [];
    const resolved = {
      ...task, status: taskStatus,
      approval: approvalStatus ? { ...approval, status: approvalStatus, is_pending: false } : undefined,
      error: decision === 'reject' ? 'approval_rejected' : undefined,
    };
    let finishDecision, finishRefresh, finishStaleRefresh;
    const decisionResponse = new Promise(resolve => { finishDecision = resolve; });
    const briefResponse = new Promise(resolve => { finishRefresh = resolve; });
    const staleBrief = new Promise(resolve => { finishStaleRefresh = resolve; });
    let briefRequests = 0;
    const app = mcpHarness(bundle, task, {
      hostCapabilities: { message: {} },
      getBrief: () => ++briefRequests === 1 && decision === 'approve' ? staleBrief : briefResponse,
      resolveApproval(args) { submitted.push({ ...args }); return decisionResponse; },
    });
    await app.flush();
    app.result({ view: 'brief', task, watch_id: 'legacy', notify_after_merge: true });
    await app.flush();

    assertNoDeliveryControls(app.root);
    const checkNoSubjectField = () => {
      assert.equal(byClass(app.root, 'commit-subject-field').length, 0);
      assert.equal(byClass(app.root, 'commit-subject-evidence').length, 0);
      assert.equal(app.document.getElementById('brief-commit-subject'), null);
      assert.doesNotMatch(app.root.textContent, /Squash 提交主题/);
    };
    assert.equal(byClass(byClass(app.root, 'spotlight')[0], 'card-title')[0].textContent, '需要审批');
    checkNoSubjectField();

    let renderCount = 0;
    const replaceChildren = app.root.replaceChildren.bind(app.root);
    app.root.replaceChildren = (...nodes) => {
      renderCount++;
      replaceChildren(...nodes);
    };
    let trigger;
    if (decision === 'approve') {
      // A refresh started before the decision must not block or overwrite the completion refresh.
      byClass(app.root, 'refresh-action')[0].fire('click');
      trigger = app.button('批准并合并');
    } else if (decision === 'rework') {
      const rework = app.button('打回返工');
      assert.ok(rework.classList.contains('btn-warn'));
      rework.fire('click');
      const expanded = app.button('收起返工指引');
      assert.ok(expanded.classList.contains('btn-warn'));
      assert.ok(expanded.classList.contains('active'));
      assertNoDeliveryControls(app.root);
      app.button('发送返工指令').fire('click');
      assert.match(app.root.textContent, /请输入具体的返工指引/);
      assert.deepEqual(submitted, []);
      const preset = '请补充或修复单元测试并确保全部通过';
      app.button(preset).fire('click');
      const note = app.document.getElementById('brief-steer-draft');
      assert.equal(note.value, preset);
      note.value = '  补齐验证结果  ';
      note.fire('input');
      trigger = app.button('发送返工指令');
    } else if (decision === 'reject') {
      app.button('拒绝并丢弃').fire('click');
      await app.flush();
      assert.deepEqual(submitted, []);
      trigger = app.button('确认拒绝并丢弃');
    } else {
      trigger = app.button('放行并继续验证/审查');
    }
    const beforeSubmit = renderCount;
    trigger.fire('click');
    const [resolving] = byClass(app.root, 'is-submitting');
    assert.ok(resolving.classList.contains('is-pending'));
    const [spinner] = byClass(resolving, 'is-spinning');
    assert.equal(byClass(resolving, 'is-spinning').length, 1);
    assertLineIcon(spinner);
    assert.equal(spinner.parent, app.button(loadingLabel));
    assert.equal(spinner.parent.disabled, true);
    assert.match(byClass(resolving, 'approval-step')[0].textContent, activeText);
    if (continuing) assert.equal(app.button('跳过审查直接合并').disabled, true);
    else if (decision !== 'approve') assert.equal(app.button('批准并合并').disabled, true);
    assert.equal(renderCount, beforeSubmit + 1);
    await app.flush();
    assert.deepEqual(submitted, [{
      task_id: task.task_id, approval_id: approval.approval_id, decision, protocol_version: 2,
      steer_note: decision === 'rework' ? '补齐验证结果' : null,
    }]);

    finishDecision({ ok: true });
    await app.flush();
    const [settled] = byClass(app.root, 'is-settled');
    assert.equal(settled.getAttribute('role'), 'status');
    assert.match(settled.textContent, outcome);
    assert.match(settled.textContent, /正在同步最新状态…/);
    assert.equal(byClass(settled, 'is-spinning').length, 0);
    assert.deepEqual(app.messages, []);
    assert.equal(briefRequests, decision === 'approve' ? 2 : 1);
    assert.equal(renderCount, beforeSubmit + 2);
    finishRefresh({ view: 'brief', task: resolved });
    await app.flush();
    if (decision === 'approve') {
      finishStaleRefresh({ view: 'brief', task });
      await app.flush();
    }
    assert.equal(renderCount, beforeSubmit + 3);
    assert.equal(byClass(app.root, 'is-settled').length, 0);
    if (approvalStatus) {
      const [stamp] = byClass(app.root, 'approval-stamp');
      assert.ok(stamp.classList.contains('is-stamping'));
      assert.match(stamp.textContent, { approved: /已批准/, rejected: /已拒绝/, continued: /已放行/ }[approvalStatus]);
      const [strip] = byClass(app.root, 'approval-resolved-strip');
      assert.equal(Boolean(strip), decision === 'reject');
      if (strip) {
        assert.ok(strip.classList.contains('is-entering'));
        assert.match(strip.textContent, /已拒绝审批并丢弃/);
      }
      checkNoSubjectField();
      byClass(app.root, 'refresh-action')[0].fire('click');
      await app.flush();
      assert.equal(byClass(app.root, 'approval-stamp')[0].classList.contains('is-stamping'), false);
      if (strip) assert.equal(byClass(app.root, 'approval-resolved-strip')[0].classList.contains('is-entering'), false);
    } else {
      assert.equal(byClass(app.root, 'approval-stamp').length, 0);
    }
    assert.equal(byClass(app.root, 'decision-actions').length, 0);
    assert.deepEqual(app.messages, []);
  });
}

test('Brief disables competing approval actions and guards against repeat submission', async () => {
  const approval = { approval_id: 'apr', status: 'pending', is_pending: true };
  const task = { task_id: 'task', kind: 'cli_exec', status: 'waiting_for_approval', approval };
  const completed = { ...task, status: 'completed', approval: { ...approval, status: 'approved', is_pending: false } };
  const submitted = [];
  let finishDecision;
  const decisionResponse = new Promise(resolve => { finishDecision = resolve; });
  const app = mcpHarness(bundle, task, {
    hostCapabilities: { message: {} },
    resolveApproval(args) { submitted.push({ ...args }); return decisionResponse; },
    getBrief: () => ({ view: 'brief', task: completed }),
  });
  await app.flush();
  app.result({ view: 'brief', task });
  await app.flush();
  app.button('打回返工').fire('click');
  const draft = app.document.getElementById('brief-steer-draft');
  draft.value = '补齐验证结果';
  draft.fire('input');
  const approve = app.button('批准并合并');
  const rework = app.button('发送返工指令');
  const reject = app.button('拒绝并丢弃');
  approve.fire('click');

  const active = app.button('正在合并…');
  assert.ok(active.firstChild.classList.contains('is-spinning'));
  for (const button of [active, app.button('收起返工指引'), app.button('发送返工指令'), app.button('拒绝并丢弃')]) {
    assert.equal(button.disabled, true);
  }
  assert.equal(app.document.getElementById('brief-steer-draft').disabled, true);

  // Dispatch events queued on the previous render as well as on the active button.
  for (const button of [approve, rework, reject, active]) button.fire('click');
  await app.flush();
  assert.deepEqual(submitted, [{
    task_id: task.task_id, approval_id: approval.approval_id, decision: 'approve', protocol_version: 2, steer_note: null,
  }]);
  assert.deepEqual(app.outgoing, ['app_resolve_approval']);
  finishDecision({ ok: true });
  await app.flush();
  assert.equal(byClass(app.root, 'decision-actions').length, 0);
  assert.deepEqual(app.messages, []);
});

for (const mode of ['continue_review', 'skip_review', 'regular']) {
  test(`MCP App review gate confirmation and RPC for ${mode}`, async () => {
    const bypass = mode !== 'regular';
    const approval = {
      approval_id: 'gate-approval', status: 'pending', is_pending: true, review_bypassed: bypass,
      can_continue_review: bypass, missing_gates: bypass ? ['prechecks', 'host_verification', 'ai_review'] : [],
    };
    const task = { task_id: 'gate-task', label: '修改受保护路径', kind: 'cli_exec', status: 'waiting_for_approval', approval };
    const submitted = [];
    const app = mcpHarness(bundle, task, {
      hostCapabilities: { message: {} },
      resolveApproval(args) { submitted.push({ ...args }); return { ok: true }; },
    });
    await app.flush();
    app.result({ view: 'brief', task });
    await app.flush();

    const warnings = byClass(app.root, 'review-gate-warning');
    if (bypass) {
      assert.equal(warnings.length, 1);
      assert.equal(warnings[0].getAttribute('role'), 'alert');
      assert.match(warnings[0].textContent, /尚未完成：增量静态预检、宿主机验证、AI 审查/);
      assert.ok(app.button('放行并继续验证/审查').classList.contains('btn-success'));
      assert.ok(app.button('跳过审查直接合并').classList.contains('btn-warn'));
      assert.equal(app.button('批准并合并'), undefined);
    } else {
      assert.equal(warnings.length, 0);
      assert.equal(app.button('放行并继续验证/审查'), undefined);
      assert.equal(app.button('跳过审查直接合并'), undefined);
    }
    if (mode === 'continue_review') {
      app.button('放行并继续验证/审查').fire('click', { detail: 1 });
      assert.equal(app.button('正在放行…').firstChild.classList.contains('is-spinning'), true);
      assert.equal(app.button('正在放行…').disabled, true);
      assert.equal(app.button('跳过审查直接合并').disabled, true);
    } else if (mode === 'skip_review') {
      app.button('跳过审查直接合并').fire('click', { detail: 1 });
      await app.flush();
      assert.deepEqual(submitted, []);
      assert.match(app.root.textContent, /将跳过剩余验证与审查并直接合并，再次点击确认/);
      const confirm = app.button('确认跳过审查直接合并');
      assert.equal(confirm.fire('keydown', { key: 'Enter', repeat: true }).defaultPrevented, true);
      confirm.fire('click', { detail: 2 });
      await app.flush();
      assert.deepEqual(submitted, []);
      confirm.fire('click', { detail: 1 });
    } else {
      app.button('批准并合并').fire('click', { detail: 1 });
    }
    await app.flush();
    assert.deepEqual(submitted, [{
      task_id: task.task_id, approval_id: approval.approval_id, protocol_version: 2,
      decision: mode === 'continue_review' ? 'continue_review' : 'approve', steer_note: null,
      ...(mode === 'skip_review' ? { confirm_skip_review: true } : {}),
    }]);
    assert.deepEqual(app.messages, []);
  });
}

function webHarness(bundle, {
  pathname = '/',
  search = '',
  bootstrap = null,
  storage = null,
  language = undefined,
  fetchHandler = async () => ({ ok: true, status: 200, json: async () => ({}) }),
} = {}) {
  const app = harness();
  const { window, document, context, timers, intervals } = app;
  const root = document.getElementById('app-root');
  root.id = 'app-root';
  const bootstrapNode = bootstrap === null ? null : { textContent: JSON.stringify(bootstrap) };
  root.querySelectorAll = () => descendants(root).filter(node => node.dataset.phaseStartedAt);
  root.querySelector = () => root.querySelectorAll()[0] || null;
  document.getElementById = id => {
    if (id === 'ajia-web-bootstrap') return bootstrapNode;
    if (id === root.id) return root;
    return descendants(root).find(node => node.id === id) || null;
  };
  document.querySelector = selector => selector === 'meta[name="ajia-harness-runtime"]'
    ? { getAttribute: name => (name === 'content' ? 'web' : null) }
    : null;
  document.addEventListener = window.addEventListener;
  const createElement = document.createElement;
  document.createElement = tag => {
    const element = Object.defineProperty(createElement(tag), 'childElementCount', {
      get() { return this.children.filter(child => child.nodeType === 1).length; },
    });
    element.closest = selector => {
      const selectors = selector.split(',').map(part => part.trim());
      for (let node = element; node; node = node.parent) {
        if (selectors.includes(node.tag) || selectors.includes(`[role='${node.getAttribute('role')}']`) ||
          selectors.some(part => part.startsWith('.') && node.classList.contains(part.slice(1)))) return node;
      }
      return null;
    };
    return element;
  };
  const historyCalls = [];
  const copied = [];
  const requests = [];
  const applyUrl = nextUrl => {
    const parsed = new URL(nextUrl, 'http://127.0.0.1:18923');
    window.location.pathname = parsed.pathname;
    window.location.search = parsed.search;
  };
  window.parent = window;
  window.location = { protocol: 'http:', origin: 'http://127.0.0.1:18923', pathname, search };
  window.history = {
    pushState(_state, _title, nextUrl) {
      historyCalls.push({ kind: 'push', url: nextUrl });
      applyUrl(nextUrl);
    },
    replaceState(_state, _title, nextUrl) {
      historyCalls.push({ kind: 'replace', url: nextUrl });
      applyUrl(nextUrl);
    },
  };
  Object.assign(window, {
    setTimeout: context.setTimeout, clearTimeout: context.clearTimeout,
    setInterval: context.setInterval, clearInterval: context.clearInterval,
    removeEventListener(name) { delete this[name]; },
  });
  Object.assign(context, {
    URL, AbortController, requestAnimationFrame() {},
    ResizeObserver: class { observe() {} disconnect() {} },
    navigator: { clipboard: { writeText: async text => { copied.push(text); } }, language },
    console: { ...console, debug() {} },
    ...(storage ? { localStorage: storage } : {}),
    fetch: async (url, init = {}) => {
      const body = init.body ? JSON.parse(init.body) : null;
      requests.push({ url, method: init.method || 'GET', body });
      return fetchHandler(url, { ...init, method: init.method || 'GET', body });
    },
  });
  bundle.runInContext(context, { displayErrors: false });
  const flush = () => new Promise(resolve => setImmediate(resolve));
  return {
    root, document, window, timers, intervals, historyCalls, copied, requests, flush,
    button: text => descendants(root).find(node => node.tag === 'button' && node.textContent.trim() === text),
    popstate(nextUrl) {
      applyUrl(nextUrl);
      window.popstate?.({});
    },
  };
}

test('Standalone Web UI stops a running task through the encoded daemon route', async () => {
  let task = { task_id: 'stop/web', status: 'running', kind: 'cli_exec' };
  const web = webHarness(bundle, {
    bootstrap: { view: 'dashboard', tasks: [task] },
    fetchHandler: async (url, init) => {
      if (init.method === 'POST') {
        assert.equal(url, '/tasks/stop%2Fweb/cancel');
        assert.equal(init.credentials, 'same-origin');
        task = { ...task, status: 'cancelled' };
        return { ok: true, status: 200, json: async () => ({ task }) };
      }
      return { ok: true, status: 200, json: async () => ({ view: 'dashboard', tasks: [task] }) };
    },
  });
  await web.flush();
  const before = web.requests.length;
  web.button('停止并取消').fire('click');
  assert.equal(web.requests.length, before);
  web.button('确认停止').fire('click');
  await web.flush();
  assert.deepEqual(web.requests.slice(before), [
    { url: '/tasks/stop%2Fweb/cancel', method: 'POST', body: {} },
    { url: '/api/tasks', method: 'GET', body: null },
  ]);
  assert.equal(byClass(web.root, 'history-status')[0].getAttribute('aria-label'), '已取消');
  assert.equal(byClass(web.root, 'toast-message')[0].textContent.trim(), '任务已停止并取消。');
});

for (const [view, search, route, offlineMessage] of [
  ['dashboard', '', '/api/tasks', /Mode B 守护进程未运行/],
  ['brief', '?task_id=t_web', '/api/brief?task_id=t_web', /无法连接 Mode B 守护进程/],
]) {
  test(`Standalone ${view} distinguishes HTTP daemon conflict from unreachable`, async () => {
    const error = 'Mode B daemon conflict: data_dir mismatch';
    let data = { daemon_conflict: true, error };
    const web = webHarness(bundle, {
      search,
      fetchHandler: async () => ({ ok: false, status: 503, json: async () => data }),
    });
    await web.flush();
    assert.equal(web.requests[0].url, route);
    assertDaemonConflict(web.root, error);

    data = { daemon_unreachable: true };
    web.popstate('/' + search);
    await web.flush();
    assert.equal(web.requests[1].url, route);
    assert.match(web.root.textContent, offlineMessage);
    assert.doesNotMatch(web.root.textContent, /daemon-stop/);
  });
}

test('Standalone web dashboard boots from bootstrap, navigates via history, and uses HTTP endpoints', async () => {
  const approval = {
    approval_id: 'apr_web', status: 'pending', is_pending: true,
    changed_files: ['src/app.py'], diff_stat: '1 file changed, 3 insertions(+)',
  };
  const task = {
    task_id: 't_web', label: '统一前端入口', kind: 'cli_exec', status: 'waiting_for_approval',
    cli_spec: { role: 'coder', repo_root: '/repo', prompt: '统一浏览器与插件前端' },
    approval,
  };
  const dashboardPayload = {
    view: 'dashboard', mode: 'b_daemon',
    daemon: { pid: 1234, base_url: 'http://127.0.0.1:18923' },
    counts: { queued: 0, running: 0, waiting_for_approval: 1, completed: 0, failed: 0, cancelled: 0, total: 1 },
    tasks: [task],
  };
  const web = webHarness(bundle, {
    bootstrap: dashboardPayload,
    fetchHandler: async (url, { method }) => {
      if (url.startsWith('/api/brief')) {
        return { ok: true, status: 200, json: async () => ({ view: 'brief', task, approval, has_diff: true }) };
      }
      if (url === '/api/tasks') {
        return { ok: true, status: 200, json: async () => dashboardPayload };
      }
      if (url === '/tasks/prune' && method === 'POST') {
        return { ok: true, status: 200, json: async () => ({ pruned: [{ task_id: 'old' }] }) };
      }
      if (url.startsWith('/tasks/t_web/inspect')) {
        return {
          ok: true, status: 200,
          json: async () => ({
            task_id: 't_web', file_path: 'src/app.py', changed_files: ['src/app.py'],
            parsed_diff: {
              total_files: 1, total_additions: 3, total_deletions: 0,
              files: [{ path: 'src/app.py', old_path: null, status: 'modified', additions: 3, deletions: 0, is_binary: false, hunks: [] }],
            },
          }),
        };
      }
      return { ok: true, status: 200, json: async () => ({ ok: true }) };
    },
  });
  await web.flush();
  assert.equal(byClass(web.root, 'dashboard-header').length, 1);
  assert.match(web.root.textContent, /统一前端入口/);
  assert.equal(web.document.title, '(1 待审批) Ajia Harness 控制塔');
  assert.deepEqual(web.requests, []);

  // Prune works via POST /tasks/prune and refreshes /api/tasks.
  web.button('清理历史').fire('click');
  await web.flush();
  assert.equal(web.requests.length, 0);
  assert.match(web.root.textContent, /包括当前筛选之外的任务/);
  web.button('保留历史').fire('click');
  assert.equal(web.requests.length, 0);
  web.button('清理历史').fire('click');
  web.button('确认清理').fire('click');
  await web.flush();
  await web.flush();
  assert.equal(web.requests[0].url, '/tasks/prune');
  assert.equal(web.requests[0].method, 'POST');
  assert.equal(web.requests[1].url, '/api/tasks');
  assert.match(web.root.textContent, /已清理 1 个历史任务及工作树/);
  assert.equal(byClass(byClass(web.root, 'toast-banner')[0], 'toast-message')[0].getAttribute('role'), 'status');

  // Clicking the task card opens Brief, pushes URL, and loads /api/brief.
  const card = byClass(web.root, 'task-card')[0];
  card.fire('click', { button: 0 });
  await web.flush();
  await web.flush();
  assert.equal(web.historyCalls[0].kind, 'push');
  assert.equal(web.historyCalls[0].url, '/approve?task_id=t_web&approval_id=apr_web');
  assert.ok(web.requests.some(r => r.url === '/api/brief?task_id=t_web&approval_id=apr_web'));
  assert.equal(web.document.title, '统一前端入口 · Ajia Harness');
  // Host-only controls are cleanly hidden in browser mode.
  assert.doesNotMatch(web.root.textContent, /通知主对话|附带到主对话/);

  // Switching to the Diff tab lazy-loads via /tasks/{id}/inspect?mode=diff&parsed=1.
  web.document.getElementById('brief-tab-diff').fire('click');
  await web.flush();
  await web.flush();
  assert.ok(web.requests.some(r => r.url.startsWith('/tasks/t_web/inspect?mode=diff&parsed=1')));

  // Clicking back returns to dashboard and pushes '/'.
  web.button('返回控制塔').fire('click');
  await web.flush();
  assert.equal(web.historyCalls.at(-1).url, '/');
  assert.equal(byClass(web.root, 'dashboard-header').length, 1);

  // Browser popstate navigates back to the brief.
  web.popstate('/?task_id=t_web');
  await web.flush();
  await web.flush();
  assert.match(web.root.textContent, /统一浏览器与插件前端/);
});

test('Standalone web approval gate uses localhost_web_ui source and requires separate confirmation to skip review', async () => {
  const approval = {
    approval_id: 'gate-approval', status: 'pending', is_pending: true, review_bypassed: true,
    can_continue_review: true, missing_gates: ['host_verification', 'ai_review'],
    changed_files: ['daemon.py'],
  };
  const task = {
    task_id: 't_gate', label: '修改受保护路径', kind: 'cli_exec', status: 'waiting_for_approval',
    cli_spec: { role: 'coder', repo_root: '/repo', prompt: '更新守护进程' },
    approval,
  };
  const web = webHarness(bundle, {
    pathname: '/approve',
    search: '?task_id=t_gate&approval_id=gate-approval',
    bootstrap: { view: 'brief', mode: 'b_daemon', task, approval, has_diff: true },
    fetchHandler: async (url, { method, body }) => {
      if (url === '/api/approve' && method === 'POST') {
        return { ok: true, status: 200, json: async () => ({ ok: true, task: { ...task, status: 'completed' } }) };
      }
      if (url.startsWith('/api/brief')) {
        return { ok: true, status: 200, json: async () => ({ view: 'brief', task: { ...task, status: 'completed' }, approval: { ...approval, is_pending: false, status: 'approved' } }) };
      }
      return { ok: true, status: 200, json: async () => ({ ok: true, body }) };
    },
  });
  await web.flush();
  assert.match(byClass(web.root, 'review-gate-warning')[0].textContent, /尚未完成：宿主机验证、AI 审查/);
  assert.ok(web.button('放行并继续验证/审查'));
  web.button('跳过审查直接合并').fire('click', { detail: 1 });
  assert.match(web.root.textContent, /将跳过剩余验证与审查并直接合并，再次点击确认/);
  web.button('确认跳过审查直接合并').fire('click', { detail: 2 });
  assert.deepEqual(web.requests, []);
  web.button('确认跳过审查直接合并').fire('click', { detail: 1 });
  await web.flush();
  await web.flush();
  assert.equal(web.requests[0].url, '/api/approve');
  assert.deepEqual(web.requests[0].body, {
    task_id: 't_gate',
    approval_id: 'gate-approval',
    decision: 'approve',
    steer_note: null,
    source: 'localhost_web_ui',
    confirm_skip_review: true,
  });
});

test('Brief pipeline shows 跳过 when verification is not configured and 未执行 when bypassed or aborted', async () => {
  const skippedTask = {
    task_id: 'verify-skipped', kind: 'cli_exec', status: 'waiting_for_approval',
    cli_spec: { role: 'coder', sandbox: 'workspace-write' },
    rounds: [{ round: 1, outcome: 'waiting_for_approval' }],
    approval: { approval_id: 'apr-skip', status: 'pending', is_pending: true },
  };
  const app = mcpHarness(bundle, skippedTask);
  await app.flush();
  app.result({ view: 'brief', task: skippedTask });
  await app.flush();
  assert.equal(pipelineSteps(app.root)['验证'].detail, '跳过');

  app.result({ view: 'brief', task: { ...skippedTask, status: 'running', rounds: [], approval: null } });
  await app.flush();
  assert.equal(pipelineSteps(app.root)['验证'].detail, '跳过');

  const explicitVerify = {
    task_id: 'verify-explicit', kind: 'cli_exec', status: 'running',
    cli_spec: { role: 'coder', sandbox: 'workspace-write', verify_commands: ['pytest -q'] },
  };
  app.result({ view: 'brief', task: explicitVerify });
  await app.flush();
  assert.equal(pipelineSteps(app.root)['验证'].detail, '待验证');

  app.result({ view: 'brief', task: { ...explicitVerify, status: 'failed' } });
  await app.flush();
  assert.equal(pipelineSteps(app.root)['验证'].detail, '未执行');

  const gatedTask = {
    task_id: 'verify-gated', kind: 'cli_exec', status: 'waiting_for_approval',
    cli_spec: { role: 'coder', sandbox: 'workspace-write', auto_review: true },
    rounds: [{ round: 1, outcome: 'waiting_for_approval' }],
    approval: {
      approval_id: 'apr-gated', status: 'pending', is_pending: true,
      review_bypassed: true, missing_gates: ['host_verification', 'ai_review'],
    },
  };
  app.result({ view: 'brief', task: gatedTask });
  await app.flush();
  assert.equal(pipelineSteps(app.root)['验证'].detail, '未执行');
});

test('MCP goals, inline waits, cancellation, and standalone dashboard', testMcpApp);

test('Legacy watch hints do not keep a brief polling after dashboard navigation', async () => {
  const task = { task_id: 'watched-task', status: 'running' };
  const app = mcpHarness(bundle, task, { hostCapabilities: { message: {} } });
  await app.flush();
  app.result({ view: 'brief', task, watch_id: 'receipt', notify_after_merge: true, load_brief: true });
  await app.flush();
  assertNoDeliveryControls(app.root);
  assert.deepEqual(app.outgoing, ['app_get_task_brief']);
  app.result({ view: 'brief', task, watch_id: 'receipt' });
  await app.flush();
  assert.deepEqual(app.outgoing, ['app_get_task_brief']);
  const [briefPollId] = [...app.intervals].find(([, timer]) => timer.ms === 3000);
  app.button('返回控制塔').fire('click');
  await app.flush();
  assert.equal(app.intervals.has(briefPollId), false);
  assert.equal(byClass(app.root, 'dashboard-header').length, 1);

  app.setHidden(true);
  const dashboardPoll = [...app.intervals.values()].find(timer => timer.ms === 3000);
  assert.ok(dashboardPoll);
  dashboardPoll.fn();
  await app.flush();
  assert.deepEqual(app.outgoing, ['app_get_task_brief', 'app_list_tasks']);
  app.setHidden(false);
  await app.flush();
  assert.deepEqual(app.outgoing, ['app_get_task_brief', 'app_list_tasks', 'app_list_tasks']);
  assert.deepEqual(app.messages, []);
});

test('Active briefs poll only while visible regardless of host messaging capability', async () => {
  const task = { task_id: 'watch-cancel', status: 'queued' };
  for (const hostCapabilities of [{}, { message: {} }]) {
    const app = mcpHarness(bundle, task, { hostCapabilities });
    await app.flush();
    app.result({ view: 'brief', task, watch_id: 'legacy' });
    await app.flush();
    assertNoDeliveryControls(app.root);
    assert.deepEqual(app.outgoing, []);

    app.setHidden(true);
    const poll = [...app.intervals.values()].find(timer => timer.ms === 3000);
    assert.ok(poll);
    poll.fn();
    await app.flush();
    assert.deepEqual(app.outgoing, []);
    app.setHidden(false);
    await app.flush();
    assert.deepEqual(app.outgoing, ['app_get_task_brief']);
    assertNoDeliveryControls(app.root);
    assert.deepEqual(app.messages, []);
  }
});

test('The pane accepts only parent JSON-RPC, reports size and releases its listener', async () => {
  const origin = 'https://host.test';
  const app = mcpHarness(bundle, { task_id: 'pane', status: 'completed' }, { hostOrigin: origin });
  await app.flush();
  const sent = [];
  const parent = app.window.parent;
  parent.postMessage = (message, target) => {
    assert.equal(target, origin);
    sent.push(message);
  };
  const ping = { jsonrpc: '2.0', method: 'ping', id: 'ping' };
  app.window.message({ source: {}, origin, data: ping });
  app.window.message({ source: parent, origin: 'https://changed.test', data: ping });
  app.window.message({ source: parent, origin, data: { ...ping, jsonrpc: '1.0' } });
  assert.equal(sent.length, 0);
  app.window.message({ source: parent, origin, data: ping });
  assert.equal(sent[0].id, 'ping');
  assert.deepEqual(Object.keys(sent[0].result), []);
  app.runFrame();
  assert.equal(sent[1].method, 'ui/notifications/size-changed');
  assert.equal(sent[1].params.width, 540);
  assert.equal(sent[1].params.height, 480);
  app.teardown();
  assert.equal(sent[2].id, 23456);
  assert.equal(app.window.message, undefined);
});

test('Progress renews only the pending tool deadline, timeout cancels it and ignores a late reply', async () => {
  const app = mcpHarness(bundle, { task_id: 'slow', status: 'completed' });
  await app.flush();
  const sent = [];
  const parent = app.window.parent;
  parent.postMessage = message => sent.push(message);
  const deliver = data => app.window.message({ source: parent, data: { jsonrpc: '2.0', ...data } });
  await app.afterFallbackDelay();
  const call = sent.find(m => m.method === 'tools/call');
  const deadline = () => [...app.timers].find(([, timer]) => timer.ms === 60000);
  const [start] = deadline();
  const progress = progressToken => deliver({ method: 'notifications/progress', params: { progressToken, progress: 1 } });
  progress(9999);
  assert.equal(deadline()[0], start);
  progress(call.params._meta.progressToken);
  assert.notEqual(deadline()[0], start);
  deadline()[1].fn();
  await app.flush();
  assert.equal(deadline(), undefined);
  assert.equal(sent.at(-1).method, 'notifications/cancelled');
  assert.equal(sent.at(-1).params.requestId, call.id);
  const previous = app.root.textContent;
  deliver({ id: call.id, result: { structuredContent: { tasks: [] } } });
  await app.flush();
  assert.equal(app.root.textContent, previous);
  app.teardown();
});

test('A host RPC error clears the pending deadline and leaves a working refresh action', async () => {
  const app = mcpHarness(bundle, { task_id: 'retry-read', status: 'completed', label: 'After retry' });
  await app.flush();
  const parent = app.window.parent;
  const previous = parent.postMessage;
  parent.postMessage = ({ id }) => app.window.message({
    source: parent, data: { jsonrpc: '2.0', id, error: { code: -32000, message: 'Host disconnected' } },
  });
  await app.afterFallbackDelay();
  assert.match(app.root.textContent, /Host disconnected/);
  assert.ok(![...app.timers.values()].some(timer => timer.ms === 60000));
  parent.postMessage = previous;
  const refresh = byClass(app.root, 'refresh-action')[0];
  refresh.fire('click');
  await app.flush();
  assert.match(app.root.textContent, /After retry/);
  app.teardown();
});

test('Closing a pane stops brief polling without handing off to the conversation', async () => {
  const task = { task_id: 'handoff-task', status: 'running' };
  let finishPoll;
  const pendingPoll = new Promise(resolve => { finishPoll = resolve; });
  const brief = { view: 'brief', task };
  const responses = [brief, pendingPoll];
  const app = mcpHarness(bundle, task, {
    hostCapabilities: { message: {} },
    getBrief: () => responses.shift(),
  });
  await app.flush();
  app.result({ view: 'brief', task, load_brief: true, watch_id: 'armed' });
  await app.flush();
  assert.deepEqual(app.outgoing, ['app_get_task_brief']);
  const poll = [...app.intervals.values()].find(timer => timer.ms === 3000);
  assert.ok(poll);
  poll.fn();
  await app.flush();
  assert.deepEqual(app.outgoing, ['app_get_task_brief', 'app_get_task_brief']);
  app.teardown();
  await app.flush();
  assert.equal(app.intervals.size, 0);
  finishPoll(brief);
  await app.flush();
  assert.equal(app.intervals.size, 0);
  app.setHidden(true);
  app.setHidden(false);
  await app.flush();
  assert.deepEqual(app.outgoing, ['app_get_task_brief', 'app_get_task_brief']);
  assert.deepEqual(app.messages, []);
});

test('Two panes ignore legacy receipts and poll only for their own briefs', async () => {
  const task = { task_id: 'two-panes', status: 'queued' };
  const completed = { ...task, status: 'completed' };
  const panes = await Promise.all(['first', 'second'].map(async watch_id => {
    const app = mcpHarness(bundle, task, {
      hostCapabilities: { message: {} },
      getBrief: () => ({ view: 'brief', task: completed }),
    });
    await app.flush();
    app.result({ view: 'brief', task, watch_id, notify_after_merge: true });
    await app.flush();
    return app;
  }));

  for (const app of panes) {
    assertNoDeliveryControls(app.root);
    assert.deepEqual(app.outgoing, []);
    const poll = [...app.intervals.values()].find(timer => timer.ms === 3000);
    assert.ok(poll);
    poll.fn();
    await app.flush();
    assert.deepEqual(app.outgoing, ['app_get_task_brief']);
    assertNoDeliveryControls(app.root);
    assert.equal(app.intervals.size, 0);
    app.teardown();
    await app.flush();
    assert.deepEqual(app.messages, []);
    assert.equal(app.intervals.size, 0);
  }
});

test('A legacy merge opt-out has no effect when loading the full brief and approving', async () => {
  const task = { task_id: 'quiet-merge', label: 'Quiet merge', status: 'waiting_for_approval',
    approval: { approval_id: 'apr-quiet', status: 'pending', is_pending: true } };
  const completed = { ...task, status: 'completed', approval: { ...task.approval, status: 'approved', is_pending: false } };
  let briefRequests = 0;
  const app = mcpHarness(bundle, task, {
    hostCapabilities: { message: {} },
    getBrief: () => ({ view: 'brief', task: ++briefRequests === 1 ? task : completed }),
  });
  await app.flush();
  app.result({
    view: 'brief', task: { task_id: task.task_id, status: task.status },
    notify_after_merge: false, load_brief: true,
  });
  await app.flush();
  assert.deepEqual(app.outgoing, ['app_get_task_brief']);
  assertNoDeliveryControls(app.root);
  app.result({ view: 'brief', task });
  await app.flush();
  assertNoDeliveryControls(app.root);

  app.button('批准并合并').fire('click');
  await app.flush();
  assert.deepEqual(app.outgoing, ['app_get_task_brief', 'app_resolve_approval', 'app_get_task_brief']);
  assert.equal(byClass(app.root, 'decision-actions').length, 0);
  assert.deepEqual(app.messages, []);
});

test('Legacy merge hints expose no notification switches for approval or rework', async () => {
  const task = { task_id: 'two-switches', label: 'UI change', status: 'waiting_for_approval',
    approval: { approval_id: 'apr-switch', status: 'pending', is_pending: true } };
  const app = mcpHarness(bundle, task, { hostCapabilities: { message: {} } });
  await app.flush();
  for (const notify_after_merge of [false, true]) {
    app.result({ view: 'brief', task, notify_after_merge });
    await app.flush();
    assertNoDeliveryControls(app.root);
    app.button('打回返工').fire('click');
    assert.ok(app.button('发送返工指令'));
    assertNoDeliveryControls(app.root);
    app.button('收起返工指引').fire('click');
    assertNoDeliveryControls(app.root);
  }
  assert.deepEqual(app.outgoing, []);
  app.button('批准并合并').fire('click');
  await app.flush();
  assert.deepEqual(app.outgoing, ['app_resolve_approval', 'app_get_task_brief']);
  assert.deepEqual(app.messages, []);
});

test('A pane does not notify for a receipt returned to an ordinary filtered wait', async () => {
  const task = { task_id: 'filtered-wait', status: 'queued' };
  const app = mcpHarness(bundle, task, {
    hostCapabilities: { message: {} },
    getBrief: () => ({ view: 'brief', task: { ...task, status: 'completed' } }),
  });
  await app.flush();
  app.input({ task_id: task.task_id, statuses: ['completed'] });
  await app.flush();
  app.result({ view: 'inline', timed_out: true, task, watch_id: 'filtered' });
  await app.flush();
  assertNoDeliveryControls(app.root);
  assert.equal(app.intervals.size, 0);
  assert.deepEqual(app.outgoing, []);

  app.button('展开简报').fire('click');
  assertNoDeliveryControls(app.root);
  const poll = [...app.intervals.values()].find(timer => timer.ms === 3000);
  assert.ok(poll);
  poll.fn();
  await app.flush();
  assert.deepEqual(app.outgoing, ['app_get_task_brief']);
  assert.equal(app.intervals.size, 0);
  assert.deepEqual(app.messages, []);
});

function localeStorage(initialValue) {
  const values = new Map();
  if (initialValue !== undefined) values.set('ajia-harness-locale', initialValue);
  return {
    getItem: key => values.get(key) ?? null,
    setItem: (key, value) => values.set(key, value),
  };
}

const localeToggle = app => byClass(byClass(app.root, 'top-bar-right')[0], 'locale-toggle')[0];

test('Brief distinguishes successful process exit, stale host evidence, and the reviewer audit', async () => {
  const task = {
    task_id: 'evidence-task', label: 'Evidence', kind: 'cli_exec', status: 'waiting_for_approval',
    rounds: [{
      round: 1, outcome: 'waiting_for_approval',
      host_verification: { all_passed: true, snapshot_matches: false, passed_count: 1, total: 1 },
      ai_review: { verdict: 'approve', decision: 'escalated', test_audit_passed: false, tests_passed: true },
      completion_evidence: {
        process_exit_ok: true, host_verified: null, zero_diff: false, reviewer_verdict: 'approve', test_audit_passed: false,
      },
    }],
  };
  const app = mcpHarness(bundle, task);
  await app.flush();
  app.result({ view: 'brief', task });
  await app.flush();
  const steps = pipelineSteps(app.root);
  assert.equal(steps.Coder.detail, '进程正常退出');
  assert.equal(steps['验证'].detail, '宿主机验证快照已过期');
  assert.match(steps.Reviewer.detail, /测试真实性审查未通过/);
  const [host, review] = byClass(app.root, 'check-row');
  assert.ok(host.classList.contains('tone-warn') && host.open);
  assert.match(host.firstChild.textContent, /宿主机验证快照已过期/);
  assert.match(review.firstChild.textContent, /测试真实性审查未通过/);

  localeToggle(app).fire('click');
  assert.equal(pipelineSteps(app.root).Coder.detail, 'Process exited successfully');
  assert.equal(pipelineSteps(app.root).Verification.detail, 'Host verification snapshot is stale');
  assert.match(pipelineSteps(app.root).Reviewer.detail, /Test audit failed/);
});

test('Brief approves zero-diff completion without merge language', async () => {
  const approval = {
    approval_id: 'zero-diff', status: 'pending', is_pending: true, changed_files: [], snapshot: ['head', 'tree'],
    escalation_reason: '未产生文件变更，缺少与当前工作区快照匹配且通过的宿主机独立验证证据',
  };
  const task = {
    task_id: 'zero-diff-task', label: 'Confirm completion', kind: 'cli_exec', status: 'waiting_for_approval', approval,
    cli_spec: { sandbox: 'workspace-write' },
    rounds: [{ round: 1, outcome: 'waiting_for_approval', completion_evidence: { process_exit_ok: true, zero_diff: true } }],
  };
  const completed = { ...task, status: 'completed', approval: { ...approval, status: 'approved', is_pending: false } };
  const submitted = [];
  let finish;
  const pending = new Promise(resolve => { finish = resolve; });
  const app = mcpHarness(bundle, task, {
    hostCapabilities: { message: {} },
    resolveApproval(args) { submitted.push({ ...args }); return pending; },
    getBrief: () => ({ view: 'brief', task: completed }),
  });
  await app.flush();
  app.result({ view: 'brief', task });
  await app.flush();
  assert.ok(app.button('批准完成'));
  assert.equal(pipelineSteps(app.root).Coder.detail, '进程正常退出 · 未产生文件变更');
  localeToggle(app).fire('click');
  assert.match(app.root.textContent, /Passing independent host verification for the current worktree snapshot is missing/);
  app.button('Approve Completion').fire('click');
  assert.ok(app.button('Approving completion…').disabled);
  await app.flush();
  assert.deepEqual(submitted, [{
    task_id: task.task_id, approval_id: approval.approval_id, decision: 'approve', protocol_version: 2, steer_note: null,
  }]);
  finish({ ok: true });
  await app.flush();
  assert.match(app.root.textContent, /Task completion approved/);
  const [stamp] = byClass(app.root, 'approval-stamp');
  assert.equal(descendants(stamp).find(node => node.tag === 'text').textContent, 'COMPLETED');
});
const documentLang = app => app.document.documentElement.getAttribute('lang');

test('Locale initialization prefers saved settings, then host, then browser, with a Chinese default', async () => {
  for (const [saved, host, language, expected] of [
    ['zh', 'en-US', 'en-GB', 'zh-CN'],
    ['en', 'zh-Hant', 'zh-TW', 'en'],
    ['es', 'EN-gb', 'zh-TW', 'en'],
    [undefined, 'zh-Hant', 'en-US', 'zh-CN'],
    [undefined, 'fr-FR', 'en-CA', 'en'],
    [undefined, undefined, 'EN-us', 'en'],
    [undefined, 'english', 'fr-FR', 'zh-CN'],
    [undefined, undefined, undefined, 'zh-CN'],
  ]) {
    const storage = localeStorage(saved);
    const app = mcpHarness(bundle, {}, { hostContext: host ? { locale: host } : {}, language, storage, dashboardTasks: [] });
    await app.flush();
    await app.afterFallbackDelay();
    assert.equal(documentLang(app), expected, JSON.stringify({ saved, host, language }));
    assert.equal(localeToggle(app).textContent, expected === 'en' ? '中' : 'EN');
    assert.equal(storage.getItem('ajia-harness-locale'), saved ?? null);
  }
});

test('Host locale updates the app and a manual choice survives blocked storage and later updates', async () => {
  const denied = () => { throw new Error('Storage blocked'); };
  const app = mcpHarness(bundle, {}, { storage: { getItem: denied, setItem: denied }, dashboardTasks: [] });
  await app.flush();
  await app.afterFallbackDelay();
  assert.equal(documentLang(app), 'zh-CN');
  app.changeHostContext({ locale: 'en-AU' });
  await app.flush();
  assert.equal(documentLang(app), 'en');
  assert.equal(app.document.title, 'Ajia Harness Control Tower');
  localeToggle(app).fire('click');
  app.changeHostContext({ locale: 'en-CA' });
  await app.flush();
  assert.equal(documentLang(app), 'zh-CN');
  assert.equal(app.document.title, 'Ajia Harness 控制塔');
});

test('Review summaries use the values quoted for each round in Chinese and English', async () => {
  const r1 = 'R1 reported verdict="rework", risk_level="high", tests_passed=false.';
  const r2 = 'R2 reported verdict="approve", risk_level="low", tests_passed=true.';
  const r1English = 'R1 reported Recommend rework · High risk · Test audit failed.';
  const r2English = 'R2 reported Recommend approval · Low risk · Test audit passed.';
  const task = {
    task_id: 'cross-round-review', label: 'review: Compare rounds', status: 'completed', rework_count: 1,
    rounds: [
      { round: 1, ai_review: { verdict: 'rework', risk_level: 'high', tests_passed: false, summary: `${r2} ${r1}` } },
      { round: 2, ai_review: { verdict: 'approve', risk_level: 'low', tests_passed: true, summary: `${r1} ${r2}` } },
    ],
    final_message: `${r1} ${r2}`,
  };
  const app = mcpHarness(bundle, task);
  await app.flush();
  app.result({ view: 'brief', task });
  await app.flush();

  const reviewSummary = () => byClass(byClass(app.root, 'check-body')[0], 'rich-text')[0].textContent;
  assert.equal(reviewSummary(), `${r1} ${r2}`);
  app.button('R1').fire('click');
  assert.equal(reviewSummary(), `${r2} ${r1}`);

  localeToggle(app).fire('click');
  assert.equal(reviewSummary(), `${r2English} ${r1English}`);
  app.button('R2 · Current').fire('click');
  assert.equal(reviewSummary(), `${r1English} ${r2English}`);

  app.result({ view: 'dashboard', tasks: [task] });
  await app.flush();
  const historySummary = () => byClass(app.root, 'task-excerpt')[0].textContent;
  assert.equal(historySummary(), `${r1English} ${r2English}`);
  localeToggle(app).fire('click');
  assert.equal(historySummary(), 'R1 reported 建议返工 · 高风险 · 测试真实性审查未通过. R2 reported 建议批准 · 低风险 · 测试真实性审查通过.');
});

test('English inline status translates the current backend activity and its tooltip', async () => {
  const task = {
    task_id: 'inline-activity', status: 'running', kind: 'cli_exec',
    live_activity: { phase: 'coding', current_action: '执行命令 npm test' },
  };
  const app = mcpHarness(bundle, task, { hostContext: { locale: 'en-US' } });
  await app.flush();
  app.result({ view: 'inline', timed_out: true, task });
  await app.flush();

  const [detail] = byClass(app.root, 'inline-task-detail');
  assert.equal(detail.textContent, 'Run npm test');
  assert.equal(detail.title, 'Run npm test');
});

test('Dashboard and Brief switch languages in place, including Diff and folded activity', async () => {
  const storage = localeStorage();
  const changed_files = Array.from({ length: 9 }, (_, index) => `src/file-${index}.ts`);
  const path = changed_files[0];
  const activity = (seq, ts, kind, summary, target, source = 'coder') => ({ seq, ts, kind, summary, target, source });
  const task = {
    task_id: 'bilingual', label: 'Bilingual test task', status: 'completed', rework_count: 1,
    approval: { status: 'approved', changed_files, diff_stat: `${path} | 10 +++---` },
    rounds: [{ round: 1 }, { round: 2, ai_review: { verdict: 'approve', risk_level: 'low' } }],
    cli_spec: { prompt: 'Project goal '.repeat(36), allowed_paths: ['src/'] },
    steering_messages: [{ seq: 1, instruction: 'Keep the original instructions.' }],
    live_activity: { phase: 'completed', recent: [
      activity(1, 91, 'search', '搜索 needle', null, 'system'),
      activity(2, 92, 'read', '读取文件 src/input.ts', null),
      activity(3, 93, 'tool', '查看 target', null),
      activity(4, 100.1, 'edit', `修改文件 ${path}`, path),
      activity(5, 100.8, 'edit', `修改文件 ${path}`, path),
      activity(6, 102, 'command', '执行命令 npm test', 'npm test'),
      activity(7, 104, 'command', '命令结束 npm test', 'npm test'),
      activity(8, 106, 'command', '执行命令 npm run check', 'npm run check'),
    ] },
    events: [{ event_type: 'completed', message: 'verdict=approve, risk_level=low, tests_passed=true' }],
  };
  const otherTasks = [
    { task_id: 'rejected', status: 'cancelled', error: 'approval_rejected' },
    { task_id: 'expired', status: 'cancelled', error: 'approval_expired' },
    { task_id: 'cancelled', status: 'cancelled', error: 'cancelled_by_user' },
    { task_id: 'review-report', status: 'completed', label: 'review: Check this',
      final_message: 'verdict=rework, risk_level=medium, tests_passed=false' },
  ];
  const copied = [];
  const app = mcpHarness(bundle, task, {
    storage, dashboardTasks: [task, ...otherTasks],
    clipboard: { async writeText(text) { copied.push(text); } },
    getDiff: () => ({ diff: 'sample diff', parsed_diff: { files: [{ path, status: 'modified', hunks: [] }] } }),
  });
  await app.flush();
  await app.afterFallbackDelay();

  let toggle = localeToggle(app);
  assert.equal(toggle.title, 'Switch to English');
  assert.equal(toggle.getAttribute('aria-label'), `${toggle.textContent} · ${toggle.title}`);
  toggle.focus();
  toggle.fire('click');
  toggle = localeToggle(app);
  assert.equal(app.document.activeElement, toggle);
  assert.equal(toggle.title, '切换为中文');
  assert.equal(toggle.getAttribute('aria-label'), `${toggle.textContent} · ${toggle.title}`);
  assert.equal(documentLang(app), 'en');
  assert.equal(app.document.title, 'Ajia Harness Control Tower');
  assert.equal(storage.getItem('ajia-harness-locale'), 'en');
  assert.match(app.root.textContent, /Online.*Prune.*Live Sync.*Needs Review.*History/);
  assert.match(app.root.textContent, /Merge rejected.*Approval expired.*Cancelled by user/);
  assert.match(app.root.textContent, /Recommend rework · Medium risk · Test audit failed/);
  byClass(app.root, 'task-card').find(card => card.dataset.taskId === task.task_id).fire('click', { button: 0 });
  await app.flush();

  const tab = key => app.document.getElementById('brief-tab-' + key);
  const stamp = () => byClass(app.root, 'approval-stamp')[0];
  const stampText = name => descendants(stamp()).find(node => node.getAttribute('class') === name);
  const stampLabels = () => ['approval-stamp-subtitle', 'approval-stamp-verdict']
    .map(name => stampText(name).textContent);
  assert.deepEqual(stampLabels(), ['MERGED', 'APPROVED']);
  assert.equal(stampText('approval-stamp-verdict').getAttribute('lengthAdjust'), 'spacingAndGlyphs');
  assert.equal(stamp().getAttribute('aria-label'), 'Approval verdict: APPROVED');
  assert.match(app.root.textContent, /Control Tower.*Overview.*Code Changes.*Activity/);
  assert.match(app.root.textContent, /Rework #1.*R2 · Current.*Changed Files.*Automated Checks.*Task Goal/);
  assert.equal(byClass(app.root, 'goal-toggle')[0].getAttribute('aria-label'), 'Expand full goal');
  byClass(app.root, 'brief-copy-id')[0].fire('click');
  await app.flush();
  assert.match(app.root.textContent, /Copied task ID: bilingual/);

  tab('diff').fire('click');
  await app.flush();
  assert.match(app.root.textContent, /Diff Stat.*All files \(9\).*Unified.*Split.*Copy Diff.*Open Source/);
  assert.equal(byClass(app.root, 'diff-refresh')[0].title, 'Refresh Diff');
  app.button('Copy Diff').fire('click');
  await app.flush();
  assert.ok(app.button('Copied'));
  assert.deepEqual(copied, [task.task_id, 'sample diff']);

  tab('activity').fire('click');
  assert.match(app.root.textContent, /Live Activity.*Workspace Contract.*Rework History.*Task Events/);
  const summaries = () => byClass(app.root, 'live-event-summary').map(node => node.textContent);
  assert.deepEqual(summaries(), ['Run npm run check', 'Finished npm test', `Edit ${path}`, 'Inspect target', 'Read src/input.ts', 'Search needle']);
  assert.equal(byClass(app.root, 'live-event-duration')[0].textContent, '2.0s');
  assert.equal(byClass(app.root, 'live-event-repeat')[0].textContent, '×2');
  assert.equal(byClass(app.root, 'live-event-icon')[0].getAttribute('aria-label'), 'Command');
  assert.equal(byClass(app.root, 'live-event-source').at(-1).textContent, 'System');
  assert.match(app.root.textContent, /Recommend approval · Low risk · Test audit passed/);
  localeToggle(app).focus();
  localeToggle(app).fire('click');
  assert.equal(documentLang(app), 'zh-CN');
  assert.equal(storage.getItem('ajia-harness-locale'), 'zh');
  assert.equal(app.document.activeElement, localeToggle(app));
  assert.equal(tab('activity').getAttribute('aria-selected'), 'true');
  assert.deepEqual(stampLabels(), ['APPROVED', '已批准']);
  assert.deepEqual(summaries(), ['执行命令 npm run check', 'npm test', `修改文件 ${path}`, '查看 target', '读取文件 src/input.ts', '搜索 needle']);
  assert.equal(byClass(app.root, 'live-event-repeat')[0].textContent, '×2');
  assert.match(app.root.textContent, /已复制任务 ID：bilingual/);

  const reopened = mcpHarness(bundle, task, { storage, hostContext: { locale: 'en-US' } });
  await reopened.flush();
  assert.equal(documentLang(reopened), 'zh-CN');
});

test('Pending Approval actions, warnings, presets, and spinner follow the selected language', async () => {
  for (const [decision, activeLabel, expected] of [
    ['approve', 'Merging…', 'Approve & Merge'],
    ['rework', 'Requesting Rework…', 'Request Rework'],
    ['reject', 'Discarding…', 'Confirm Discard'],
    ['continue_review', 'Continuing…', 'Continue Review'],
  ]) {
    const bypassed = decision === 'continue_review';
    const task = { task_id: decision, status: 'waiting_for_approval', kind: 'cli_exec', approval: {
      status: 'pending', is_pending: true, approval_id: 'pending', remaining_sec: 65,
      ...(bypassed ? { review_bypassed: true, missing_gates: ['prechecks'], can_continue_review: true } : {}),
    } };
    let settle;
    const submitted = [];
    const app = mcpHarness(bundle, task, {
      resolveApproval(args) { submitted.push(args); return new Promise(resolve => { settle = resolve; }); },
    });
    await app.flush();
    app.result({ view: 'brief', task });
    await app.flush();
    localeToggle(app).fire('click');

    assert.match(app.root.textContent, /Approval Required.*01:05 left/);
    const countdown = [...app.intervals.values()].find(timer => timer.ms === 1000);
    countdown.fn();
    assert.match(app.root.textContent, /01:04 left/);
    for (const label of [bypassed ? 'Merge Without Review' : 'Approve & Merge', 'Rework', 'Discard']) {
      assert.ok(app.button(label), label);
    }
    if (decision === 'reject') {
      app.button('Discard').fire('click');
      assert.match(app.root.textContent, /permanently discard/);
      assert.equal(submitted.length, 0);
    }
    if (decision === 'rework') {
      app.button('Rework').fire('click');
      const preset = 'Add or fix unit tests and make sure all tests pass.';
      app.button(preset).fire('click');
      assert.equal(app.document.getElementById('brief-steer-draft').value, preset);
    }
    app.button(expected).fire('click');
    assert.ok(app.button(activeLabel).firstChild.classList.contains('is-spinning'));
    await app.flush();
    assert.equal(submitted[0].decision, decision);
    localeToggle(app).fire('click');
    assert.equal(documentLang(app), 'zh-CN');
    assert.match(byClass(app.root, 'approval-action-active')[0].textContent, /正在/);
    localeToggle(app).fire('click');
    assert.ok(app.button(activeLabel).disabled);
    settle({ ok: false, error: 'Test response' });
    await app.flush();
    assert.match(app.root.textContent, /Could not submit decision: Test response/);
  }
});

test('All English approval stamps use the labels for their resolution', async () => {
  const app = mcpHarness(bundle, {}, { hostContext: { locale: 'en-US' } });
  await app.flush();
  for (const [status, decision, subtitle, verdict] of [
    ['approved', 'auto_approved', 'AI REVIEW', 'AUTO PASS'],
    ['rework', undefined, 'ROUND', 'REWORK'],
    ['rejected', undefined, 'DISCARDED', 'REJECTED'],
    ['continued', undefined, 'RELEASED', 'CONTINUED'],
    ['expired', undefined, 'TIMEOUT', 'EXPIRED'],
  ]) {
    app.result({ view: 'brief', task: {
      task_id: status, status: 'completed', approval: { status, is_pending: false },
      ...(decision ? { ai_review: { decision } } : {}),
    } });
    await app.flush();
    const [stamp] = byClass(app.root, 'approval-stamp');
    const [svg] = stamp.children;
    const labels = descendants(svg).filter(node => node.tag === 'text');
    assert.equal(svg.getAttribute('viewBox'), '0 0 88 88');
    assert.deepEqual(labels.slice(0, 2).map(node => node.textContent), [subtitle, verdict]);
    assert.doesNotMatch(stamp.textContent, /\p{Script=Han}/u);
  }
});

test('MCP App remembers language preference across reopens even when storage is blocked', async () => {
  const denied = () => { throw new Error('Storage blocked'); };
  let serverPrefs = {};
  const savedCalls = [];
  const first = mcpHarness(bundle, {}, {
    hostContext: { locale: 'en-US' },
    storage: { getItem: denied, setItem: denied },
    getDashboard: () => ({ view: 'dashboard', tasks: [], ui_preferences: { ...serverPrefs } }),
    setUiPreferences: args => {
      savedCalls.push({ ...args });
      serverPrefs = { locale: args.locale };
      return { ok: true, ui_preferences: { ...serverPrefs } };
    },
  });
  await first.flush();
  await first.afterFallbackDelay();
  assert.equal(documentLang(first), 'en');

  localeToggle(first).fire('click');
  assert.equal(documentLang(first), 'zh-CN');
  await first.flush();
  assert.deepEqual(savedCalls, [{ locale: 'zh' }]);
  assert.deepEqual(serverPrefs, { locale: 'zh' });

  // Reopen in a fresh sandboxed iframe with blocked storage and an English host locale.
  const reopened = mcpHarness(bundle, {}, {
    hostContext: { locale: 'en-US' },
    storage: { getItem: denied, setItem: denied },
    getDashboard: () => ({ view: 'dashboard', tasks: [], ui_preferences: { ...serverPrefs } }),
  });
  await reopened.flush();
  await reopened.afterFallbackDelay();
  assert.equal(documentLang(reopened), 'zh-CN');
  assert.equal(localeToggle(reopened).textContent, 'EN');

  // Subsequent host locale changes must not override the persisted server preference.
  reopened.changeHostContext({ locale: 'en-CA' });
  await reopened.flush();
  assert.equal(documentLang(reopened), 'zh-CN');
});

test('In-flight dashboard refresh does not revert a toggled locale and rapid toggles coalesce', async () => {
  let resolvePoll;
  let pollCount = 0;
  const saveCalls = [];
  const saveResolvers = [];
  const app = mcpHarness(bundle, {}, {
    getDashboard: () => {
      pollCount += 1;
      if (pollCount === 1) return { view: 'dashboard', tasks: [], ui_preferences: { locale: 'zh' } };
      return new Promise(resolve => { resolvePoll = resolve; });
    },
    setUiPreferences: args => {
      saveCalls.push(args.locale);
      return new Promise(resolve => { saveResolvers.push(() => resolve({ ok: true, ui_preferences: { locale: args.locale } })); });
    },
  });
  await app.flush();
  await app.afterFallbackDelay();
  assert.equal(documentLang(app), 'zh-CN');

  // Trigger a refresh that stays in-flight while the user rapidly toggles language.
  byClass(app.root, 'refresh-action')[0].fire('click');
  await app.flush();
  assert.equal(typeof resolvePoll, 'function');

  localeToggle(app).fire('click'); // zh -> en (starts save #1)
  localeToggle(app).fire('click'); // en -> zh (queued)
  localeToggle(app).fire('click'); // zh -> en (replaces queued)
  assert.equal(documentLang(app), 'en');
  await app.flush();
  assert.deepEqual(saveCalls, ['en']);

  // Stale refresh returns old 'zh' while save is still pending: must be ignored.
  resolvePoll({ view: 'dashboard', tasks: [], ui_preferences: { locale: 'zh' } });
  await app.flush();
  assert.equal(documentLang(app), 'en');

  // Finish save #1 and the single coalesced follow-up save #2.
  saveResolvers.shift()();
  await app.flush();
  assert.deepEqual(saveCalls, ['en', 'en']);
  saveResolvers.shift()();
  await app.flush();
  assert.equal(documentLang(app), 'en');
});

test('Failed preference save keeps manual session locale against stale server polls', async () => {
  const app = mcpHarness(bundle, {}, {
    getDashboard: () => ({ view: 'dashboard', tasks: [], ui_preferences: { locale: 'zh' } }),
    setUiPreferences: () => ({ ok: false, error: 'daemon offline' }),
  });
  await app.flush();
  await app.afterFallbackDelay();
  assert.equal(documentLang(app), 'zh-CN');

  localeToggle(app).fire('click');
  await app.flush();
  assert.equal(documentLang(app), 'en');

  byClass(app.root, 'refresh-action')[0].fire('click');
  await app.flush();
  assert.equal(documentLang(app), 'en');
});

test('Standalone Web UI applies bootstrapped server locale over stale localStorage and posts updates', async () => {
  const storage = localeStorage('zh');
  const web = webHarness(bundle, {
    storage,
    language: 'zh-CN',
    bootstrap: { view: 'dashboard', tasks: [], ui_preferences: { locale: 'en' } },
    fetchHandler: async (url, { method, body }) => {
      if (url === '/api/ui-preferences' && method === 'POST') {
        return { ok: true, status: 200, json: async () => ({ ok: true, ui_preferences: { locale: body.locale } }) };
      }
      return { ok: true, status: 200, json: async () => ({ view: 'dashboard', tasks: [], ui_preferences: { locale: 'zh' } }) };
    },
  });
  await web.flush();
  assert.equal(documentLang(web), 'en');
  assert.equal(storage.getItem('ajia-harness-locale'), 'en');

  localeToggle(web).fire('click');
  await web.flush();
  assert.equal(documentLang(web), 'zh-CN');
  assert.equal(storage.getItem('ajia-harness-locale'), 'zh');
  assert.deepEqual(web.requests, [{ url: '/api/ui-preferences', method: 'POST', body: { locale: 'zh' } }]);
});

test('Dashboard first-run example only copies the read-only prompt and never sends a chat message', async () => {
  const copied = [];
  const app = mcpHarness(bundle, {}, { clipboard: { writeText: async text => copied.push(text) } });
  await app.flush();
  app.result({ view: 'dashboard', tasks: [] });
  await app.flush();
  app.button('复制指令').fire('click');
  await app.flush();
  assert.equal(copied.length, 1);
  assert.match(copied[0], /reviewer/);
  assert.deepEqual(app.outgoing, []);
  assert.deepEqual(app.messages, []);
  assert.match(app.root.textContent, /已复制示例/);
});

test('Dashboard searches collapsed history by repository and skips unchanged polling redraws', async () => {
  const task = { task_id: 'archived', status: 'completed', last_event_seq: 5, cli_spec: { repo_root: '/repo/dahlia' } };
  const app = mcpHarness(bundle, task);
  await app.flush();
  await app.afterFallbackDelay();
  app.button('折叠').fire('click');
  const input = byClass(app.root, 'search-input')[0];
  input.value = 'DAHLIA';
  input.fire('input');
  const row = byClass(app.root, 'history-row')[0];
  assert.equal(row.dataset.taskId, 'archived');
  [...app.intervals.values()].find(timer => timer.ms === 5000).fn();
  await app.flush();
  assert.equal(byClass(app.root, 'history-row')[0] === row, true);
});

test('A malformed dashboard response offers a retry and never renders an actionable task', async () => {
  const app = mcpHarness(bundle, { task_id: 'fresh', status: 'completed' });
  await app.flush();
  app.result({ view: 'dashboard', tasks: [null] });
  await app.flush();
  assert.match(app.root.textContent, /无效数据/);
  assert.equal(byClass(app.root, 'task-card').length, 0);
  byClass(app.root, 'refresh-action')[0].fire('click');
  await app.flush();
  assert.equal(byClass(app.root, 'task-card')[0].dataset.taskId, 'fresh');
});

test('A cancelled task retaining an old request has no approval actions or timeout stamp', async () => {
  const task = { task_id: 'retained', kind: 'cli_exec', status: 'cancelled', worktree_path: '/missing',
    worktree_exists: false, thread_id: 'session', approval: { approval_id: 'old', status: 'pending', is_pending: true } };
  const app = mcpHarness(bundle, task);
  await app.flush();
  app.result({ view: 'brief', task });
  await app.flush();
  assert.equal(byClass(app.root, 'decision-actions').length, 0);
  assert.equal(byClass(app.root, 'approval-stamp').length, 0);
  assert.ok(app.button('重新执行'));
  assert.equal(app.button('继续执行'), undefined);
});

test('Only the current round can be approved and an armed discard cannot cross approval IDs', async () => {
  const task = { task_id: 'same-task', kind: 'cli_exec', status: 'waiting_for_approval', last_event_seq: 1, rework_count: 1,
    rounds: [{ round: 1 }, { round: 2 }],
    approval: { status: 'pending', is_pending: true, approval_id: 'one', checkpoint_round: 2 } };
  const replaced = { ...task, approval: { ...task.approval, approval_id: 'two' } };
  const app = mcpHarness(bundle, task, { getBrief: () => ({ task: replaced }) });
  await app.flush();
  app.result({ view: 'brief', task });
  await app.flush();
  app.button('R1').fire('click');
  assert.equal(byClass(app.root, 'decision-actions').length, 0);
  app.button('返回 R2 审批').fire('click');
  app.button('拒绝并丢弃').fire('click', { detail: 1 });
  const confirm = app.button('确认拒绝并丢弃');
  confirm.fire('click', { detail: 2 });
  assert.deepEqual(app.outgoing, []);
  [...app.intervals.values()].find(timer => timer.ms === 12000).fn();
  await app.flush();
  assert.ok(app.button('拒绝并丢弃'));
  assert.equal(app.button('确认拒绝并丢弃'), undefined);
  confirm.fire('click', { detail: 1 });
  await app.flush();
  assert.deepEqual(app.outgoing, ['app_get_task_brief']);
});

test('An expired server deadline disables decisions even if the browser suspended its timer', async () => {
  const task = { task_id: 'deadline', status: 'waiting_for_approval',
    approval: { status: 'pending', is_pending: true, approval_id: 'old', expires_at: Date.now() / 1000 - 3, remaining_sec: 80 } };
  const app = mcpHarness(bundle, task);
  await app.flush();
  app.result({ view: 'brief', task });
  await app.flush();
  assert.equal(app.button('批准并合并'), undefined);
  assert.match(app.root.textContent, /审批已过期/);
});

test('Unchanged polls leave edits in place and a failed poll suspends decisions until resync', async () => {
  const task = { task_id: 'sync', status: 'waiting_for_approval', last_event_seq: 40,
    approval: { status: 'pending', is_pending: true, approval_id: 'pending', remaining_sec: 45 } };
  let result = { task };
  const app = mcpHarness(bundle, task, { getBrief: () => result });
  await app.flush();
  app.result({ view: 'brief', task });
  await app.flush();
  app.button('打回返工').fire('click');
  const draft = app.document.getElementById('brief-steer-draft');
  draft.value = '保留这段中文';
  draft.fire('input');
  const poll = async () => {
    [...app.intervals.values()].find(timer => timer.ms === 12000).fn();
    await app.flush();
  };
  await poll();
  assert.equal(draft === app.document.getElementById('brief-steer-draft'), true);
  result = { error: 'connection lost' };
  await poll();
  assert.equal(app.button('批准并合并'), undefined);
  assert.match(app.root.textContent, /状态同步失败/);
  result = { task };
  await poll();
  assert.equal(app.document.getElementById('brief-steer-draft').value, draft.value);
  assert.ok(app.button('批准并合并'));
});

test('A retry remains locked through re-render and opens its new task exactly once', async () => {
  const task = { task_id: 'original', status: 'failed', kind: 'cli_exec', thread_id: 'session' };
  const fresh = { ...task, task_id: 'new-attempt', status: 'queued' };
  let finish;
  const requests = [];
  const app = mcpHarness(bundle, task, {
    recoverTask: () => new Promise(resolve => { finish = resolve; }),
    getBrief: args => { requests.push(args.task_id); return { task: fresh }; },
  });
  await app.flush();
  app.result({ view: 'brief', task });
  await app.flush();
  const retry = app.button('重新执行');
  retry.fire('click');
  retry.fire('click');
  await app.flush();
  assert.equal(app.button('继续执行').disabled, true);
  assert.deepEqual(app.outgoing, ['app_retry_task']);
  finish({ ok: true, task: fresh });
  await app.flush();
  assert.deepEqual(requests, ['new-attempt']);
  assert.match(app.root.textContent, /new-attempt/);
});

test('A live diff survives idle polls, changes after a write and rejects mismatched results', async () => {
  const task = { task_id: 'live-diff', kind: 'cli_exec', status: 'running', last_event_seq: 1,
    live_activity: { phase: 'coding', recent: [] } };
  let current = task;
  let count = 0;
  const app = mcpHarness(bundle, task, {
    getBrief: () => ({ task: current }),
    getDiff: () => ({
      task_id: ++count === 1 ? task.task_id : 'wrong',
      parsed_diff: { files: [{ path: 'example.ts', status: 'modified', hunks: [] }] },
    }),
  });
  await app.flush();
  app.result({ view: 'brief', task });
  await app.flush();
  app.document.getElementById('brief-tab-diff').fire('click');
  await app.flush();
  const poll = async () => {
    [...app.intervals.values()].find(timer => timer.ms === 3000).fn();
    await app.flush();
  };
  await poll();
  assert.equal(count, 1);
  current = { ...task, last_event_seq: 2, live_activity: { ...task.live_activity, recent: [{ seq: 2, kind: 'edit', summary: 'edit' }] } };
  await poll();
  assert.equal(count, 2);
  assert.match(app.root.textContent, /无效数据/);
  assert.equal(byClass(app.root, 'diff-file-card').length, 0);
});

test('A web session error offers a login link and preserves the draft without repeating a write', async () => {
  const task = { task_id: 'expired-session', status: 'waiting_for_approval',
    approval: { status: 'pending', is_pending: true, approval_id: 'expired-session' } };
  const web = webHarness(bundle, {
    bootstrap: { view: 'brief', task },
    fetchHandler: async () => ({ ok: false, status: 403, json: async () => ({ error: 'Unauthorized' }) }),
  });
  await web.flush();
  web.button('打回返工').fire('click');
  const draft = web.document.getElementById('brief-steer-draft');
  draft.value = '继续完善测试';
  draft.fire('input');
  web.button('发送返工指令').fire('click');
  await web.flush();
  const [signIn] = byClass(web.root, 'toast-login');
  assert.equal(signIn.href, '/approval-login');
  assert.equal(signIn.target, '_blank');
  assert.equal(web.document.getElementById('brief-steer-draft').value, draft.value);
  assert.equal(web.requests.filter(r => r.method === 'POST').length, 1);
});

test('Web transport treats explicit failure, empty payloads and invalid JSON as failed mutations', async () => {
  const task = { task_id: 'retry-invalid', status: 'failed', kind: 'cli_exec' };
  for (const json of [async () => ({ ok: false }), async () => ({}), async () => { throw new SyntaxError(); }]) {
    const web = webHarness(bundle, {
      bootstrap: { view: 'dashboard', tasks: [task] },
      fetchHandler: async (_url, init) => ({ ok: true, status: 200, json: init.method === 'POST' ? json : async () => ({ tasks: [task] }) }),
    });
    await web.flush();
    web.button('重新执行').fire('click');
    await web.flush();
    assert.equal(byClass(web.root, 'toast-message')[0].getAttribute('role'), 'alert');
    assert.doesNotMatch(web.root.textContent, /已重新触发任务/);
  }
});

test('Navigating back during retry unlocks the history row and does not hijack the next view', async () => {
  const task = { task_id: 'retry-across-views', status: 'failed', kind: 'cli_exec', last_event_seq: 20 };
  const newTask = { ...task, task_id: 'fresh-retry', status: 'queued', last_event_seq: 1 };
  let finish;
  let tasks = [task];
  const app = mcpHarness(bundle, task, {
    getDashboard: () => ({ tasks }),
    recoverTask: () => new Promise(resolve => { finish = resolve; }),
  });
  await app.flush();
  await app.afterFallbackDelay();
  byClass(app.root, 'task-card')[0].fire('click', { button: 0 });
  await app.flush();
  app.button('重新执行').fire('click');
  await app.flush();
  app.button('返回控制塔').fire('click');
  await app.flush();
  assert.equal(app.button('重新执行').disabled, true);
  tasks = [newTask, task];
  finish({ ok: true, task: newTask });
  await app.flush();
  assert.equal(app.button('重新执行').disabled, false);
  assert.equal(byClass(app.root, 'dashboard-header').length, 1);
  assert.equal(byClass(app.root, 'task-card').length, 2);
  assert.match(byClass(app.root, 'toast-message')[0].textContent, /fresh-retry/);
});

test('The second click of a double-click cannot cancel a task', async () => {
  const task = { task_id: 'double-click', status: 'running', kind: 'cli_exec' };
  const app = mcpHarness(bundle, task);
  await app.flush();
  app.result({ view: 'brief', task });
  await app.flush();
  app.button('停止并取消').fire('click', { detail: 1 });
  app.button('确认停止').fire('click', { detail: 2 });
  await app.flush();
  assert.deepEqual(app.outgoing, []);
  assert.ok(app.button('确认停止'));
});

test('An incomplete prune keeps the task visible and does not offer resume for that worktree', async () => {
  const task = { task_id: 'cleanup-retry', kind: 'cli_exec', status: 'failed', worktree_path: '/tmp/tree' };
  const web = webHarness(bundle, {
    bootstrap: { view: 'dashboard', tasks: [task] },
    fetchHandler: async (_, init) => ({ ok: true, status: 200, json: async () => init.method === 'POST'
      ? { pruned: [] } : { tasks: [{ ...task, pending_cleanup: { prune: true } }] } }),
  });
  await web.flush();
  assert.ok(web.button('继续执行'));
  web.button('清理历史').fire('click');
  web.button('确认清理').fire('click');
  await web.flush();
  assert.match(byClass(web.root, 'toast-message')[0].textContent, /记录已保留/);
  assert.match(byClass(web.root, 'history-row')[0].textContent, /清理待重试/);
  assert.equal(web.button('继续执行'), undefined);
});

test('Preflight defaults to all roles, checks only on request, preserves input on refresh and clears stale results', async () => {
  const calls = [];
  const app = mcpHarness(bundle, {}, {
    getRoles(args) {
      calls.push({ ...args });
      if (!args.repo_root) return { roles: { reviewer: {}, coder: {}, custom: {} } };
      if (args.role === 'reviewer') {
        return { preflight: {
          status: 'ready', can_dispatch: true, merge: 'not_applicable', sandbox: 'read-only',
          worker: { agent: 'codex', available: true, auth: 'not_checked' },
          issues: [],
        } };
      }
      return { preflight: {
        status: 'warning', can_dispatch: true, merge: 'manual', git: 'ready', sandbox: 'workspace-write', verify_command_count: 0,
        worker: { agent: 'codex', available: true, auth: 'not_checked' },
        issues: [{ code: 'verification_missing', level: 'warning', hint: '请配置 repo_verify_commands' }],
      } };
    },
  });
  await app.flush();
  app.result({ view: 'dashboard', tasks: [] });
  await app.flush();
  const field = name => byClass(app.root, 'preflight-' + name)[0];
  assert.equal(field('toggle').getAttribute('aria-expanded'), 'false');
  assert.deepEqual(calls, []);
  field('toggle').fire('click');
  await app.flush();
  assert.deepEqual(calls, [{}]);
  assert.equal(field('role').value, '__all__');
  assert.equal(field('submit').disabled, true);
  field('repo').value = '/my project';
  field('repo').fire('input');
  field('submit').fire('click');
  await app.flush();
  assert.deepEqual(calls.slice(1), [
    { role: 'reviewer', repo_root: '/my project', check_auth: false },
    { role: 'coder', repo_root: '/my project', check_auth: false },
    { role: 'custom', repo_root: '/my project', check_auth: false },
  ]);
  assert.match(field('report').textContent, /全部角色可派单.*3\/3 可派单.*未查登录.*repo_verify_commands/);
  assert.equal(byClass(app.root, 'preflight-role-item').length, 3);
  assert.equal(byClass(app.root, 'preflight-issue').length, 1);
  app.result({ view: 'dashboard', tasks: [] });
  await app.flush();
  assert.equal(field('repo').value, '/my project');
  assert.ok(field('report'));
  assert.equal(calls.length, 4);
  field('role').value = 'coder';
  field('role').fire('change');
  assert.equal(field('report'), undefined);
  field('submit').fire('click');
  await app.flush();
  assert.deepEqual(calls[4], { role: 'coder', repo_root: '/my project', check_auth: false });
  assert.match(field('report').textContent, /可派单，需人工确认合并.*未查登录.*repo_verify_commands/);
  assert.equal(app.outgoing.length, 5);
  assert.deepEqual(app.messages, []);
});

test('Standalone Web UI reports preflight blockers and sends login opt-in only with the preview', async () => {
  const web = webHarness(bundle, {
    language: 'en-US', bootstrap: { view: 'dashboard', tasks: [] },
    fetchHandler: async url => ({ ok: true, status: 200, json: async () => {
      if (url === '/roles') return { roles: { claude_coder: {} } };
      if (url === '/roles/preflight') return { preflight: {
        status: 'blocked', can_dispatch: false, merge: 'blocked',
        worker: { agent: 'claude', available: true, auth: 'signed_out' },
        issues: [{ code: 'signed_out', agent: 'claude' }],
      } };
      return { view: 'dashboard', tasks: [] };
    } }),
  });
  await web.flush();
  const field = name => byClass(web.root, 'preflight-' + name)[0];
  const before = web.requests.length;
  field('toggle').fire('click');
  await web.flush();
  field('repo').value = '/repo';
  field('repo').fire('input');
  const auth = field('auth').children[0];
  auth.checked = true;
  auth.fire('change');
  field('repo').fire('keydown', { key: 'Enter' });
  await web.flush();
  assert.deepEqual(web.requests.slice(before), [
    { url: '/roles', method: 'GET', body: null },
    { url: '/roles/preflight', method: 'POST', body: { role: 'claude_coder', repo_root: '/repo', check_auth: true } },
  ]);
  assert.match(field('report').textContent, /Resolve blockers first.*signed out.*claude auth login/);
});

test('Preflight trigger lives in the header toolbar, prefills recent repo, toggles cleanly with prune, and sizes all panel icons', async () => {
  const css = html.match(/<style>([\s\S]+?)<\/style>/)[1];
  for (const selector of [
    '.preflight-icon svg',
    '.preflight-close svg',
    '.preflight-repo-chip svg',
    '.preflight-submit svg',
    '.preflight-headline svg',
    '.preflight-role-icon svg',
    '.preflight-issue-icon svg',
  ]) {
    const escaped = selector.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
    assert.match(css, new RegExp(`${escaped}\\s*\\{[^}]*width:\\s*\\d+px;[^}]*height:\\s*\\d+px;`));
  }

  const tasks = [
    { task_id: 't-recent-1', status: 'completed', cli_spec: { repo_root: '/work/demo-repo' } },
    { task_id: 't-recent-2', status: 'completed', cli_spec: { repo_root: '/work/other-repo' } },
  ];
  const app = mcpHarness(bundle, tasks[0], {
    getRoles: () => ({ roles: { coder: {}, reviewer: {} } }),
  });
  await app.flush();
  app.result({ view: 'dashboard', tasks });
  await app.flush();

  const toolbar = byClass(app.root, 'top-bar-right')[0];
  const toggle = byClass(toolbar, 'preflight-toggle')[0];
  assert.ok(toggle, 'preflight toggle should live inside top-bar-right');
  assert.equal(byClass(app.root, 'preflight-card').length, 0);

  toggle.fire('click');
  await app.flush();
  assert.equal(byClass(app.root, 'preflight-card').length, 1);
  assert.equal(byClass(app.root, 'preflight-repo')[0].value, '/work/demo-repo');
  assert.equal(byClass(app.root, 'preflight-role')[0].value, '__all__');

  const chips = byClass(app.root, 'preflight-repo-chip');
  assert.equal(chips.length, 2);
  assert.equal(chips[1].title, '/work/other-repo');
  chips[1].fire('click');
  assert.equal(byClass(app.root, 'preflight-repo')[0].value, '/work/other-repo');

  app.button('清理历史').fire('click');
  assert.equal(byClass(app.root, 'preflight-card').length, 0);
  assert.equal(byClass(app.root, 'prune-prompt').length, 1);

  byClass(byClass(app.root, 'top-bar-right')[0], 'preflight-toggle')[0].fire('click');
  await app.flush();
  assert.equal(byClass(app.root, 'prune-prompt').length, 0);
  assert.equal(byClass(app.root, 'preflight-card').length, 1);

  byClass(app.root, 'preflight-close')[0].fire('click');
  assert.equal(byClass(app.root, 'preflight-card').length, 0);
});

test('Task error translation formats cli_timeout_after_<N>s in Chinese and English', async () => {
  const task = { task_id: 'timeout-after', status: 'failed', error: 'cli_timeout_after_5s' };
  const app = mcpHarness(bundle, task);
  await app.flush();
  app.result({ view: 'dashboard', tasks: [task] });
  await app.flush();
  assert.equal(byClass(app.root, 'task-excerpt')[0].textContent, '执行超时（5 秒）');

  app.button('EN').fire('click');
  await app.flush();
  assert.equal(byClass(app.root, 'task-excerpt')[0].textContent, 'Execution timed out (5s)');
});

test('Multi-role preflight distinguishes partial check failures from blocked roles', async () => {
  const ready = {
    status: 'ready', can_dispatch: true, merge: 'not_applicable', sandbox: 'read-only',
    worker: { agent: 'codex', available: true, auth: 'not_checked' }, issues: [],
  };
  const blocked = {
    status: 'blocked', can_dispatch: false, merge: 'blocked', sandbox: 'workspace-write',
    worker: { agent: 'claude', available: true, auth: 'signed_out' },
    issues: [{ code: 'signed_out', level: 'block', agent: 'claude' }],
  };
  let mode = 'partial-fail';
  const app = mcpHarness(bundle, {}, {
    getRoles(args) {
      if (!args.repo_root) return { roles: { reviewer: {}, coder: {}, claude_coder: {} } };
      if (args.role === 'reviewer') return { preflight: ready };
      if (args.role === 'coder') return { error: 'daemon timeout' };
      return { preflight: mode === 'partial-fail' ? ready : blocked };
    },
  });
  await app.flush();
  app.result({ view: 'dashboard', tasks: [] });
  await app.flush();
  const field = name => byClass(app.root, 'preflight-' + name)[0];
  field('toggle').fire('click');
  await app.flush();
  field('repo').value = '/repo';
  field('repo').fire('input');
  field('submit').fire('click');
  await app.flush();
  assert.equal(byClass(field('report'), 'preflight-headline')[0].textContent.trim(), '部分角色检查失败');
  assert.doesNotMatch(field('report').textContent, /部分角色无法派单/);

  mode = 'mixed';
  field('submit').fire('click');
  await app.flush();
  assert.equal(byClass(field('report'), 'preflight-headline')[0].textContent.trim(), '部分角色无法派单，另有检查失败');
});
