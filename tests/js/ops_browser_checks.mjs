import { loadApp } from './load-app.mjs';

const root = process.argv[2] || process.cwd();
function check(condition, message) {
  if (!condition) throw new Error(message);
}

const app = loadApp(root);
for (const name of [
  'opsBrowserStart', 'opsBrowserStop', 'opsBrowserReset', 'opsBrowserPoll', 'opsBrowserPair',
  'opsBrowserPause', 'opsBrowserResume', 'opsBrowserTakeover', 'opsBrowserRevoke',
  'opsBrowserDisconnect', 'opsBrowserStatusText', 'opsBrowserTabs', 'opsBrowserTabTitle',
]) {
  check(typeof app[name] === 'function', 'missing browser bridge method ' + name);
}
check(app.opsTabTitle('edge') === 'Edge browser', 'the edge tab title regressed');
check(app.opsBrowserTabs().length === 0, 'tabs should start empty');
check(app.opsBrowserTabTitle(null) === '', 'missing tab label should be empty');

app.opsSessionId = 'ops_browser_test_session';
const calls = [];
const queue = [];
const pending = [];
let intervals = [];
let nextTimer = 1;
let clock = 1_800_000_000_000;
const realFetch = globalThis.fetch;
const realSetInterval = globalThis.setInterval;
const realClearInterval = globalThis.clearInterval;
const realNow = Date.now;

const respond = (data) => ({ response: { ok: true, status: 200, json: async () => data } });
const fail = (status, detail) => ({ response: { ok: false, status, json: async () => ({ detail }) } });
const later = (data) => ({ deferred: true, response: respond(data).response });

globalThis.fetch = (url, options) => {
  calls.push({ url, options });
  const queued = queue.shift();
  check(queued, 'unexpected fetch ' + url);
  if (queued.deferred) {
    return new Promise((resolve) => pending.push(() => resolve(queued.response)));
  }
  return Promise.resolve(queued.response);
};
globalThis.setInterval = (fn, ms) => {
  const id = nextTimer++;
  intervals.push({ id, fn, ms });
  return id;
};
globalThis.clearInterval = (id) => { intervals = intervals.filter((item) => item.id !== id); };
Date.now = () => clock;

