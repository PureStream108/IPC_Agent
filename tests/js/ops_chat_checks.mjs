import fs from 'node:fs';
import path from 'node:path';

import { loadApp } from './load-app.mjs';

const root = process.argv[2] || process.cwd();

function check(condition, message) {
  if (!condition) throw new Error(message);
}


const { renderMarkdown } = loadApp(root);

new Function(fs.readFileSync(path.join(root, 'frontend/vendor/marked.min.js'), 'utf8'))
  .call(globalThis);
const marked = globalThis.marked;
check(marked && typeof marked.parse === 'function', 'vendored marked exposes no parse()');

let sanitizerConfig = null;
globalThis.DOMPurify = {
  sanitize(dirty, config) {
    sanitizerConfig = config;
    return dirty;
  },
};

const markdownSource = [
  '# Title', '', '**bold** and `code`', '', '- a', '- b', '',
  '| x | y |', '|---|---|', '| 1 | 2 |', '',
  '```python', 'print(1)', '```', '', '[l](https://e.invalid)',
].join('\n');
const rendered = renderMarkdown(markdownSource);
for (const needle of ['<h1', '<strong>', '<code>', '<ul>', '<table>', '<pre>', 'href="https://e.invalid"']) {
  check(rendered.includes(needle), 'markdown output is missing ' + needle);
}
check(sanitizerConfig !== null, 'DOMPurify.sanitize was never called');
for (const tag of ['script', 'iframe', 'object', 'embed', 'form', 'input']) {
  check(sanitizerConfig.FORBID_TAGS.includes(tag), 'tag not forbidden: ' + tag);
}
check(sanitizerConfig.ALLOW_DATA_ATTR === false, 'data attributes are still allowed');
check(sanitizerConfig.FORBID_ATTR.includes('style'), 'the style attribute is not forbidden');
for (const empty of ['', null, undefined]) {
  check(renderMarkdown(empty) === '', 'empty input produced markup');
}
delete globalThis.DOMPurify;
const fallback = renderMarkdown('**b** <script>x</script>');
check(!fallback.includes('<script>'), 'the fallback path did not escape html');
check(fallback.includes('&lt;script&gt;'), 'the fallback path lost the escaped text');


const started = [];
const app = {
  ...loadApp(root),
  opsInput: '',
  opsAttachments: [],
  opsBusy: false,
  opsStreaming: false,
  opsNextCalls: [],
  opsCfg: { configured: true },
  interruptCalls: 0,
  compacted: [],
  resetOpsInputHeight() {},
  async interruptOpsRun() { this.interruptCalls += 1; },
  async compactOpsSession(instructions) { this.compacted.push(instructions); },
  async runOpsMessage(message) {
    started.push(message);
    this.opsBusy = true;
    this.opsStreaming = true;
  },
};
app.opsInput = 'first';
await app.sendOpsMessage();
check(started.join() === 'first', 'the first message did not start: ' + started);
check(app.opsInput === '', 'the input box was not cleared');

app.opsInput = 'second';
await app.sendOpsMessage();
app.opsInput = 'third';
await app.sendOpsMessage();
check(app.interruptCalls === 0, 'queueing a message must never interrupt the live run');
check(started.length === 1, 'a queued message was sent while a run was in flight');
check(app.opsNextCalls.length === 2, 'queue length is ' + app.opsNextCalls.length);

await app.drainOpsNextCalls();
check(started.length === 1, 'the queue drained while a run was still in flight');

app.opsBusy = false;
app.opsStreaming = false;
await app.drainOpsNextCalls();
check(started.join() === 'first,second', 'wrong drain order: ' + started);
check(app.opsNextCalls.length === 1, 'more than one queued message was sent at once');

app.opsBusy = false;
app.opsStreaming = false;
app.removeOpsNextCall(app.opsNextCalls[0].id);
check(app.opsNextCalls.length === 0, 'a queued message was not removed');
await app.drainOpsNextCalls();
check(started.join() === 'first,second', 'a removed message was still sent');

app.opsBusy = false;
app.opsStreaming = false;
app.opsInput = '/compact keep the workflow id';
await app.sendOpsMessage();
check(
  app.compacted.join() === 'keep the workflow id',
  'the /compact argument was not passed through: ' + JSON.stringify(app.compacted)
);
check(started.join() === 'first,second', '/compact was sent to the chat model');
check(app.opsInput === '', 'the input box was not cleared after /compact');

app.opsInput = '/COMPACT';
await app.sendOpsMessage();
check(
  app.compacted.join() === 'keep the workflow id,',
  'a bare /compact was not accepted: ' + JSON.stringify(app.compacted)
);
check(app.opsNextCalls.length === 0, '/compact was queued instead of running on its own');

