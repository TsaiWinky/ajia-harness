// Run the existing DOM suite with the phase 2 cases below replacing its legacy
// notification and mutation-contract cases. web/tests/ is outside this change's scope.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const { createRequire } = require('node:module');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const legacyFile = path.resolve(__dirname, '../web/tests/goals_inline.cjs');
const legacyRequire = createRequire(legacyFile);
const replaced = [
  /^Brief checkpoint restore still requires confirmation/,
  /^Brief merge failure can send its evidence straight to rework/,
  /^Brief renders resolving, settled, and refreshed states once for /,
  /^MCP App review gate confirmation and RPC for /,
  /^A pane watch survives dashboard navigation/,
  /^Background waiting needs a messaging host/,
  /^Closing a watching pane hands its task back/,
  /^Two mounted panes retry a lost ACK/,
  /^An explicit merge notification opt-out/,
  /^Merge hints update until a manual toggle/,
  /^A pane does not notify for a receipt/,
];
function registerLegacyTest(name, fn) {
  if (!replaced.some(pattern => pattern.test(name))) test(name, fn);
}
const loadLegacy = vm.compileFunction(
  fs.readFileSync(legacyFile, 'utf8') + '\nreturn { mcpHarness, bundle, byClass };',
  ['require', '__dirname'], { filename: legacyFile },
);
const { mcpHarness, bundle, byClass } = loadLegacy(
  name => name === 'node:test' ? registerLegacyTest : legacyRequire(name), path.dirname(legacyFile),
);

async function openBrief(task, options = {}, legacy = {}) {
  const app = mcpHarness(bundle, task, { hostCapabilities: { message: {} }, ...options });
  await app.flush();
  app.result({ view: 'brief', task, ...legacy });
  await app.flush();
  return app;
}

for (const [decision, status, approvalStatus, outcome] of [
  ['approve', 'completed', 'approved', /已批准并合并变更/],
  ['rework', 'queued', null, /已打回返工/],
  ['reject', 'cancelled', 'rejected', /已否定并丢弃/],
  ['continue_review', 'queued', 'continued', /已放行/],
]) {
  test(`Pane ${decision} sends a versioned RPC, displays feedback and refreshes silently`, async () => {
    const approval = { approval_id: 'apr', status: 'pending', is_pending: true };
    if (decision === 'continue_review') Object.assign(approval, { review_bypassed: true, can_continue_review: true });
    const task = { task_id: 'task', kind: 'cli_exec', status: 'waiting_for_approval', approval };
    const updated = {
      ...task, status, approval: approvalStatus && { ...approval, status: approvalStatus, is_pending: false },
    };
    const submitted = [];
    let finishDecision, finishRefresh, finishStaleRefresh;
    const decisionResponse = new Promise(resolve => { finishDecision = resolve; });
    const briefResponse = new Promise(resolve => { finishRefresh = resolve; });
    const staleBrief = new Promise(resolve => { finishStaleRefresh = resolve; });
    let refreshes = 0;
    const app = await openBrief(task, {
      getBrief: () => ++refreshes === 1 && decision === 'approve' ? staleBrief : briefResponse,
      resolveApproval(args) { submitted.push({ ...args }); return decisionResponse; },
    }, { watch_id: 'legacy', notify_after_merge: true });
    assert.doesNotMatch(app.root.textContent, /后台等待|通知主对话/);
    if (decision === 'approve') {
      byClass(app.root, 'refresh-action')[0].fire('click');
      app.button('批准并合并').fire('click');
    } else if (decision === 'rework') {
      app.button('打回返工').fire('click');
      app.button('发送返工指令').fire('click');
      assert.match(app.root.textContent, /请输入具体的返工指引/);
      assert.deepEqual(submitted, []);
      const note = app.document.getElementById('brief-steer-draft');
      note.value = '  补齐验证结果  ';
      note.fire('input');
      app.button('发送返工指令').fire('click');
    } else if (decision === 'reject') {
      app.button('否定并丢弃').fire('click');
      assert.deepEqual(submitted, []);
      app.button('确认否定并丢弃').fire('click');
    } else {
      app.button('放行并继续验证/审查').fire('click');
    }
    assert.equal(byClass(app.root, 'is-submitting').length, 1);
    await app.flush();
    assert.deepEqual(submitted, [{
      task_id: 'task', approval_id: 'apr', decision, protocol_version: 2,
      steer_note: decision === 'rework' ? '补齐验证结果' : null,
    }]);
    finishDecision({ ok: true });
    await app.flush();
    const [settled] = byClass(app.root, 'is-settled');
    assert.equal(settled.getAttribute('role'), 'status');
    assert.match(settled.textContent, outcome);
    assert.equal(refreshes, decision === 'approve' ? 2 : 1);
    assert.deepEqual(app.messages, []);
    finishRefresh({ view: 'brief', task: updated });
    finishStaleRefresh({ view: 'brief', task });
    await app.flush();
    assert.equal(byClass(app.root, 'decision-actions').length, 0);
    assert.equal(byClass(app.root, 'is-settled').length, 0);
    if (decision === 'approve' || decision === 'reject') {
      assert.match(byClass(app.root, 'approval-stamp')[0].textContent, decision === 'approve' ? /已批准/ : /已否定/);
    }
    assert.deepEqual(app.messages, []);
  });
}

