// Run the generated bundle against an in-memory MCP host: node web/tests/notice_card.cjs
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');
const { descendants, harness, mockLegacyCopy } = require('./dom_harness.cjs');

const html = fs.readFileSync(path.join(__dirname, '../notice_card.html'), 'utf8');
const css = html.match(/<style>([\s\S]+)<\/style>/)[1];
const bundle = new vm.Script(html.match(/<script>([\s\S]+)<\/script>/)[1], { filename: 'notice_card.html' });
const date = new Date(2026, 11, 10, 9, 7, 45);
const card = {
  tone: 'warn', status_label: '自动返工', headline: 'AI 已发起返工', summary: '缺少回归覆盖。',
  task_title: '完善通知卡片', task_id: 'task_example', meta: 'R1 → R2 · 3 个文件', created_at: date.getTime() / 1000,
};

function mount({ clipboardBlocked = false, frameOrigin = 'https://app.example' } = {}) {
  const { window, document, context, timers } = harness();
  const root = document.getElementById('notice-root');
  document.body.append(root);
  const styles = new Map();
  document.documentElement.style.setProperty = (key, value) => styles.set(key, value);
  document.documentElement.getBoundingClientRect = () => ({ height: root.firstChild?.tag === 'article' ? 95.5 : 40 });
  const frames = [];
  const observed = [];
  let onResize;
  const messages = [];
  const clipboardWrites = [];
  const origin = 'https://host.example';
  const receive = message => window.message({ source: window.parent, origin, data: { jsonrpc: '2.0', ...message } });
  window.parent = {
    postMessage({ jsonrpc, id, method, params }, targetOrigin) {
      assert.equal(jsonrpc, '2.0');
      messages.push({ method, id, params, targetOrigin });
      if (method === 'ui/initialize') {
        receive({ id, result: {
          protocolVersion: params.protocolVersion, hostInfo: { name: 'Test host', version: '1' },
          hostCapabilities: {}, hostContext: { theme: 'dark', styles: { variables: { '--color-background-primary': '#222' } } },
        } });
      }
    },
  };
  Object.assign(window, {
    origin: frameOrigin,
    innerWidth: 540,
    setTimeout: context.setTimeout,
    clearTimeout: context.clearTimeout,
    removeEventListener(name) { delete this[name]; },
  });
  window.location.origin = 'https://app.example';
  Object.assign(context, {
    requestAnimationFrame(callback) { frames.push(callback); },
    ResizeObserver: class {
      constructor(callback) { onResize = callback; }
      observe(element) { observed.push(element); }
    },
    navigator: { clipboard: { async writeText(text) {
      clipboardWrites.push(text);
      if (clipboardBlocked) throw new DOMException('Clipboard API denied by host', 'NotAllowedError');
    } } },
  });
  bundle.runInContext(context, { displayErrors: false });
  return {
    root, document, timers, styles, clipboardWrites, messages, observed, origin,
    flush: () => new Promise(resolve => setImmediate(resolve)),
    runFrame: () => frames.splice(0).forEach(callback => callback()),
    resize: () => onResize(),
    notify: (method, params) => receive({ method: `ui/notifications/${method}`, params }),
  };
}