const commands = {
  ...loadApp(root),
  $refs: {opsInputBox: {focus() {}}},
  $nextTick(fn) {fn();},
  resetOpsInputHeight() {},
  opsCfg: {configured: true, model: 'default'},
};
function typeCommand(value) {
  commands.opsInput = value;
  commands.filterOpsCommands({target: {value}});
}
typeCommand('https://example.org/');
check(!commands.opsPopover, 'a URL opened the palette');
typeCommand('/tmp/file.txt');
check(!commands.opsPopover, 'an absolute path opened the palette');
typeCommand('/');
commands.opsCommandKey({key: 'ArrowDown', preventDefault() {}});
check(commands.opsMatches[commands.opsChoice].key === 'plan', 'arrow selection failed');
commands.onOpsInputEnter({isComposing: true});
check(!commands.opsPrefs.plan, 'IME confirmation executed a command');
await commands.sendOpsMessage();
check(commands.opsOptions().mode === 'plan' && !commands.opsInput, 'plan was sent as text');
commands.setOpsPermission(true);
check(commands.opsOptions().mode === 'plan', 'permissions overrode plan mode');
typeCommand('/计划');
await commands.sendOpsMessage();
check(commands.opsOptions().mode === 'chat', 'leaving plan lost the selected permission');
typeCommand('/ACp-c');
check(commands.opsMatches.length === 1 && commands.opsMatches[0].key === 'acp-cache', 'prefix search failed');
commands.opsCommandKey({key:'Escape', preventDefault(){}, stopPropagation(){}});
check(!commands.opsPopover, 'Escape did not dismiss the palette');
commands.opsContext = {used: 54, limit: null};
check(commands.opsUsagePercent() === null && commands.opsUsageLabel().includes('54'), 'unknown budget was guessed');
commands.opsContext = {used: 100, limit: 400};
check(commands.opsUsagePercent() === 25, 'incorrect context percentage');



const sidebar = loadApp(root);

const groupKeys = sidebar.projectStatusGroups.map((group) => group.key);
check(groupKeys.join() === 'solved,running,created,pending,stopped', 'unexpected groups: ' + groupKeys);
for (const [status, expected] of [
  ['solved', 'solved'], ['completed', 'solved'], ['flag_found', 'pending'], ['running', 'running'],
  ['created', 'created'], ['stopped', 'stopped'], ['timeout', 'stopped'],
  ['infra_error', 'stopped'], ['failed', 'stopped'],
]) {
  check(
    sidebar.projectStatusGroup(status) === expected,
    status + ' grouped as ' + sidebar.projectStatusGroup(status)
  );
}

sidebar.projects = [
  { id: 'proj_001', status: 'stopped' },
  { id: 'proj_002', status: 'created' },
  { id: 'proj_003', status: 'running' },
  { id: 'proj_004', status: 'solved' },
  { id: 'proj_005', status: 'flag_found' },
  { id: 'proj_006', status: 'failed' },
];
const ordered = [...sidebar.projects].sort(
  (a, b) => (sidebar.projectStatusRank(a.status) - sidebar.projectStatusRank(b.status))
    || (a.id < b.id ? 1 : -1)
);
check(
  ordered.map((p) => p.id).join() === 'proj_004,proj_003,proj_002,proj_005,proj_006,proj_001',
  'wrong project order: ' + ordered.map((p) => p.id + ':' + p.status).join()
);

check(sidebar.filteredProjects().length === 6, 'no filter must show every project');
sidebar.toggleProjectStatusFilter('solved');
check(sidebar.filteredProjects().map((p) => p.id).join() === 'proj_004', 'solved filter wrong');
sidebar.toggleProjectStatusFilter('running');
check(sidebar.filteredProjects().length === 2, 'two selected groups should show two projects');
sidebar.toggleProjectStatusFilter('solved');
check(sidebar.filteredProjects().map((p) => p.id).join() === 'proj_003', 'deselecting a group failed');
check(sidebar.projectStatusGroupCount('stopped') === 2, 'stopped count should include failed');

sidebar.projectStatusFilter = [];
check(!('competitionFilterId' in sidebar), 'removed competition filter state is still present');
check(typeof sidebar.toggleCompetitionFilter === 'undefined', 'removed competition filter action is still present');

sidebar.projectStatusFilter = [];
sidebar.projects.push({id: 'pentest-1', category: 'pentest', status: 'completed'});
check(!sidebar.filteredProjects().some(p=>p.category==='pentest'), 'CTF workspace leaked pentest task');
sidebar.workspaceMode = 'pentest';
check(sidebar.filteredProjects().map(p=>p.id).join() === 'pentest-1', 'Pentest workspace leaked CTF task');
check(sidebar.projectStatusGroupCount('solved') === 1, 'completed pentest not counted');
// Log catalog counts come from the summary payload; entry arrays are fetched separately.
const logHelpers = loadApp(root);

const summaryItem = {
  entry_count: 7,
  project_log: { count: 5 },
  llm_log: { count: 2 },
  tool_log: { count: 0 },
  memory_log: { count: 0 },
};
check(logHelpers.logKindCount(summaryItem, 'project_log') === 5, 'summary count not used');
check(logHelpers.logKindCount(summaryItem, 'tool_log') === 0, 'zero kind must report zero');
check(logHelpers.logEntryCount(summaryItem) === 7, 'entry_count must be used for the total');
check(logHelpers.defaultLogKind(summaryItem) === 'project_log', 'first non-empty kind must win');

const llmOnly = { entry_count: 3, project_log: { count: 0 }, llm_log: { count: 3 }, tool_log: { count: 0 }, memory_log: { count: 0 } };
check(logHelpers.defaultLogKind(llmOnly) === 'llm_log', 'selection must skip empty kinds');
check(logHelpers.defaultLogKind({ entry_count: 0 }) === 'project_log', 'empty project falls back');

const missingCounts = { project_log: { entries: [1, 2] }, llm_log: { entries: [] } };
check(logHelpers.logKindCount(missingCounts, 'project_log') === 0, 'missing count must default to zero');
check(logHelpers.logEntryCount(missingCounts) === 0, 'missing entry_count must default to zero');
check(logHelpers.defaultLogKind(missingCounts) === 'project_log', 'missing counts must select the default kind');

console.log('ok');
