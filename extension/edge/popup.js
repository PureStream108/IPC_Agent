'use strict';

const $ = (id) => document.getElementById(id);
let state = null;
let currentTab = null;
let currentTabUrl = null;
let busy = false;
let refreshing = false;
let originInitialized = false;

function send(message) {
  return new Promise((resolve, reject) => {
    chrome.runtime.sendMessage(message, (response) => {
      const error = chrome.runtime.lastError;
      if (error) { reject(new Error(error.message || 'The extension is not available.')); return; }
      resolve(response);
    });
  });
}

async function call(message) {
  const response = await send(message);
  if (!response || response.ok === false) {
    const error = new Error((response && response.error) || 'The extension request failed.');
    error.code = response && response.code;
    throw error;
  }
  return response;
}

function showError(error) {
  const box = $('errorBox');
  const text = error ? (error.message || String(error)) : '';
  box.textContent = text;
  box.hidden = !text;
}

function parseHttpUrl(value) {
  try {
    const parsed = new URL(value);
    if (parsed.protocol === 'http:' || parsed.protocol === 'https:') return parsed;
  } catch (error) { /* invalid */ }
  return null;
}

function isCurrentTabAuthorized() {
  if (!state || !currentTab || typeof currentTab.id !== 'number') return false;
  return (state.tabs || []).some((tab) => tab && tab.tab_id === currentTab.id);
}

function render() {
  const connected = Boolean(state && state.paired);
  $('pairForm').hidden = connected;
  $('connectedSection').hidden = !connected;
  const pill = $('statusPill');
  const statusLine = $('statusLine');
  let label = 'Not paired';
  let tone = 'idle';
  let line = 'Pair with a code from the IPC Edge panel.';
  if (connected) {
    const status = (state.connection && state.connection.status) || 'connecting';
    if (status === 'active') { label = 'Active'; tone = 'ok'; line = state.online ? 'Connected' : 'Waiting for IPC...'; }
    else if (status === 'paused') { label = 'Paused'; tone = 'warn'; line = 'Paused in IPC'; }
    else if (status === 'disconnected') { label = 'Disconnected'; tone = 'idle'; line = 'Authorize a tab to resume.'; }
    else if (status === 'revoked') { label = 'Revoked'; tone = 'bad'; line = state.error || 'Pair again.'; }
    else { label = 'Connecting'; tone = 'idle'; line = 'Connecting to IPC...'; }
  } else if (state && state.revoked) {
    label = 'Revoked'; tone = 'bad'; line = state.error || 'Browser access was revoked in IPC.';
  }
  pill.textContent = label;
  pill.className = 'pill ' + tone;
  statusLine.textContent = line;
  if (!originInitialized && !connected) {
    $('originInput').value = (state && state.origin) || 'http://127.0.0.1:8000';
    originInitialized = true;
  }
  if (connected) {
    $('originText').textContent = state.origin || '';
    const conn = state.connection || {};
    $('metaText').textContent = (conn.label || 'Edge') + ' · ' + (state.online ? 'online' : 'offline');
    const tabs = state.tabs || [];
    $('tabCount').textContent = tabs.length ? String(tabs.length) : '';
    const list = $('tabList');
    list.textContent = '';
    for (const tab of tabs) {
      const item = document.createElement('li');
      item.className = 'tab';
      const info = document.createElement('div');
      info.className = 'tab-info';
      const title = document.createElement('span');
      title.className = 'tab-title';
      let host = tab.origin || '';
      try { host = new URL(tab.origin).host; } catch (error) { /* keep origin */ }
      title.textContent = tab.title || host || 'Tab';
      title.title = tab.title || host || '';
      const hostLine = document.createElement('span');
      hostLine.className = 'tab-host';
      hostLine.textContent = host + (tab.url_path && tab.url_path !== '/' ? tab.url_path : '');
      info.appendChild(title);
      info.appendChild(hostLine);
      const revoke = document.createElement('button');
      revoke.type = 'button';
      revoke.className = 'ghost small';
      revoke.textContent = 'Revoke';
      revoke.disabled = busy;
      revoke.addEventListener('click', () => { revokeTab(tab.tab_id); });
      item.appendChild(info);
      item.appendChild(revoke);
      list.appendChild(item);
    }
    $('noTabs').hidden = tabs.length > 0;
  }
  renderCurrentTab();
}

