import assert from 'node:assert/strict';
import { loadApp } from './load-app.mjs';

const root = process.argv[2] || process.cwd();
const app = loadApp(root);
app.workspaceMode = 'ctf';
app.selectedId = 'ctf-demo';
app.current = {
  project: {id: 'ctf-demo'},
  foundation: {
    engine: 'foundation',
    verdict: 'insufficient',
    version: 1,
    policy: 'verified_flag',
    items: [
      {key: 'flag', kind: 'flag', required: true, description: 'submit the challenge flag', result: 'insufficient', gaps: ['missing_local_confirmation']},
      {key: 'goal:abc', kind: 'goal', required: true, description: 'Goal proven', result: 'supported', gaps: []},
    ],
    work: [
      {id: 1, item: 'flag', kind: 'investigate', status: 'claimed', question: 'prove flag', member: 'sugilite', attempts: 2},
      {id: 2, item: 'goal:abc', kind: 'investigate', status: 'open', question: 'prove goal', member: null, attempts: 0},
    ],
    work_counts: {open: 1, claimed: 1, done: 0, dropped: 0},
  },
  members: [
    {member: 'sugilite', work_id: 1, item_key: 'flag', work_status: 'claimed', lease_owner: 'm1', session_id: 's1'},
  ],
};

const elements = app.buildElements();
assert.equal(elements.nodes.length, 5);
assert.equal(elements.edges.length, 3);

const flagItem = elements.nodes.find(node => node.data.id === 'item:flag');
assert.equal(flagItem.data.ntype, 'item');
assert.equal(flagItem.data.kind, 'item');
assert.equal(flagItem.data.result, 'insufficient');
assert.equal(flagItem.data.itemKey, 'flag');
assert.match(flagItem.data.label, /证据不足/);

const supportedItem = elements.nodes.find(node => node.data.id === 'item:goal:abc');
assert.equal(supportedItem.data.result, 'supported');

const claimedWork = elements.nodes.find(node => node.data.id === 'work:1');
assert.equal(claimedWork.data.ntype, 'work_claimed');
assert.equal(claimedWork.data.workStatus, 'claimed');
assert.equal(claimedWork.data.itemKey, 'flag');

const openWork = elements.nodes.find(node => node.data.id === 'work:2');
assert.equal(openWork.data.ntype, 'work_open');

const member = elements.nodes.find(node => node.data.id === 'member:sugilite');
assert.equal(member.data.ntype, 'member');
assert.equal(member.data.workId, 1);

const workEdge = elements.edges.find(edge => edge.data.etype === 'work');
const memberEdge = elements.edges.find(edge => edge.data.etype === 'context');
assert.equal(workEdge.data.source, 'work:1');
assert.equal(workEdge.data.target, 'item:flag');
assert.equal(workEdge.data.curveStyle, 'unbundled-bezier');
assert.equal(memberEdge.data.source, 'member:sugilite');
assert.equal(memberEdge.data.target, 'work:1');
assert.equal(memberEdge.data.curveStyle, 'taxi');
for (const edge of elements.edges) {
  assert.ok(edge.data.lineColor);
  assert.ok(edge.data.curveDistances.every(Number.isFinite));
  assert.deepEqual(edge.data.curveWeights, [0.5]);
}

const styles = app.graphStyles();
assert.ok(styles.some(rule => rule.selector === 'node[ntype="member"]' && rule.style.shape === 'hexagon'));
assert.ok(styles.some(rule => rule.selector === 'node[ntype="item"][result="supported"]' && rule.style['border-color'] === '#059669'));
assert.ok(styles.some(rule => rule.selector === 'node[ntype="item"][result="contradicted"]'));
assert.ok(styles.some(rule => rule.selector === 'node[ntype="work_claimed"]'));
assert.ok(styles.some(rule => rule.selector === 'node[ntype="work_open"]' && rule.style['border-style'] === 'dashed'));
assert.ok(styles.some(rule => rule.selector === 'edge[etype="work"]'));
assert.ok(styles.some(rule => rule.selector === 'edge[etype="context"]'));
assert.ok(styles.some(rule => rule.selector === 'node.is-dragging'));
assert.ok(styles.some(rule => rule.selector === 'node.manual'));
assert.ok(app.nodeSize('member', 'member').height >= 64);
assert.ok(app.nodeSize('flag\n证据不足', 'item').height >= 56);
assert.ok(app.nodeSize('w1 · flag\n进行中 · sugilite', 'work_claimed').height >= 58);

assert.equal(app.resultLabel('contradicted'), '存在反证');
assert.equal(app.resultLabel(null), '待判定');
assert.match(app.resultClass('supported'), /emerald/);
assert.equal(app.workStatusLabel('done'), '已完成');
assert.equal(app.itemWorkCount('flag'), 1);

