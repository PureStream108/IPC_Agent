'use strict';

const CONNECTION_KEY = 'ipcBridgeConnection';
const REVOKED_KEY = 'ipcBridgeRevoked';
const LAST_ORIGIN_KEY = 'ipcBridgeLastOrigin';
const PROCESSED_KEY = 'ipcBridgeProcessed';
const ALARM_NAME = 'ipc-bridge-tick';
const CHANNEL = 'ipc-edge-bridge';
const POLL_WAIT_SECONDS = 15;
const HEARTBEAT_INTERVAL_MS = 7000;
const MAX_SCREENSHOT_RAW = 2000000;
const MAX_PROCESSED = 300;

class BridgeError extends Error {
  constructor(code, message, status) {
    super(message);
    this.name = 'BridgeError';
    this.code = code;
    this.status = status || 0;
  }
}

let connection = null;
let lastState = null;
let lastError = '';
let revoked = null;
let lastOrigin = '';
let generation = 0;
let runningGen = 0;
let pollAbort = null;
let processed = [];
const pendingRevocations = new Set();

function sleep(ms) { return new Promise((resolve) => setTimeout(resolve, ms)); }

function publicError(error) {
  if (error instanceof BridgeError) return { ok: false, code: error.code, error: error.message };
  return { ok: false, code: 'browser_error', error: 'The Edge bridge could not complete that request.' };
}

function normalizeOrigin(value) {
  let parsed;
  try { parsed = new URL(String(value == null ? '' : value).trim()); } catch (error) { parsed = null; }
  if (!parsed || (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') || parsed.username || parsed.password) {
    throw new BridgeError('invalid_origin', 'Enter the IPC origin, for example http://127.0.0.1:8000.');
  }
  return parsed.origin;
}

async function apiRequest(method, path, options) {
  const opts = options || {};
  const origin = opts.origin || (connection && connection.origin) || '';
  if (!origin) throw new BridgeError('not_paired', 'Pair the extension with IPC first.');
  const token = opts.token !== undefined ? opts.token : (connection && connection.token) || '';
  const headers = { Accept: 'application/json' };
  if (opts.body !== undefined) headers['Content-Type'] = 'application/json';
  if (token) headers['X-IPC-Browser-Token'] = token;
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), opts.timeoutMs || 15000);
  const external = opts.signal;
  const onAbort = () => controller.abort();
  if (external) {
    if (external.aborted) controller.abort();
    else external.addEventListener('abort', onAbort, { once: true });
  }
  let response;
  let data = null;
  try {
    response = await fetch(origin + path, {
      method: method,
      headers: headers,
      body: opts.body === undefined ? undefined : JSON.stringify(opts.body),
      credentials: 'omit',
      cache: 'no-store',
      redirect: 'error',
      signal: controller.signal
    });
    const text = await response.text();
    if (text) { try { data = JSON.parse(text); } catch (error) { data = null; } }
  } catch (error) {
    if (external && external.aborted) throw new BridgeError('aborted', 'Request aborted.');
    if (error && error.name === 'AbortError') throw new BridgeError('timeout', 'The IPC server did not respond.');
    throw new BridgeError('network_error', 'Cannot reach the IPC server at ' + origin + '.');
  } finally {
    clearTimeout(timer);
    if (external) external.removeEventListener('abort', onAbort);
  }
  if (!response.ok) {
    const detail = data && typeof data === 'object' && data.detail && typeof data.detail === 'object' ? data.detail : {};
    const code = typeof detail.code === 'string' && /^[a-z][a-z0-9_]{1,40}$/.test(detail.code) ? detail.code : 'request_failed';
    const message = typeof detail.message === 'string' && detail.message ? detail.message : 'The IPC server returned HTTP ' + response.status + '.';
    throw new BridgeError(code, message, response.status);
  }
  if (!data || typeof data !== 'object') throw new BridgeError('bad_response', 'The IPC server returned an invalid response.');
  return data;
}