test('Pane v2 disables competing approval actions and prevents reentry while submitting', async () => {
  const approval = { approval_id: 'apr', status: 'pending', is_pending: true };
  const task = { task_id: 'task', kind: 'cli_exec', status: 'waiting_for_approval', approval };
  const submitted = [];
  let finishDecision;
  const decisionResponse = new Promise(resolve => { finishDecision = resolve; });
  const app = await openBrief(task, {
    resolveApproval(args) { submitted.push({ ...args }); return decisionResponse; },
    getBrief: () => ({ view: 'brief', task: {
      ...task, status: 'completed', approval: { ...approval, status: 'approved', is_pending: false },
    } }),
  });
  app.button('打回返工').fire('click');
  const draft = app.document.getElementById('brief-steer-draft');
  draft.value = 'could be submitted twice';
  draft.fire('input');
  const approve = app.button('批准并合并');
  const rework = app.button('发送返工指令');
  const reject = app.button('否定并丢弃');
  approve.fire('click');

  const active = app.button('正在合并…');
  assert.equal(active.firstChild.classList.contains('is-spinning'), true);
  for (const button of [active, app.button('收起返工指引'), app.button('发送返工指令'), app.button('否定并丢弃')]) {
    assert.equal(button.disabled, true);
  }
  assert.equal(app.document.getElementById('brief-steer-draft').disabled, true);

  // Exercise the submission guard even for events queued on the previous render.
  for (const button of [approve, rework, reject, active]) button.fire('click');
  await app.flush();
  assert.deepEqual(submitted, [{
    task_id: 'task', approval_id: 'apr', decision: 'approve', protocol_version: 2, steer_note: null,
  }]);
  assert.equal(app.outgoing.filter(name => name === 'app_resolve_approval').length, 1);
  finishDecision({ ok: true });
  await app.flush();
  assert.equal(byClass(app.root, 'decision-actions').length, 0);
  assert.deepEqual(app.messages, []);
});

for (const mode of ['regular', 'continue_review', 'skip_review']) {
  test(`Pane v2 review gate shows the correct actions and sends the expected RPC for ${mode}`, async () => {
    const bypassed = mode !== 'regular';
    const approval = {
      approval_id: 'gate-apr', status: 'pending', is_pending: true,
      review_bypassed: bypassed, can_continue_review: bypassed,
      missing_gates: bypassed ? ['prechecks', 'host_verification', 'ai_review'] : [],
    };
    const task = { task_id: 'gate-task', kind: 'cli_exec', status: 'waiting_for_approval', approval };
    const submitted = [];
    const app = await openBrief(task, { resolveApproval(args) { submitted.push({ ...args }); return { ok: true }; } });
    const warnings = byClass(app.root, 'review-gate-warning');

    if (bypassed) {
      assert.equal(warnings.length, 1);
      assert.equal(warnings[0].getAttribute('role'), 'alert');
      assert.match(warnings[0].textContent, /尚未经过：增量静态预检、宿主机验证、AI Reviewer 审查/);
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
      assert.match(app.root.textContent, /警告：.*再次点击确认/);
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
      task_id: 'gate-task', approval_id: 'gate-apr', protocol_version: 2,
      decision: mode === 'continue_review' ? 'continue_review' : 'approve', steer_note: null,
      ...(mode === 'skip_review' ? { confirm_skip_review: true } : {}),
    }]);
    assert.deepEqual(app.messages, []);
  });
}