app.selectedNode = {type: 'item', key: 'flag'};
assert.equal(app.selectedItemRecord().key, 'flag');
app.selectedNode = {type: 'work', id: 1};
assert.equal(app.selectedWorkRecord().item, 'flag');
app.selectedNode = {type: 'member', name: 'sugilite'};
assert.equal(app.selectedMemberRecord().work_id, 1);
assert.equal(app.selectedItemRecord(), null);
app.clearSelection();
assert.equal(app.selectedNode, null);

app.replayEvents = [
  {ts: '2026-12-12T00:00:00Z', kind: 'work_opened', label: 'w1', detail: 'prove flag', order: 2},
  {ts: '2026-12-12T00:00:01Z', kind: 'operator_hint', label: 'operator_hint/7', detail: 'human', order: 4},
];
const timeline = app.timelineEvents();
assert.equal(timeline.length, 2);
assert.equal(timeline[0].type, 'work_opened');
assert.equal(timeline[0].title, 'w1');
assert.equal(timeline[0].isLast, false);
assert.equal(timeline[1].isLast, true);
assert.equal(app.timelineEventBadge(timeline[0]), 'Work');
assert.equal(app.timelineEventBadge(timeline[1]), 'Hint');
assert.match(app.timelineEventBadgeClass(timeline[0]), /violet/);
assert.match(app.timelineEventDotClass(timeline[1]), /amber/);
app.replayEvents = [];
assert.deepEqual(app.timelineEvents(), []);

app.current = {};
assert.deepEqual(app.buildElements(), {nodes: [], edges: []});
assert.deepEqual(app.timelineEvents(), []);

app.current = {
  foundation: {
    items: [],
    work: [{id: 9, item: 'flag', kind: 'investigate', status: 'claimed', question: 'q', member: 'sugilite', attempts: 0}],
  },
  members: [{member: 'sugilite', work_id: 9, item_key: 'flag', work_status: 'claimed', lease_owner: null, session_id: null}],
};
const orphan = app.buildElements();
assert.equal(orphan.nodes.filter(node => node.data.kind === 'work').length, 1);
assert.equal(orphan.edges.filter(edge => edge.data.etype === 'work').length, 0);
assert.equal(orphan.edges.filter(edge => edge.data.etype === 'context').length, 1);

app.current = {
  foundation: {
    items: [{key: 'flag', kind: 'flag', required: true, description: 'f', result: 'supported', gaps: []}],
    work: [],
  },
  members: [],
};

const node = {
  id: () => 'item:flag',
  point: {x: 100, y: 120},
  position(value) { if (value) this.point = value; return this.point; },
  addClass(value) { this.classes = value; },
};
app.selectedId = 'ctf-demo';
app.rememberCtfNodePosition(node);
assert.equal(app.ctfManualPositionCount(), 1);
app.selectedId = 'another-project';
assert.equal(app.ctfManualPositionCount(), 0);
app.selectedId = 'ctf-demo';
assert.equal(app.ctfManualPositionCount(), 1);
app.cy = {getElementById: () => node, fit: () => {}, nodes: () => ({removeClass() {}})};
app.restoreCtfManualPositions();
assert.deepEqual(node.point, {x: 100, y: 120});
app.relayoutCtf(false, true);
assert.deepEqual(node.point, {x: 100, y: 120});
let layoutOptions;
app.cy.layout = options => { layoutOptions = options; return {run() {}}; };
app.resetCtfLayout();
assert.equal(app.ctfManualPositionCount(), 0);
assert.equal(layoutOptions.fit, true);

const callbacks = new Map();
let frameId = 0;
globalThis.window = {
  requestAnimationFrame(callback) { callbacks.set(++frameId, callback); return frameId; },
  cancelAnimationFrame(id) { callbacks.delete(id); },
};
globalThis.document = {hidden: false};
const offsets = [];
app.cy = {edges: () => ({style: (_name, value) => offsets.push(value)})};
app.edgeFlowEnabled = true;
app.ctfReducedMotion = false;
app.startEdgeFlow();
assert.equal(callbacks.size, 1);
const [id, frame] = callbacks.entries().next().value;
callbacks.delete(id);
frame(1000);
assert.ok(offsets.at(-1) < 0);
app.toggleEdgeFlow();
assert.equal(app._flowFrame, null);
assert.equal(callbacks.size, 0);
assert.equal(app.edgeFlowEnabled, false);
app.startEdgeFlow();
assert.equal(callbacks.size, 0);
app.ctfReducedMotion = true;
app.toggleEdgeFlow();
assert.equal(app.edgeFlowEnabled, false);
assert.equal(callbacks.size, 0);
console.log('ctf graph checks passed');