function publicState(data) {
  if (!data || typeof data !== 'object') return null;
  const copy = Object.assign({}, data);
  delete copy.command;
  delete copy.status;
  if (!copy.connection || typeof copy.connection !== 'object') copy.connection = null;
  if (!Array.isArray(copy.tabs)) copy.tabs = [];
  return copy;
}

async function refreshState() {
  const current = connection;
  if (!current) throw new BridgeError('not_paired', 'Pair the extension with IPC first.');
  const data = await apiRequest('GET', '/api/ops/browser/state', { origin: current.origin, token: current.token, timeoutMs: 12000 });
  if (connection !== current) return lastState;
  lastState = publicState(data);
  return lastState;
}

async function fetchStateQuietly() {
  try { await refreshState(); lastError = ''; }
  catch (error) { if (error && error.status === 401) await markRevoked(error.message); else lastError = publicError(error).error; }
}

function updateBadge() {
  try {
    let text = '';
    let color = '#64748b';
    if (revoked) { text = '!'; color = '#dc2626'; }
    else if (connection && lastState && lastState.connection) {
      const status = lastState.connection.status;
      if (status === 'active') { text = 'ON'; color = '#16a34a'; }
      else if (status === 'paused') { text = 'II'; color = '#d97706'; }
      else if (status === 'disconnected') { text = '-'; color = '#64748b'; }
    } else if (connection) { text = '...'; }
    Promise.resolve(chrome.action.setBadgeText({ text: text })).catch(() => {});
    if (text) Promise.resolve(chrome.action.setBadgeBackgroundColor({ color: color })).catch(() => {});
  } catch (error) { /* badge is optional */ }
}

async function markRevoked(message) {
  const origin = (connection && connection.origin) || (revoked && revoked.origin) || lastOrigin || '';
  stopLoops();
  connection = null;
  lastState = null;
  revoked = { origin: origin, message: message || 'Browser access was revoked in IPC.' };
  lastError = revoked.message;
  if (origin) lastOrigin = origin;
  try {
    await chrome.storage.local.remove(CONNECTION_KEY);
    await chrome.storage.local.set({ [REVOKED_KEY]: revoked, [LAST_ORIGIN_KEY]: lastOrigin });
  } catch (error) { /* storage is best effort */ }
  updateBadge();
}

function startLoops() {
  if (!connection) { stopLoops(); return; }
  stopLoops();
  const gen = ++generation;
  runningGen = gen;
  pollAbort = new AbortController();
  pollLoop(gen, pollAbort.signal).catch(() => {});
  heartbeatLoop(gen).catch(() => {});
}

function stopLoops() {
  generation += 1;
  runningGen = 0;
  if (pollAbort) { try { pollAbort.abort(); } catch (error) { /* ignore */ } pollAbort = null; }
}

async function pollLoop(gen, signal) {
  while (connection && generation === gen) {
    const active = Boolean(lastState && lastState.connection && lastState.connection.status === 'active');
    const wait = active ? POLL_WAIT_SECONDS : 0;
    let data;
    try {
      data = await apiRequest('GET', '/api/ops/browser/commands?wait=' + wait, {
        origin: connection.origin, token: connection.token, timeoutMs: wait ? 25000 : 12000, signal: signal
      });
    } catch (error) {
      if (generation !== gen) return;
      if (error instanceof BridgeError && error.code === 'aborted') return;
      if (error && error.status === 401) { await markRevoked(error.message); return; }
      lastError = publicError(error).error;
      updateBadge();
      await sleep(2000);
      continue;
    }
    if (generation !== gen || !connection) return;
    lastError = '';
    lastState = publicState(data);
    updateBadge();
    const command = data && data.command && typeof data.command === 'object' ? data.command : null;
    if (command) await handleCommand(command, gen);
    if (generation !== gen || !connection) return;
    if (!command) await sleep(wait > 0 ? 50 : 1200);
  }
}