function renderCurrentTab() {
  const footer = $('currentTab');
  const button = $('authorizeButton');
  if (!currentTab || !currentTab.id) { footer.textContent = ''; button.disabled = true; button.textContent = 'Authorize current tab'; return; }
  const url = parseHttpUrl(currentTabUrl);
  if (!url) {
    footer.textContent = 'Current tab: not supported';
    button.disabled = true;
    button.textContent = 'Authorize current tab';
    return;
  }
  footer.textContent = 'Current tab: ' + url.host + (url.pathname && url.pathname !== '/' ? url.pathname : '');
  if (isCurrentTabAuthorized()) {
    button.textContent = 'Current tab authorized';
    button.disabled = true;
  } else {
    button.textContent = 'Authorize current tab';
    button.disabled = busy;
  }
}

async function refresh() {
  if (refreshing) return;
  refreshing = true;
  try {
    const tabs = await chrome.tabs.query({ active: true, lastFocusedWindow: true });
    currentTab = tabs && tabs[0] ? tabs[0] : null;
    let url = currentTab ? currentTab.url : '';
    if (!url && currentTab && typeof currentTab.id === 'number') {
      try { const fresh = await chrome.tabs.get(currentTab.id); url = fresh && fresh.url; currentTab = fresh || currentTab; } catch (error) { url = ''; }
    }
    currentTabUrl = url || '';
    const result = await call({ type: 'refresh' });
    state = result.status;
    render();
  } catch (error) {
    showError(error);
  } finally {
    refreshing = false;
  }
}

async function pair() {
  showError(null);
  const rawOrigin = $('originInput').value.trim();
  let origin = '';
  try {
    const parsed = new URL(rawOrigin);
    if ((parsed.protocol !== 'http:' && parsed.protocol !== 'https:') || parsed.username || parsed.password) throw new Error('unsupported');
    origin = parsed.origin;
  } catch (error) {
    showError(new Error('Enter the IPC origin, for example http://127.0.0.1:8000.'));
    return;
  }
  const code = $('codeInput').value.trim();
  if (!code) { showError(new Error('Enter the pairing code.')); return; }
  const button = $('pairButton');
  if (busy) return;
  busy = true;
  button.disabled = true;
  try {
    let granted = false;
    try { granted = await chrome.permissions.contains({ origins: [origin + '/*'] }); } catch (error) { granted = false; }
    if (!granted) {
      let allowed = false;
      try { allowed = await chrome.permissions.request({ origins: [origin + '/*'] }); } catch (error) { allowed = false; }
      if (!allowed) { showError(new Error('Site access for ' + origin + ' was not granted.')); return; }
    }
    const result = await call({ type: 'pair', origin: origin, code: code, label: 'Edge' });
    state = result.status;
    $('codeInput').value = '';
    render();
    await refresh();
  } catch (error) {
    showError(error);
  } finally {
    busy = false;
    button.disabled = false;
    render();
  }
}

async function authorizeCurrentTab() {
  if (busy || !currentTab || typeof currentTab.id !== 'number') return;
  showError(null);
  busy = true;
  try {
    const result = await call({ type: 'authorize-tab', tabId: currentTab.id });
    state = result.status;
    render();
    await refresh();
  } catch (error) {
    showError(error);
  } finally {
    busy = false;
    render();
  }
}

async function revokeTab(tabId) {
  if (busy) return;
  showError(null);
  busy = true;
  render();
  try {
    const result = await call({ type: 'revoke-tab', tabId: Number(tabId) });
    state = result.status;
    render();
  } catch (error) {
    showError(error);
  } finally {
    busy = false;
    render();
  }
}

async function disconnect() {
  if (busy) return;
  showError(null);
  busy = true;
  $('disconnectButton').disabled = true;
  try {
    const result = await call({ type: 'disconnect' });
    state = result.status;
    render();
    await refresh();
  } catch (error) {
    showError(error);
  } finally {
    busy = false;
    $('disconnectButton').disabled = false;
    render();
  }
}

$('pairForm').addEventListener('submit', (event) => { event.preventDefault(); pair(); });
$('authorizeButton').addEventListener('click', authorizeCurrentTab);
$('disconnectButton').addEventListener('click', disconnect);
$('originInput').addEventListener('input', () => { originInitialized = true; });

refresh();
setInterval(() => { if (!busy) refresh(); }, 2500);
