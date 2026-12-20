import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';

import { loadApp } from './load-app.mjs';

const root = process.argv[2] || process.cwd();
const source = fs.readFileSync(path.join(root, 'frontend/js/foundation-panel.js'), 'utf8');
const render = new Function('window', source + '\nreturn window.renderFoundationPanel;')({});
assert.equal(typeof render, 'function', 'the page must expose window.renderFoundationPanel');

const contract = {
  engine: 'foundation',
  verdict: 'insufficient',
  version: 2,
  policy: 'verified_flag',
  items: [
    {
      key: 'flag',
      kind: 'flag',
      required: true,
      result: 'contradicted',
      gaps: ['missing_matching_local_confirmation'],
      description: '提交挑战 flag',
    },
    {key: 'goal:abc', kind: 'goal', required: false, result: 'supported', gaps: [], description: '复核目标'},
  ],
  objective: '拿到目标权限',
  scope: '10.0.0.0/8',
  work: [{id: 1, item: 'flag', kind: 'investigate', status: 'open'}],
  work_counts: {open: 1, claimed: 2, done: 0, dropped: 1},
};

// Missing or empty payloads stay invisible; no engine flag is consulted.
assert.equal(render(null), null);
assert.equal(render(undefined), null);
assert.equal(render({}), null);
assert.equal(render({project: {}}), null);
assert.equal(render({foundation: {}}), null);
assert.equal(render({foundation: []}), null);

// The engine is always foundation now: the panel renders from the payload alone.
assert.equal(render({foundation: contract}).items.length, 2);
const withoutEngine = {...contract};
delete withoutEngine.engine;
assert.equal(render({foundation: withoutEngine}).items.length, 2, 'the panel must not require an engine field');

const panel = render({foundation: contract});
assert.equal(panel.verdict, 'insufficient');
assert.equal(panel.verdictLabel, '证据不足');
assert.match(panel.verdictClass, /amber/);
assert.equal(panel.version, '2');
assert.equal(panel.metaLabel, '契约 v2 · 策略 本地验证 Flag');
assert.equal(panel.objective, '拿到目标权限');
assert.equal(panel.scope, '10.0.0.0/8');
assert.equal(panel.items.length, 2);
assert.equal(panel.items[0].requiredLabel, '必需');
assert.equal(panel.items[0].resultLabel, '存在反证');
assert.match(panel.items[0].resultClass, /rose/);
assert.deepEqual(panel.items[0].gaps, ['missing_matching_local_confirmation']);
assert.equal(panel.items[1].requiredLabel, '可选');
assert.equal(panel.items[1].resultLabel, '证据支持');

// Work counts are a compact summary of the queued units.
assert.deepEqual(panel.work.map(row => [row.status, row.count]), [['open', 1], ['claimed', 2], ['dropped', 1]]);
assert.equal(panel.work[0].label, '待领取');
assert.equal(panel.work[0].class, 'bg-slate-100 text-slate-600');
assert.equal(panel.work[1].label, '进行中');
assert.deepEqual(render({foundation: {...contract, work_counts: {}}}).work, []);
assert.deepEqual(render({foundation: {...contract, work_counts: 'nope'}}).work, []);

// A contract without a verdict yet is real content: it renders as "待判定".
const pending = render({foundation: {version: 1, policy: 'goals', verdict: null, items: []}});
assert.equal(pending.verdictLabel, '待判定');
assert.deepEqual(pending.items, []);
assert.equal(pending.metaLabel, '契约 v1 · 策略 目标验收');

// Malformed items must not throw inside the panel.
const malformed = render({
  foundation: {version: 1, items: [null, {result: {}, kind: 7, gaps: 'nope'}]},
});
assert.equal(malformed.items.length, 2);
assert.equal(malformed.items[0].key, 'item-0');
assert.deepEqual(malformed.items[1].gaps, []);
assert.equal(malformed.items[1].resultLabel, '待判定');

// The Alpine helper follows the same rule, so the template can x-for over it.
const app = loadApp(root);
assert.equal(typeof app.foundationPanels, 'function');
app.current = null;
assert.deepEqual(app.foundationPanels(), []);
app.current = {};
assert.deepEqual(app.foundationPanels(), []);
app.current = {foundation: contract};
assert.equal(app.foundationPanels().length, 1);
app.current = {foundation: contract, members: [{member: 'sugilite', work_id: 1}]};
assert.equal(app.foundationPanels().length, 1);
assert.equal(app.projectMembers().length, 1);
assert.deepEqual(app.projectAttachments(), []);

const page = fs.readFileSync(path.join(root, 'frontend/index.html'), 'utf8');
assert.match(page, /<script src="\/static\/js\/foundation-panel\.js"><\/script>/);
assert.ok(page.includes('x-for="panel in foundationPanels()"'), 'the detail tab does not render the panel');
assert.ok(page.includes('panel.work'), 'the foundation panel does not render work counts');
const start = page.indexOf('data-testid="foundation-panel"');
const end = page.indexOf('</section>', start);
assert.ok(start > 0 && end > start, 'the foundation panel markup is missing');
const markup = page.slice(start, end);
assert.ok(markup.includes('data-testid="foundation-item"'), 'the panel does not list acceptance items');
assert.ok(markup.includes('item.gaps'), 'the panel does not show gaps');
assert.doesNotMatch(markup, /<button|<input|<textarea|<form|x-model|@click|@submit/, 'the foundation panel must stay read-only');

assert.ok(page.includes('data-testid="project-members"'), 'the detail tab does not list members');
assert.ok(page.includes('data-testid="project-attachments"'), 'the detail tab does not list attachments');
assert.ok(page.includes('data-testid="project-hint-form"'), 'the detail tab does not offer hint creation');
assert.ok(page.includes('data-testid="ctf-item-panel"'), 'the graph has no acceptance item panel');
assert.ok(page.includes('data-testid="ctf-work-panel"'), 'the graph has no work unit panel');
assert.ok(page.includes('data-testid="ctf-member-panel"'), 'the graph has no member panel');
for (const legacy of ['selectedFactRecord', 'selectedIntentRecord', 'selectedAgentRecord', 'current.hints', "sideTab==='hints'", 'p.fact_count']) {
  assert.ok(!page.includes(legacy), 'legacy blackboard-era markup remained: ' + legacy);
}

console.log('foundation panel checks passed');