async function heartbeatLoop(gen) {
  while (connection && generation === gen) {
    await sleep(HEARTBEAT_INTERVAL_MS);
    if (!connection || generation !== gen) return;
    try {
      const data = await apiRequest('POST', '/api/ops/browser/heartbeat', { origin: connection.origin, token: connection.token, timeoutMs: 10000 });
      if (generation !== gen || !connection) return;
      lastState = publicState(data);
      lastError = '';
      updateBadge();
    } catch (error) {
      if (generation !== gen || !connection) return;
      if (error && error.status === 401) { await markRevoked(error.message); return; }
      lastError = publicError(error).error;
    }
  }
}

async function ensureAlarm() {
  try {
    const existing = await chrome.alarms.get(ALARM_NAME);
    if (!existing) await chrome.alarms.create(ALARM_NAME, { periodInMinutes: 0.5 });
  } catch (error) { /* alarm is a wake-up backstop */ }
}

function rememberProcessed(id) {
  if (!processed.includes(id)) processed.push(id);
  if (processed.length > MAX_PROCESSED) processed = processed.slice(processed.length - MAX_PROCESSED);
  try { Promise.resolve(chrome.storage.session.set({ [PROCESSED_KEY]: processed })).catch(() => {}); } catch (error) { /* ignore */ }
}

async function confirmAuthority(tabId, gen) {
  if (!connection || generation !== gen) return { ok: false, code: 'paused', error: 'Browser access is no longer active.' };
  try { await refreshState(); }
  catch (error) {
    if (error && error.status === 401) { await markRevoked(error.message); return { ok: false, code: 'revoked', error: (revoked && revoked.message) || error.message }; }
    return { ok: false, code: 'bridge_unavailable', error: publicError(error).error };
  }
  if (generation !== gen || !connection || !lastState) return { ok: false, code: 'paused', error: 'Browser access is no longer active.' };
  const status = lastState.connection && lastState.connection.status;
  if (status === 'revoked') { await markRevoked('Browser access was revoked in IPC.'); return { ok: false, code: 'revoked', error: 'Browser access was revoked in IPC.' }; }
  if (status !== 'active') {
    return { ok: false, code: status === 'disconnected' ? 'disconnected' : 'paused', error: status === 'disconnected' ? 'The extension is disconnected in IPC.' : 'Browser access is paused in IPC.' };
  }
  const tab = (lastState.tabs || []).find((item) => item && item.tab_id === tabId);
  if (!tab) return { ok: false, code: 'tab_not_authorized', error: 'That tab is no longer authorized.' };
  return { ok: true, tab: tab };
}

async function tabUsability(tabId, expectedOrigin) {
  let tab;
  try { tab = await chrome.tabs.get(tabId); } catch (error) { return { ok: false, code: 'tab_closed', error: 'The authorized tab was closed.' }; }
  if (!tab || typeof tab.url !== 'string' || !tab.url) return { ok: false, code: 'page_unavailable', error: 'The authorized tab is still loading.' };
  let origin = '';
  try { origin = new URL(tab.url).origin; } catch (error) { origin = ''; }
  if (origin !== expectedOrigin) return { ok: false, code: 'cross_origin_navigation', error: 'The tab left its authorized site.', revokeReason: 'cross_origin_navigation' };
  return { ok: true, tab: tab };
}

async function proactiveRevoke(tabId, reason) {
  if (!connection || !lastState || !Array.isArray(lastState.tabs)) return;
  const known = lastState.tabs.some((item) => item && item.tab_id === tabId);
  if (!known) return;
  const key = tabId + ':' + reason;
  if (pendingRevocations.has(key)) return;
  pendingRevocations.add(key);
  const current = connection;
  try {
    const state = await apiRequest('POST', '/api/ops/browser/tabs/revoke', { origin: current.origin, token: current.token, body: { tab_id: tabId, reason: reason }, timeoutMs: 10000 });
    if (connection !== current) return;
    lastState = publicState(state);
    updateBadge();
  } catch (error) {
    if (error && error.status === 401) { await markRevoked(error.message); }
    else if (lastState && Array.isArray(lastState.tabs)) { lastState.tabs = lastState.tabs.filter((item) => !item || item.tab_id !== tabId); updateBadge(); }
  } finally {
    pendingRevocations.delete(key);
  }
}