test('Pane rollback confirms the restore, refreshes the round and displays its receipt', async () => {
  const task = {
    task_id: 'task', status: 'waiting_for_approval', rework_count: 1, last_event_seq: 42,
    worktree_path: '/worktree', worktree_exists: true,
    approval: { approval_id: 'current', status: 'pending', is_pending: true, checkpoint_round: 2 },
    rounds: [{ round: 1, checkpoint_ref: 'checkpoint-1' }, { round: 2, checkpoint_ref: 'checkpoint-2' }],
  };
  const restored = { ...task, approval: { ...task.approval, approval_id: 'restored', checkpoint_round: 1 } };
  const submitted = [];
  const app = await openBrief(task, {
    rollbackRound(args) { submitted.push({ ...args }); return { ok: true, task: restored }; },
    getBrief: () => ({ view: 'brief', task: restored }),
  });
  app.button('R1').fire('click');
  app.button('恢复 R1 快照直接待批').fire('click');
  assert.deepEqual(submitted, []);
  app.button('确认恢复 R1 并待批').fire('click');
  await app.flush();
  assert.equal(submitted.length, 1);
  const { request_id, ...args } = submitted[0];
  assert.ok(request_id);
  assert.deepEqual(args, {
    task_id: 'task', target_round: 1, mode: 'prepare_approval', steer_note: null,
    expected_event_seq: 42, protocol_version: 2,
  });
  assert.equal(app.button('R1 · 当前').getAttribute('aria-pressed'), 'true');
  assert.match(byClass(app.root, 'toast-banner')[0].textContent, /已恢复 R1 快照并生成新审批单/);
  assert.deepEqual(app.messages, []);
});

test('Pane rework can carry merge failure evidence', async () => {
  const task = { task_id: 'task', status: 'waiting_for_approval', merge_error: '合并冲突',
    approval: { approval_id: 'apr', status: 'pending', is_pending: true } };
  const submitted = [];
  const app = await openBrief(task, { resolveApproval(args) { submitted.push({ ...args }); return { ok: true }; } });
  assert.equal(byClass(app.root, 'merge-failure')[0].getAttribute('role'), 'alert');
  app.button('带失败原因打回返工').fire('click');
  await app.flush();
  assert.deepEqual(submitted, [{ task_id: 'task', approval_id: 'apr', decision: 'rework',
    protocol_version: 2, steer_note: '请修复合入失败的原因。\n合并冲突' }]);
  assert.deepEqual(app.messages, []);
});

test('Two panes ignore legacy notification parameters and poll only for their display', async () => {
  const task = { task_id: 'task', status: 'queued' };
  const options = { getBrief: () => ({ view: 'brief', task: { ...task, status: 'completed' } }) };
  const panes = await Promise.all(['old-A', 'old-B'].map(watch_id => openBrief(task, options, {
    watch_id, notify_after_merge: true,
  })));
  for (const pane of panes) {
    assert.doesNotMatch(pane.root.textContent, /后台等待|通知主对话/);
    const timer = [...pane.intervals.values()].find(t => t.ms === 3000);
    assert.ok(timer);
    timer.fn();
    await pane.flush();
    assert.deepEqual(pane.outgoing, ['app_get_task_brief']);
    pane.teardown();
    await pane.flush();
    assert.deepEqual(pane.messages, []);
    assert.equal(pane.intervals.size, 0);
  }
});