test('generated card embeds the locked styles with no external assets or animation', () => {
  assert.match(html, /id="notice-root"/);
  assert.doesNotMatch(html, /<script[^>]+src=|<link\b|<iframe\b/);
  for (const [selector, rules] of Object.entries({
    body: ['background:transparent'],
    '.notice-card': ['grid-template-columns:26px minmax(0,1fr)', 'gap:12px'],
    '.notice-rail': ['width:26px'],
    '.notice-badge': ['width:26px', 'height:26px', 'border-radius:7px'],
    '.notice-dot': ['width:7px', 'height:7px', 'border:2px solid var(--canvas)', 'background:var(--fg)'],
    '.notice-stem': ['width:1px'],
    '.notice-header': ['justify-content:space-between'],
    '.notice-headline': ['font-size:15.5px', 'font-weight:550', 'line-height:1.45'],
    '.notice-summary,.notice-placeholder': ['font-size:14.5px', 'line-height:1.55'],
    '.notice-footer': ['font-size:13px', 'color:var(--secondary)'],
    '.notice-time': ['text-align:right'],
    '.status-pill': ['font-size:12.5px', 'padding:1.5px 8.5px', 'border-radius:999px',
      'color:var(--fg)', 'background:var(--bg)', 'border:1px solid var(--bd)'],
    '.notice-arrow': ['font-family:var(--font-sans)'],
  })) {
    const start = css.indexOf(`${selector}{`);
    assert.ok(start >= 0, selector);
    const block = css.slice(start, css.indexOf('}', start));
    for (const rule of rules) assert.ok(block.includes(rule), `${selector} ${rule}`);
  }
  assert.match(css, /--canvas:\s*var\(--color-background-primary,\s*light-dark\(/);
  assert.match(css, /--secondary:\s*var\(--color-text-secondary,\s*light-dark\(/);
  assert.match(css, /--font-sans:[^;}]*,\s*sans-serif/);
  assert.doesNotMatch(css, /animation|@keyframes/);
});

test('inline tool result renders the timeline, reports its size, follows host themes and copies the task ID', async () => {
  const ui = mount();
  await ui.flush();
  const [initialize, initialized] = ui.messages;
  assert.deepEqual(ui.messages.map(message => message.method), ['ui/initialize', 'ui/notifications/initialized']);
  assert.equal(typeof initialize.id, 'number');
  assert.equal(initialize.params.protocolVersion, '2026-01-26');
  assert.equal(initialize.targetOrigin, '*');
  assert.equal(initialized.targetOrigin, ui.origin);
  assert.equal(ui.document.documentElement.getAttribute('data-theme'), 'dark');
  assert.equal(ui.document.documentElement.style.colorScheme, 'dark');
  assert.equal(ui.styles.get('--color-background-primary'), '#222');
  assert.deepEqual(ui.observed, [ui.document.documentElement, ui.document.body]);
  ui.runFrame();
  assertSize(ui.messages.at(-1), 540, 40, ui.origin);

  ui.notify('tool-input', { arguments: { event_id: 'v1:task_example:2', attempt_id: 'att_example' } });
  await ui.flush();
  assert.match(ui.root.textContent, /正在接收任务通知/);
  ui.notify('tool-result', { content: [], structuredContent: { receipt: {}, notice_card: card } });
  await ui.flush();
  ui.resize();
  ui.resize();
  ui.runFrame();
  assertSize(ui.messages.at(-1), 540, 96, ui.origin);
  ui.resize();
  ui.runFrame();
  assert.equal(ui.messages.length, 4);

  const [article] = ui.root.children;
  assert.equal(article.tag, 'article');
  assert.equal(article.className, 'notice-card tone-warn');
  const [rail, body] = article.children;
  const [badge, stem] = rail.children;
  assert.equal(rail.getAttribute('aria-hidden'), 'true');
  assert.deepEqual([rail.className, badge.className, stem.className], ['notice-rail', 'notice-badge', 'notice-stem']);
  assert.equal(badge.children[0].tag, 'img');
  assert.match(badge.children[0].src, /^data:image\/svg\+xml[,;]/);
  assert.equal(badge.children[1].className, 'notice-dot');

  const [header, summary, footer] = body.children;
  assert.deepEqual([header.tag, summary.tag, footer.tag], ['header', 'p', 'footer']);
  assert.deepEqual(header.children.map(node => node.className), ['notice-headline', 'status-pill']);
  assert.deepEqual(header.children.map(node => node.textContent), [card.headline, card.status_label]);
  assert.equal(summary.textContent, card.summary);
  const [metadata, time] = footer.children;
  const [title, firstSeparator, id, secondSeparator, meta] = metadata.children;
  assert.deepEqual([title.textContent, firstSeparator.textContent, id.textContent, secondSeparator.textContent],
    [card.task_title, ' · ', card.task_id, ' · ']);
  assert.equal(meta.children.map(node => node.textContent).join(''), card.meta);
  assert.equal(meta.children[1].className, 'notice-arrow');
  assert.equal(meta.children[1].textContent, '→');
  assert.equal(time.tag, 'time');
  assert.equal(time.textContent, '09:07');
  assert.equal(time.dateTime, date.toISOString());
  assert.doesNotMatch(article.textContent, /快照/);
  assert.deepEqual(descendants(article).filter(node => ['button', 'a', 'progress'].includes(node.tag)), [id]);

  ui.notify('host-context-changed', { theme: 'light', styles: { variables: {
    '--color-background-primary': '#fff', '--invalid-number': 42, color: 'red',
  } } });
  await ui.flush();
  assert.equal(ui.document.documentElement.getAttribute('data-theme'), 'light');
  assert.equal(ui.document.documentElement.style.colorScheme, 'light');
  assert.deepEqual([...ui.styles], [['--color-background-primary', '#fff']]);
  assert.equal(ui.root.children[0], article);

  id.fire('click');
  await ui.flush();
  assert.deepEqual(ui.clipboardWrites, [card.task_id]);
  assert.equal(id.textContent, '已复制');
  [...ui.timers.values()].find(timer => timer.ms === 1400).fn();
  assert.equal(id.textContent, card.task_id);
  assert.equal(ui.messages.length, 4);
});

function assertSize(message, width, height, origin) {
  assert.equal(message.method, 'ui/notifications/size-changed');
  assert.equal(message.targetOrigin, origin);
  assert.deepEqual({ ...message.params }, { width, height });
}

for (const [reason, frameOrigin] of [['permission denied', 'https://app.example'], ['opaque origin', 'null']]) {
  test(`card copies through a focused textarea when Clipboard API access is blocked by ${reason}`, async () => {
    const ui = mount({ clipboardBlocked: true, frameOrigin });
    const steps = mockLegacyCopy(ui.document);
    await ui.flush();
    ui.notify('tool-result', { content: [], structuredContent: { notice_card: card } });
    await ui.flush();
    const id = descendants(ui.root).find(node => node.tag === 'button');
    id.fire('click');
    if (frameOrigin === 'null') assert.equal(steps.at(-1)?.[0], 'copy');
    await ui.flush();

    assert.deepEqual(ui.clipboardWrites, frameOrigin === 'null' ? [] : [card.task_id]);
    assert.deepEqual(steps.slice(0, -1), [
      ['focus', true], ['select'], ['setSelectionRange', 0, card.task_id.length],
    ]);
    const [command, textarea] = steps.at(-1);
    assert.equal(command, 'copy');
    assert.equal(textarea.tag, 'textarea');
    assert.equal(textarea.value, card.task_id);
    assert.equal(textarea.readOnly, true);
    assert.deepEqual(textarea.style, {
      position: 'fixed', top: '0', left: '-9999px', opacity: '0', pointerEvents: 'none',
    });
    assert.equal(ui.document.activeElement, id);
    assert.equal(id.focusOptions.preventScroll, true);
    assert.equal(id.textContent, '已复制');
    assert.deepEqual(ui.document.body.children, [ui.root]);
  });
}

test('card keeps the task ID visible when both clipboard methods are blocked', async () => {
  const ui = mount({ clipboardBlocked: true });
  const steps = mockLegacyCopy(ui.document, false);
  await ui.flush();
  ui.notify('tool-result', { content: [], structuredContent: { notice_card: card } });
  await ui.flush();
  const id = descendants(ui.root).find(node => node.tag === 'button');
  id.fire('click');
  await ui.flush();
  assert.deepEqual(ui.clipboardWrites, [card.task_id]);
  assert.equal(steps.at(-1)[0], 'copy');
  assert.equal(ui.document.activeElement, id);
  assert.equal(id.textContent, card.task_id);
  assert.deepEqual(ui.document.body.children, [ui.root]);

  delete ui.document.execCommand;
  id.fire('click');
  await ui.flush();
  assert.deepEqual(ui.clipboardWrites, [card.task_id, card.task_id]);
  assert.equal(id.textContent, card.task_id);
  assert.ok(![...ui.timers.values()].some(timer => timer.ms === 1400));

  ui.notify('tool-result', { content: [], isError: true });
  await ui.flush();
  assert.equal(ui.root.textContent, '任务通知不可用');
});