function scheduleProactiveRevoke(tabId, reason) {
  proactiveRevoke(tabId, reason).catch(() => {});
}

async function sendToReader(tabId, message) {
  let firstError = null;
  try { return await chrome.tabs.sendMessage(tabId, message); }
  catch (error) { firstError = error; }
  const text = String(firstError && firstError.message ? firstError.message : firstError);
  if (!/Receiving end does not exist|Could not establish connection/i.test(text)) {
    return { ok: false, error_code: 'page_unavailable', error: 'This page cannot be accessed by the extension.' };
  }
  try { await chrome.scripting.executeScript({ target: { tabId: tabId }, files: ['content/reader.js'] }); }
  catch (error) { return { ok: false, error_code: 'page_unavailable', error: 'This page cannot be accessed by the extension.' }; }
  try { return await chrome.tabs.sendMessage(tabId, message); }
  catch (error) { return { ok: false, error_code: 'page_unavailable', error: 'This page cannot be accessed by the extension.' }; }
}

function base64ByteLength(value) {
  const padding = value.endsWith('==') ? 2 : value.endsWith('=') ? 1 : 0;
  return Math.floor(value.length * 3 / 4) - padding;
}

function base64ToBytes(value) {
  const binary = atob(value);
  const bytes = new Uint8Array(binary.length);
  for (let index = 0; index < binary.length; index += 1) bytes[index] = binary.charCodeAt(index);
  return bytes;
}

function bytesToBase64(bytes) {
  let binary = '';
  const chunk = 0x8000;
  for (let index = 0; index < bytes.length; index += chunk) {
    binary += String.fromCharCode.apply(null, bytes.subarray(index, index + chunk));
  }
  return btoa(binary);
}

async function limitJpeg(dataUrl) {
  const match = /^data:image\/jpeg;base64,([A-Za-z0-9+/=]+)$/.exec(dataUrl || '');
  if (!match) return '';
  let encoded = match[1];
  if (base64ByteLength(encoded) <= MAX_SCREENSHOT_RAW) return encoded;
  try {
    const blob = new Blob([base64ToBytes(encoded)], { type: 'image/jpeg' });
    const bitmap = await createImageBitmap(blob);
    let scale = 0.85;
    while (scale >= 0.25) {
      const canvas = new OffscreenCanvas(Math.max(1, Math.round(bitmap.width * scale)), Math.max(1, Math.round(bitmap.height * scale)));
      const context = canvas.getContext('2d');
      if (!context) break;
      context.drawImage(bitmap, 0, 0, canvas.width, canvas.height);
      const reduced = await canvas.convertToBlob({ type: 'image/jpeg', quality: 0.82 });
      const buffer = await reduced.arrayBuffer();
      if (buffer.byteLength <= MAX_SCREENSHOT_RAW) return bytesToBase64(new Uint8Array(buffer));
      scale -= 0.12;
    }
  } catch (error) { /* report failure when the image cannot be reduced */ }
  return '';
}