try {
  const state = {
    session_id: 'ops_browser_test_session', connection: null, tabs: [], online: false,
  };
  queue.push(respond(state));
  await app.opsBrowserStart();
  check(calls.length === 1, 'start should fetch the state once');
  check(calls[0].url === '/api/ops/sessions/ops_browser_test_session/browser/state', 'state URL is wrong: ' + calls[0].url);
  check(calls[0].options.method === 'GET', 'state must use GET');
  check(calls[0].options.credentials === 'same-origin', 'state must use same-origin credentials');
  check(calls[0].options.cache === 'no-store', 'state must not be cached');
  check(intervals.length === 1 && intervals[0].ms === 2000, 'start should install one 2s poll');
  check(app.opsBrowserStatusText() === 'Not connected', 'empty state should read Not connected');
  check(app.opsBrowserLive() === false && app.opsBrowserActive() === false, 'empty state must not be live');

  queue.push(fail(403, { code: 'owner_required', message: 'Open the Edge browser panel in IPC first.' }));
  await app.opsBrowserPoll();
  check(app.opsBrowserError === 'Open the Edge browser panel in IPC first.', 'poll errors are not surfaced with their message');
  queue.push(respond(state));
  await app.opsBrowserPoll();
  check(app.opsBrowserError === '', 'a successful poll should clear a poll error');

  queue.push(fail(409, { code: 'no_connection', message: 'No Edge browser is paired.' }));
  await app.opsBrowserPause();
  check(calls.at(-1).url.endsWith('/browser/pause'), 'pause URL is wrong');
  check(calls.at(-1).options.method === 'POST', 'pause must use POST');
  check(calls.at(-1).options.headers['Content-Type'] === 'application/json', 'actions must send JSON');
  check(calls.at(-1).options.body === '{}', 'actions should send an empty object');
  check(app.opsBrowserError === 'No Edge browser is paired.', 'action errors are not surfaced');
  check(app.opsBrowserBusy === false, 'a failed action must clear busy');
  queue.push(respond(state));
  await app.opsBrowserPoll();
  check(app.opsBrowserError === 'No Edge browser is paired.', 'a poll must not hide an action error');
  queue.push(respond(state));
  await app.opsBrowserPoll();
  check(app.opsBrowserError === 'No Edge browser is paired.', 'successful polls keep the action error until the next action');

  const baseline = {
    session_id: 'ops_browser_test_session', online: true,
    connection: { id: 'brc_one', status: 'active', online: true },
    tabs: [{ tab_id: 7, origin: 'https://ctf.example', url_path: '/one', title: 'Challenge One' }],
  };
  queue.push(respond(baseline));
  await app.opsBrowserPoll();
  check(app.opsBrowserStatusText() === 'Connected', 'active+online should read Connected');
  check(app.opsBrowserLive() === true, 'active+online must be live');
  check(app.opsBrowserTabTitle(app.opsBrowserTabs()[0]) === 'Challenge One · https://ctf.example/one', 'tab label is wrong');

  queue.push(respond({ code: 'ABCD234567', ttl_seconds: 300, expires_at: '2026-12-28T00:00:00Z' }));
  await app.opsBrowserPair();
  check(calls.at(-1).url.endsWith('/browser/pair') && calls.at(-1).options.method === 'POST', 'pair request is wrong');
  check(app.opsBrowserCode === 'ABCD234567', 'pair code was not stored');
  check(app.opsBrowserSecondsLeft === 300, 'pair countdown did not start at the TTL');
  check(app.opsBrowserBusy === false, 'pairing should clear busy');
  check(intervals.some((item) => item.ms === 1000), 'pairing should start a countdown');

  queue.push(respond(baseline));
  await app.opsBrowserPoll();
  check(app.opsBrowserCode === 'ABCD234567', 'the same connection must not consume the pairing code');
  clock += 10_000;
  app.opsBrowserTickCode();
  check(app.opsBrowserSecondsLeft === 290, 'countdown should drop by ten seconds');

  const paired = {
    session_id: 'ops_browser_test_session', online: true,
    connection: { id: 'brc_two', status: 'active', online: true },
    tabs: [{ tab_id: 8, origin: 'http://127.0.0.1:8000', url_path: '/', title: 'Home' }],
  };
  queue.push(respond(paired));
  await app.opsBrowserPoll();
  check(app.opsBrowserCode === '' && app.opsBrowserSecondsLeft === 0, 'a fresh connection should clear the pairing code');
  check(!intervals.some((item) => item.ms === 1000), 'pairing completion should stop the countdown');
  check(app.opsBrowserTabTitle(app.opsBrowserTabs()[0]) === 'Home · http://127.0.0.1:8000', 'root path tab label is wrong');

  const paused = { ...paired, connection: { id: 'brc_two', status: 'paused', online: true } };
  queue.push(later(paused));
  const pause = app.opsBrowserPause();
  check(app.opsBrowserBusy === true, 'an action should set busy while in flight');
  const beforeIgnored = calls.length;
  await app.opsBrowserPair();
  check(calls.length === beforeIgnored, 'a second action must be ignored while busy');
  check(app.opsBrowserBusy === true, 'busy must stay set while the first action is pending');
  pending.shift()();
  await pause;
  check(app.opsBrowserBusy === false, 'busy should clear after the action resolves');
  check(app.opsBrowserStatusText() === 'Paused', 'paused state should read Paused');
  check(app.opsBrowserPaused() === true && app.opsBrowserActive() === false, 'paused helpers are wrong');
  check(app.opsBrowserLive() === false, 'paused state must not be live');

  queue.push(respond({ ...paired, connection: { id: 'brc_two', status: 'disconnected', online: false }, tabs: [] }));
  await app.opsBrowserAction('disconnect');
  check(app.opsBrowserStatusText() === 'Disconnected', 'disconnected state should read Disconnected');
  queue.push(respond(paired));
  await app.opsBrowserAction('takeover');
  check(calls.at(-1).url.endsWith('/browser/takeover'), 'takeover URL is wrong');
  check(app.opsBrowserStatusText() === 'Connected', 'takeover should restore Connected');
  queue.push(respond({ ...paired, online: false, connection: { id: 'brc_two', status: 'active', online: false } }));
  await app.opsBrowserRefresh();
  check(app.opsBrowserStatusText() === 'Extension offline', 'offline connection should read Extension offline');
  queue.push(respond({ ...paired, connection: { id: 'brc_two', status: 'revoked', online: false }, tabs: [] }));
  await app.opsBrowserRevoke();
  check(app.opsBrowserStatusText() === 'Revoked' && app.opsBrowserRevoked() === true, 'revoked state is wrong');
  check(app.opsBrowserLive() === false, 'revoked state must not be live');

  queue.push(later(paired));
  const stale = app.opsBrowserPoll();
  app.opsBrowserReset();
  check(app.opsBrowser === null && app.opsBrowserError === '' && app.opsBrowserBusy === false, 'reset did not clear state');
  check(intervals.length === 0, 'reset should stop all timers');
  pending.shift()();
  await stale;
  check(app.opsBrowser === null, 'a late response after reset must be discarded');

  queue.push(respond(paired));
  await app.opsBrowserStart();
  check(intervals.length === 1, 'restart should install one poll timer');
  app.opsBrowserStop();
  check(intervals.length === 0, 'stop should clear timers');
  check(app.opsBrowserBusy === false, 'stop should clear busy');

  console.log('ops browser checks passed');
} finally {
  globalThis.fetch = realFetch;
  globalThis.setInterval = realSetInterval;
  globalThis.clearInterval = realClearInterval;
  Date.now = realNow;
}
