import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';

import { loadApp } from './load-app.mjs';

const root = process.argv[2] || process.cwd();
const source = fs.readFileSync(path.join(root, 'frontend/js/foundation-panel.js'), 'utf8');
const render = new Function('window', source + '\nreturn window.renderFoundationPanel;')({});
assert.equal(typeof render, 'function', 'the page must expose window.renderFoundationPanel');

const contract = {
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
};

// Missing field (today's backend) and every non-foundation engine stay invisible.
assert.equal(render(null), null);
assert.equal(render({project: {engine: 'foundation'}}), null, 'a missing foundation field rendered a panel');
assert.equal(render({engine: 'foundation'}), null, 'a missing foundation field rendered a panel');
assert.equal(render({foundation: contract}), null, 'a missing engine rendered a panel');
assert.equal(render({engine: 'legacy', foundation: contract}), null, 'the legacy engine rendered a panel');
assert.equal(render({project: {engine: 'legacy'}, foundation: contract}), null, 'the legacy engine rendered a panel');
assert.equal(render({engine: 'foundation', foundation: {}}), null, 'a bare foundation object rendered an empty card');

// The engine may arrive on the detail, on its project summary, or inside the payload.
assert.equal(render({engine: 'foundation', foundation: contract}).items.length, 2);
assert.equal(render({project: {engine: 'foundation'}, foundation: contract}).items.length, 2);
const realPayload = {...contract, engine: 'foundation', work: {open: 0}};
assert.equal(render({foundation: realPayload}).items.length, 2, 'the nested engine was ignored');
assert.equal(
  render({engine: 'legacy', foundation: realPayload}),
  null,
  'an explicit legacy engine must win over the nested foundation engine',
);

// A present field on a foundation project renders the read-only view model.
const panel = render({engine: 'foundation', foundation: contract});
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

// A contract without a verdict yet is real content: it renders as "待判定".
const pending = render({engine: 'foundation', foundation: {version: 1, policy: 'goals', verdict: null, items: []}});
assert.equal(pending.verdictLabel, '待判定');
assert.deepEqual(pending.items, []);
assert.equal(pending.metaLabel, '契约 v1 · 策略 目标验收');

// Malformed items must not throw inside the panel.
const malformed = render({
  foundation: {engine: 'foundation', version: 1, items: [null, {result: {}, kind: 7, gaps: 'nope'}]},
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
app.current = {project: {engine: 'legacy'}, foundation: contract};
assert.deepEqual(app.foundationPanels(), []);
app.current = {project: {engine: 'foundation'}, foundation: contract};
assert.equal(app.foundationPanels().length, 1);

const page = fs.readFileSync(path.join(root, 'frontend/index.html'), 'utf8');
assert.match(page, /<script src="\/static\/js\/foundation-panel\.js"><\/script>/);
assert.ok(page.includes('x-for="panel in foundationPanels()"'), 'the detail tab does not render the panel');
const start = page.indexOf('data-testid="foundation-panel"');
const end = page.indexOf('</section>', start);
assert.ok(start > 0 && end > start, 'the foundation panel markup is missing');
const markup = page.slice(start, end);
assert.ok(markup.includes('data-testid="foundation-item"'), 'the panel does not list acceptance items');
assert.ok(markup.includes('item.gaps'), 'the panel does not show gaps');
assert.doesNotMatch(markup, /<button|<input|<textarea|<form|x-model|@click|@submit/, 'the foundation panel must stay read-only');

console.log('foundation panel checks passed');