async function takeScreenshot(tabId, authorizedTab) {
  let current;
  try { current = await chrome.tabs.get(tabId); } catch (error) { return { ok: false, error_code: 'tab_closed', error: 'The authorized tab was closed.' }; }
  let currentOrigin = '';
  try { currentOrigin = new URL(current.url).origin; } catch (error) { currentOrigin = ''; }
  if (currentOrigin !== authorizedTab.origin) {
    scheduleProactiveRevoke(tabId, 'cross_origin_navigation');
    return { ok: false, error_code: 'cross_origin_navigation', error: 'The tab left its authorized site.' };
  }
  const windowId = current.windowId;
  let previousTabId = null;
  let raised = false;
  if (!current.active) {
    try {
      const activeTabs = await chrome.tabs.query({ windowId: windowId, active: true });
      if (activeTabs && activeTabs[0] && typeof activeTabs[0].id === 'number' && activeTabs[0].id !== tabId) previousTabId = activeTabs[0].id;
      await chrome.tabs.update(tabId, { active: true });
      raised = true;
      await sleep(350);
    } catch (error) { return { ok: false, error_code: 'screenshot_failed', error: 'The tab could not be brought to the front.' }; }
  }
  try {
    const live = await chrome.tabs.get(tabId);
    if (!live.active) return { ok: false, error_code: 'screenshot_failed', error: 'The tab was switched before it could be captured.' };
    let dataUrl = '';
    try { dataUrl = await chrome.tabs.captureVisibleTab(windowId, { format: 'jpeg', quality: 80 }); }
    catch (error) { return { ok: false, error_code: 'screenshot_failed', error: 'The visible tab could not be captured.' }; }
    const data = await limitJpeg(dataUrl);
    if (!data) return { ok: false, error_code: 'screenshot_failed', error: 'The screenshot was empty or too large.' };
    let path = '/';
    try { path = new URL(live.url || current.url).pathname || '/'; } catch (error) { path = '/'; }
    return {
      ok: true,
      result: { origin: authorizedTab.origin, path: path, title: String(live.title || current.title || authorizedTab.title || '').slice(0, 200), media_type: 'image/jpeg', data: data }
    };
  } finally {
    if (raised && previousTabId !== null) { try { await chrome.tabs.update(previousTabId, { active: true }); } catch (error) { /* ignore */ } }
  }
}

function buildOutcome(kind, result, tab) {
  const origin = tab.origin;
  const path = typeof result.path === 'string' && result.path.startsWith('/') ? result.path : '/';
  const title = typeof result.title === 'string' ? result.title : '';
  if (kind === 'read') {
    return { ok: true, result: { origin: origin, path: path, title: title, text: typeof result.text === 'string' ? result.text : '', tables: Array.isArray(result.tables) ? result.tables : [], controls: Array.isArray(result.controls) ? result.controls : [], snapshot_id: typeof result.snapshot_id === 'string' ? result.snapshot_id : '', truncated: Boolean(result.truncated) } };
  }
  if (kind === 'scroll') {
    return { ok: true, result: { origin: origin, path: path, title: title, scroll_x: Number(result.scroll_x) || 0, scroll_y: Number(result.scroll_y) || 0 } };
  }
  return { ok: true, result: { origin: origin, path: path, title: title, ref: typeof result.ref === 'string' ? result.ref : '' } };
}

async function executeCommand(command, gen) {
  const kind = command.kind;
  const tabId = Number(command.tab_id);
  if (!Number.isInteger(tabId) || tabId < 1) return { ok: false, error_code: 'tab_not_authorized', error: 'The tab reference is invalid.' };
  if (['read', 'screenshot', 'scroll', 'click', 'fill'].indexOf(kind) === -1) return { ok: false, error_code: 'unsupported_command', error: 'That browser command is not supported.' };
  const authority = await confirmAuthority(tabId, gen);
  if (!authority.ok) return { ok: false, error_code: authority.code, error: authority.error };
  const usability = await tabUsability(tabId, authority.tab.origin);
  if (!usability.ok) {
    if (usability.revokeReason) scheduleProactiveRevoke(tabId, usability.revokeReason);
    return { ok: false, error_code: usability.code, error: usability.error };
  }
  if (kind === 'screenshot') return await takeScreenshot(tabId, authority.tab);
  const payload = command.payload && typeof command.payload === 'object' ? command.payload : {};
  const response = await sendToReader(tabId, { channel: CHANNEL, op: kind, payload: payload });
  if (!response || response.ok !== true) {
    const code = response && typeof response.error_code === 'string' && /^[a-z][a-z0-9_]{1,40}$/.test(response.error_code) ? response.error_code : 'page_unavailable';
    const message = response && typeof response.error === 'string' && response.error ? response.error.slice(0, 400) : 'The page did not complete the operation.';
    return { ok: false, error_code: code, error: message };
  }
  const result = response.result;
  if (!result || typeof result !== 'object') return { ok: false, error_code: 'invalid_result', error: 'The page returned an invalid result.' };
  if (result.origin !== authority.tab.origin) {
    scheduleProactiveRevoke(tabId, 'cross_origin_navigation');
    return { ok: false, error_code: 'cross_origin_navigation', error: 'The tab left its authorized site.' };
  }
  return buildOutcome(kind, result, authority.tab);
}

async function reportResult(command, outcome) {
  const body = { lease_token: String(command.lease_token || ''), ok: outcome.ok === true };
  if (outcome.ok === true) body.result = outcome.result || {};
  else {
    body.error_code = typeof outcome.error_code === 'string' && /^[a-z][a-z0-9_]{1,40}$/.test(outcome.error_code) ? outcome.error_code : 'command_failed';
    body.error = String(outcome.error || 'The browser command failed.').slice(0, 500);
  }
  try {
    await apiRequest('POST', '/api/ops/browser/commands/' + encodeURIComponent(String(command.id)) + '/result', {
      origin: connection ? connection.origin : (lastOrigin || ''), token: connection ? connection.token : '', body: body, timeoutMs: 30000
    });
  } catch (error) {
    if (error && error.status === 401) await markRevoked(error.message);
  }
}

async function handleCommand(command, gen) {
  const id = typeof command.id === 'string' ? command.id : '';
  if (!id || typeof command.lease_token !== 'string' || !command.lease_token) return;
  if (processed.includes(id)) return;
  rememberProcessed(id);
  let outcome;
  try { outcome = await executeCommand(command, gen); }
  catch (error) { outcome = { ok: false, error_code: 'command_failed', error: error instanceof BridgeError ? error.message : 'The browser command failed.' }; }
  if (!connection) return;
  await reportResult(command, outcome);
}

async function statusPayload() {
  const tabs = lastState && Array.isArray(lastState.tabs) ? lastState.tabs.map((tab) => ({ tab_id: tab.tab_id, origin: tab.origin, url_path: tab.url_path || '/', title: tab.title || '' })) : [];
  let connView = null;
  if (lastState && lastState.connection) {
    connView = { id: lastState.connection.id || (connection && connection.connectionId) || '', status: lastState.connection.status || 'connecting', label: lastState.connection.label || (connection && connection.label) || 'Edge' };
  } else if (connection) {
    connView = { id: connection.connectionId || '', status: 'connecting', label: connection.label || 'Edge' };
  } else if (revoked) {
    connView = { id: '', status: 'revoked', label: '' };
  }
  return {
    paired: Boolean(connection),
    revoked: Boolean(revoked),
    origin: connection ? connection.origin : (revoked && revoked.origin) || lastOrigin || '',
    connection: connView,
    online: Boolean(lastState && lastState.online),
    tabs: tabs,
    error: revoked ? revoked.message : lastError
  };
}

async function pairExtension(message) {
  const origin = normalizeOrigin(message.origin);
  const code = String(message.code == null ? '' : message.code).trim().toUpperCase();
  if (!code) throw new BridgeError('invalid_code', 'Enter the pairing code from IPC.');
  const label = String(message.label == null ? 'Edge' : message.label).trim().slice(0, 40) || 'Edge';
  let allowed = false;
  try { allowed = await chrome.permissions.contains({ origins: [origin + '/*'] }); } catch (error) { allowed = false; }
  if (!allowed) throw new BridgeError('origin_not_granted', 'Allow site access for ' + origin + ' first.');
  const data = await apiRequest('POST', '/api/ops/browser/pair/claim', { origin: origin, token: null, body: { code: code, label: label }, timeoutMs: 15000 });
  if (typeof data.token !== 'string' || !data.token || typeof data.session_id !== 'string') throw new BridgeError('bad_response', 'The IPC server returned an invalid pairing response.');
  stopLoops();
  connection = { origin: origin, token: data.token, connectionId: data.connection_id == null ? '' : String(data.connection_id), sessionId: data.session_id, label: label, pairedAt: Date.now() };
  lastState = null;
  revoked = null;
  lastError = '';
  lastOrigin = origin;
  await chrome.storage.local.remove(REVOKED_KEY);
  await chrome.storage.local.set({ [CONNECTION_KEY]: connection, [LAST_ORIGIN_KEY]: origin });
  await fetchStateQuietly();
  startLoops();
  updateBadge();
  return { ok: true, status: await statusPayload() };
}

async function authorizeCurrentTab(message) {
  if (!connection) throw new BridgeError('not_paired', 'Pair the extension with IPC first.');
  const tabId = Number(message.tabId);
  if (!Number.isInteger(tabId) || tabId < 1) throw new BridgeError('tab_not_active', 'No active tab is available.');
  let tab;
  try { tab = await chrome.tabs.get(tabId); } catch (error) { throw new BridgeError('tab_not_active', 'The active tab is no longer available.'); }
  if (!tab || !tab.active) throw new BridgeError('tab_not_active', 'Switch to the tab you want to authorize and open the popup again.');
  let url;
  try { url = new URL(tab.url || ''); } catch (error) { throw new BridgeError('tab_not_supported', 'Only normal http(s) tabs can be authorized.'); }
  if (url.protocol !== 'http:' && url.protocol !== 'https:') throw new BridgeError('tab_not_supported', 'Only normal http(s) tabs can be authorized.');
  const current = connection;
  const data = await apiRequest('POST', '/api/ops/browser/tabs/authorize', {
    origin: current.origin, token: current.token, timeoutMs: 12000,
    body: { tab_id: tabId, origin: url.origin, path: url.pathname || '/', title: String(tab.title || '').slice(0, 300) }
  });
  if (connection !== current) return { ok: true, status: await statusPayload() };
  lastState = publicState(data);
  lastError = '';
  updateBadge();
  return { ok: true, status: await statusPayload() };
}

async function revokeTabFromPopup(message) {
  if (!connection) throw new BridgeError('not_paired', 'Pair the extension with IPC first.');
  const tabId = Number(message.tabId);
  if (!Number.isInteger(tabId) || tabId < 1) throw new BridgeError('tab_not_authorized', 'No authorized tab was selected.');
  const current = connection;
  const data = await apiRequest('POST', '/api/ops/browser/tabs/revoke', { origin: current.origin, token: current.token, body: { tab_id: tabId, reason: 'tab_not_authorized' }, timeoutMs: 12000 });
  if (connection !== current) return { ok: true, status: await statusPayload() };
  lastState = publicState(data);
  updateBadge();
  return { ok: true, status: await statusPayload() };
}

async function disconnectFromPopup() {
  if (!connection) throw new BridgeError('not_paired', 'Pair the extension with IPC first.');
  const current = connection;
  const data = await apiRequest('POST', '/api/ops/browser/disconnect', { origin: current.origin, token: current.token, timeoutMs: 12000 });
  if (connection !== current) return { ok: true, status: await statusPayload() };
  lastState = publicState(data);
  updateBadge();
  return { ok: true, status: await statusPayload() };
}

async function handleRefresh() {
  if (connection) {
    try { await refreshState(); lastError = ''; }
    catch (error) { if (error && error.status === 401) await markRevoked(error.message); else lastError = publicError(error).error; }
  }
  updateBadge();
  return { ok: true, status: await statusPayload() };
}

async function handleMessage(message) {
  const type = message.type;
  if (type === 'status') return { ok: true, status: await statusPayload() };
  if (type === 'refresh') return await handleRefresh();
  if (type === 'pair') return await pairExtension(message);
  if (type === 'authorize-tab') return await authorizeCurrentTab(message);
  if (type === 'revoke-tab') return await revokeTabFromPopup(message);
  if (type === 'disconnect') return await disconnectFromPopup();
  return { ok: false, code: 'unknown_request', error: 'Unknown extension request.' };
}

function isExtensionPage(sender) {
  return Boolean(sender && sender.id === chrome.runtime.id && typeof sender.url === 'string' && sender.url.indexOf(chrome.runtime.getURL('')) === 0);
}

chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
  if (!isExtensionPage(sender) || !message || typeof message !== 'object') return;
  initPromise.then(() => handleMessage(message)).then((result) => sendResponse(result), (error) => sendResponse(publicError(error)));
  return true;
});

chrome.alarms.onAlarm.addListener((alarm) => { if (alarm && alarm.name === ALARM_NAME) void wake(); });
chrome.runtime.onStartup.addListener(() => { void wake(); });
chrome.runtime.onInstalled.addListener(() => { void wake(); });

chrome.tabs.onUpdated.addListener((tabId, changeInfo) => {
  initPromise.then(() => {
    if (!connection || !lastState || !changeInfo || typeof changeInfo.url !== 'string') return;
    const tab = (lastState.tabs || []).find((item) => item && item.tab_id === tabId);
    if (!tab) return;
    let origin = '';
    try { origin = new URL(changeInfo.url).origin; } catch (error) { origin = ''; }
    if (origin !== tab.origin) scheduleProactiveRevoke(tabId, 'cross_origin_navigation');
  }).catch(() => {});
});

chrome.tabs.onRemoved.addListener((tabId) => {
  initPromise.then(() => {
    if (!connection || !lastState) return;
    const tab = (lastState.tabs || []).find((item) => item && item.tab_id === tabId);
    if (tab) scheduleProactiveRevoke(tabId, 'tab_closed');
  }).catch(() => {});
});

async function wake() {
  try {
    await initPromise;
    await ensureAlarm();
    if (connection && runningGen !== generation) startLoops();
  } catch (error) { /* wake is best effort */ }
}

async function bootstrap() {
  try {
    try { await chrome.storage.local.setAccessLevel({ accessLevel: 'TRUSTED_CONTEXTS' }); } catch (error) { /* older engines */ }
    try { await chrome.storage.session.setAccessLevel({ accessLevel: 'TRUSTED_CONTEXTS' }); } catch (error) { /* older engines */ }
  } catch (error) { /* access level hardening is best effort */ }
  try {
    const local = await chrome.storage.local.get([CONNECTION_KEY, REVOKED_KEY, LAST_ORIGIN_KEY]);
    if (typeof local[LAST_ORIGIN_KEY] === 'string') lastOrigin = local[LAST_ORIGIN_KEY];
    const saved = local[CONNECTION_KEY];
    if (saved && typeof saved === 'object' && typeof saved.token === 'string' && saved.token && typeof saved.origin === 'string') {
      const origin = normalizeOrigin(saved.origin);
      connection = { origin: origin, token: saved.token, connectionId: saved.connectionId || '', sessionId: saved.sessionId || '', label: saved.label || 'Edge', pairedAt: saved.pairedAt || 0 };
      lastOrigin = origin;
      revoked = null;
    } else {
      const marker = local[REVOKED_KEY];
      if (marker && typeof marker === 'object') {
        revoked = { origin: typeof marker.origin === 'string' ? marker.origin : '', message: typeof marker.message === 'string' && marker.message ? marker.message : 'Browser access was revoked in IPC.' };
        if (revoked.origin) lastOrigin = revoked.origin;
      }
    }
    try {
      const session = await chrome.storage.session.get([PROCESSED_KEY]);
      if (Array.isArray(session[PROCESSED_KEY])) processed = session[PROCESSED_KEY].filter((id) => typeof id === 'string').slice(-MAX_PROCESSED);
    } catch (error) { processed = []; }
    await ensureAlarm();
    if (connection) {
      await fetchStateQuietly();
      startLoops();
    }
  } catch (error) {
    lastError = 'The extension could not restore its saved pairing.';
  }
  updateBadge();
}

const initPromise = bootstrap();
