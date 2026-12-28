(() => {
  'use strict';
  if (globalThis.__ipcEdgeBridgeReader) return;
  globalThis.__ipcEdgeBridgeReader = true;

  const CHANNEL = 'ipc-edge-bridge';
  const MAX_CONTROLS = 80;
  const MAX_TABLES = 6;
  const MAX_ROWS = 30;
  const MAX_COLS = 12;
  const MAX_CELL = 400;
  const MAX_TEXT = 20000;
  const FILLABLE_TYPES = new Set(['text', 'search', 'email', 'url', 'tel', 'number']);
  const CLICKABLE_ROLES = new Set(['button', 'link', 'checkbox', 'radio', 'tab', 'menuitem', 'menuitemcheckbox', 'menuitemradio', 'option', 'combobox', 'textbox', 'switch']);
  const SENSITIVE_AUTOCOMPLETE = new Set(['current-password', 'new-password', 'one-time-code', 'cc-name', 'cc-given-name', 'cc-additional-name', 'cc-family-name', 'cc-number', 'cc-exp', 'cc-exp-month', 'cc-exp-year', 'cc-csc', 'cc-type']);
  const SENSITIVE_FIELD_RE = /(?:password|passwd|passcode|passphrase|pass[_\-\s]?code|\bpwd\b|\bpass\b|\bsecret\b|\btoken\b|\botp\b|one[\s_-]?time|\b2fa\b|\bmfa\b|verif(?:y|ication)[\s_-]?code|auth[\s_-]?code|\bcvv\b|\bcvc\b|\bcsc\b|credit[\s_-]?card|card[\s_-]?(?:number|num|no)\b|cc[\s_-]?(?:num|number|csc|cvv|exp)|expiry[\s_-]?(?:date|month|year)|expiration[\s_-]?(?:date|month|year)|iban|bank[\s_-]?account|account[\s_-]?number|routing[\s_-]?number|\bssn\b|social[\s_-]?security|\bpin\b|密码|验证码|令牌|卡号|信用卡|银行卡|安全码|有效期|支付密码|口令)/i;
  const SENSITIVE_CLICK_RE = /(?:pay\s*now|confirm\s+payment|submit\s+payment|complete\s+(?:purchase|payment|order)|place\s+order|buy\s+now|\bcheckout\b|transfer\s+(?:money|funds)|\bwithdraw\b|立即支付|确认支付|立即购买|提交订单|确认订单|转账|提现)/i;

  let snapshot = null;

  function fail(code, message) { return { ok: false, error_code: code, error: message }; }
  function raise(code, message) { const err = new Error(message); err.code = code; throw err; }
  function collapse(value) { return String(value == null ? '' : value).replace(/\s+/g, ' ').trim(); }
  function sensitiveHint(value) { return SENSITIVE_FIELD_RE.test(value || ''); }
  function sensitiveClick(value) { return SENSITIVE_CLICK_RE.test(value || ''); }
  function metaSensitive(meta) { return Boolean(meta && (meta.type === 'password' || SENSITIVE_AUTOCOMPLETE.has(meta.autocomplete || '') || sensitiveHint(meta.name) || sensitiveHint(meta.ident))); }

  function isRendered(el) {
    if (!el || !el.isConnected || el.hidden) return false;
    if (el.closest('[inert]')) return false;
    const style = getComputedStyle(el);
    if (style.display === 'none' || style.visibility === 'hidden' || style.visibility === 'collapse' || parseFloat(style.opacity) === 0) return false;
    const rect = el.getBoundingClientRect();
    return rect.width >= 1 && rect.height >= 1;
  }

  function isDisabled(el) {
    try { if (el.matches(':disabled')) return true; } catch (error) { /* ignore */ }
    return el.getAttribute('aria-disabled') === 'true';
  }

  function inputType(el) {
    return (el.getAttribute('type') || (el.tagName === 'BUTTON' ? 'submit' : 'text')).toLowerCase();
  }

  function controlRole(el) {
    const explicit = (el.getAttribute('role') || '').trim().toLowerCase().split(/\s+/)[0];
    if (explicit && CLICKABLE_ROLES.has(explicit)) return explicit;
    const tag = el.tagName.toLowerCase();
    if (tag === 'a' && el.hasAttribute('href')) return 'link';
    if (tag === 'button' || tag === 'summary') return 'button';
    if (tag === 'select') return 'combobox';
    if (tag === 'textarea') return 'textbox';
    if (tag === 'input') {
      const type = inputType(el);
      if (type === 'hidden' || type === 'file') return null;
      if (type === 'checkbox' || type === 'radio') return type;
      if (type === 'button' || type === 'submit' || type === 'reset' || type === 'image') return 'button';
      return 'textbox';
    }
    if (el.isContentEditable) return 'textbox';
    return null;
  }

  function controlType(el, tag) {
    if (tag === 'input' || tag === 'button') return inputType(el);
    if (tag === 'select') return el.multiple ? 'select-multiple' : 'select-one';
    return '';
  }

  function controlName(el, role, type, tag) {
    const aria = collapse(el.getAttribute('aria-label') || '');
    let primary = '';
    if (tag === 'input') {
      if (role === 'button') primary = collapse(el.getAttribute('value') || el.value || el.getAttribute('alt') || '');
      else {
        const labels = el.labels ? Array.from(el.labels).map((label) => collapse(label.innerText)).filter(Boolean).join(' ') : '';
        primary = labels || collapse(el.getAttribute('placeholder') || '');
      }
    } else if (tag === 'textarea' || tag === 'select') {
      const labels = el.labels ? Array.from(el.labels).map((label) => collapse(label.innerText)).filter(Boolean).join(' ') : '';
      primary = labels || collapse(el.getAttribute('placeholder') || '');
    } else {
      primary = collapse(el.innerText || '');
    }
    let name = [primary, aria].filter(Boolean).join(' ');
    if (!name) name = collapse(el.getAttribute('title') || el.getAttribute('name') || '');
    return collapse(name).slice(0, 200);
  }

  function controlIdent(el) {
    return [el.id, el.getAttribute('name'), el.getAttribute('placeholder'), el.getAttribute('aria-label'), el.getAttribute('autocomplete'), el.getAttribute('title'), el.getAttribute('data-testid')].filter(Boolean).join(' ').slice(0, 100);
  }

  function describe(el, role) {
    const tag = el.tagName.toLowerCase();
    const type = controlType(el, tag);
    const meta = {
      role: role,
      tag: tag.slice(0, 16),
      type: type.slice(0, 24),
      autocomplete: (el.getAttribute('autocomplete') || '').trim().toLowerCase().slice(0, 32),
      name: controlName(el, role, type, tag),
      ident: controlIdent(el),
      disabled: isDisabled(el)
    };
    return meta;
  }

  function collectControls() {
    const selector = 'a[href], button, input, select, textarea, summary, [role], [contenteditable="true"], [contenteditable=""]';
    const found = [];
    for (const el of document.querySelectorAll(selector)) {
      if (!isRendered(el)) continue;
      const role = controlRole(el);
      if (!role || !CLICKABLE_ROLES.has(role)) continue;
      found.push({ el: el, meta: describe(el, role) });
    }
    return found;
  }

  function cellText(cell, state) {
    let text = collapse(cell.innerText || '');
    if (text.length > MAX_CELL) { text = text.slice(0, MAX_CELL); state.truncated = true; }
    return text;
  }

  function extractTables() {
    const state = { truncated: false };
    const tables = [];
    for (const table of document.querySelectorAll('table')) {
      if (table.parentElement && table.parentElement.closest('table')) continue;
      if (!isRendered(table)) continue;
      const rowsEls = Array.from(table.rows).filter(isRendered);
      if (!rowsEls.length) continue;
      if (tables.length >= MAX_TABLES) { state.truncated = true; break; }
      let headerCells = null;
      let start = 0;
      const firstCells = Array.from(rowsEls[0].cells).filter(isRendered);
      if (firstCells.length && firstCells.every((cell) => cell.tagName === 'TH')) { headerCells = firstCells; start = 1; }
      let headers = [];
      if (headerCells) {
        if (headerCells.length > MAX_COLS) state.truncated = true;
        headers = headerCells.slice(0, MAX_COLS).map((cell) => cellText(cell, state));
      }
      const rows = [];
      for (const tr of rowsEls.slice(start)) {
        if (rows.length >= MAX_ROWS) { state.truncated = true; break; }
        const cells = Array.from(tr.cells).filter(isRendered);
        if (!cells.length) continue;
        if (cells.length > MAX_COLS) state.truncated = true;
        rows.push(cells.slice(0, MAX_COLS).map((cell) => cellText(cell, state)));
      }
      if (!headers.length && !rows.length) continue;
      tables.push({ headers: headers, rows: rows });
    }
    return { tables: tables, truncated: state.truncated };
  }

  function pageLocation() {
    if (location.protocol !== 'http:' && location.protocol !== 'https:') raise('page_unavailable', 'This page is not an http(s) page.');
    return { origin: location.origin, path: location.pathname || '/', title: collapse(document.title || '').slice(0, 200) };
  }

  function makeSnapshotId() {
    const bytes = new Uint8Array(12);
    crypto.getRandomValues(bytes);
    let id = 's';
    for (const byte of bytes) id += byte.toString(16).padStart(2, '0');
    return id;
  }

  function doRead(payload) {
    const locationInfo = pageLocation();
    let truncated = false;
    let text = document.body ? String(document.body.innerText || '') : '';
    text = text.replace(/\r\n?/g, '\n').replace(/[ \t]+\n/g, '\n').replace(/\n{3,}/g, '\n\n').trim();
    if (text.length > MAX_TEXT) { text = text.slice(0, MAX_TEXT); truncated = true; }
    let tables = [];
    if (payload.include_tables !== false) {
      const extracted = extractTables();
      tables = extracted.tables;
      if (extracted.truncated) truncated = true;
    }
    const controls = [];
    const refs = new Map();
    const found = collectControls();
    let count = 0;
    for (const item of found) {
      if (count >= MAX_CONTROLS) { truncated = true; break; }
      count += 1;
      const ref = 'e' + count;
      refs.set(ref, { el: item.el, meta: item.meta });
      controls.push(Object.assign({ ref: ref }, item.meta));
    }
    snapshot = { id: makeSnapshotId(), refs: refs };
    return Object.assign({}, locationInfo, { text: text, tables: tables, controls: controls, snapshot_id: snapshot.id, truncated: truncated });
  }

  function resolveAction(payload) {
    if (!snapshot || !payload || typeof payload.snapshot_id !== 'string' || payload.snapshot_id !== snapshot.id) raise('stale_ref', 'The page snapshot changed or expired. Read the page again.');
    const ref = typeof payload.ref === 'string' ? payload.ref : '';
    const entry = snapshot.refs.get(ref);
    if (!entry || !entry.el || !entry.el.isConnected || !isRendered(entry.el)) raise('stale_ref', 'The element is no longer available. Read the page again.');
    return { ref: ref, el: entry.el, meta: entry.meta };
  }

  function doScroll(payload) {
    const info = pageLocation();
    snapshot = null;
    const direction = payload.direction;
    let amount = Number(payload.amount);
    if (!Number.isFinite(amount) || amount < 0) amount = 600;
    const root = document.scrollingElement || document.documentElement;
    if (direction === 'top') {
      window.scrollTo({ top: 0, left: Math.max(0, window.scrollX), behavior: 'instant' });
    } else if (direction === 'bottom') {
      window.scrollTo({ top: Math.max(0, root.scrollHeight - window.innerHeight), left: Math.max(0, window.scrollX), behavior: 'instant' });
    } else if (direction === 'down') {
      window.scrollBy({ top: amount, left: 0, behavior: 'instant' });
    } else if (direction === 'up') {
      window.scrollBy({ top: -amount, left: 0, behavior: 'instant' });
    } else {
      raise('unsupported_command', 'Unknown scroll direction.');
    }
    return Object.assign({}, info, { scroll_x: Math.max(0, Math.round(window.scrollX)), scroll_y: Math.max(0, Math.round(window.scrollY)) });
  }

  function doClick(payload) {
    const info = pageLocation();
    const action = resolveAction(payload);
    snapshot = null;
    const el = action.el;
    const meta = action.meta;
    if (meta.disabled || isDisabled(el)) raise('not_interactable', 'That element is disabled.');
    if (sensitiveClick(meta.name)) raise('blocked_action', 'Payment, purchase, order, and money-transfer actions are blocked.');
    if (!CLICKABLE_ROLES.has(meta.role)) raise('not_interactable', 'That element cannot be clicked.');
    if (!isRendered(el)) raise('stale_ref', 'The element is no longer visible. Read the page again.');
    try { el.scrollIntoView({ block: 'center', inline: 'nearest', behavior: 'instant' }); } catch (error) { /* ignore */ }
    try {
      if (typeof el.click === 'function') el.click();
      else el.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true, view: window }));
    } catch (error) {
      raise('not_interactable', 'That element could not be clicked.');
    }
    return Object.assign({}, info, { ref: action.ref });
  }

  function doFill(payload) {
    const info = pageLocation();
    const action = resolveAction(payload);
    snapshot = null;
    const el = action.el;
    const meta = action.meta;
    if (meta.disabled || isDisabled(el)) raise('not_interactable', 'That field is disabled.');
    if (metaSensitive(meta)) raise('sensitive_field', 'Passwords, payment details, verification codes, tokens, and other sensitive fields cannot be filled.');
    const tag = meta.tag;
    const type = meta.type;
    if (!(tag === 'textarea' || tag === 'select' || (tag === 'input' && FILLABLE_TYPES.has(type)))) raise('not_interactable', 'Only non-sensitive text, search, email, url, tel, number, textarea, and select fields can be filled.');
    const freshRole = controlRole(el);
    const fresh = freshRole ? describe(el, freshRole) : null;
    if (!fresh || metaSensitive(fresh) || fresh.disabled) raise('sensitive_field', 'That field cannot be filled.');
    if (fresh.tag !== meta.tag || fresh.type !== meta.type) raise('not_interactable', 'The field changed. Read the page again.');
    if (el.readOnly) raise('not_interactable', 'That field is read-only.');
    if (typeof payload.value !== 'string') raise('not_interactable', 'A text value is required.');
    const value = payload.value;
    if (value.length > 2000) raise('value_too_long', 'The value is too long.');
    let targetValue = value;
    if (tag === 'select') {
      const options = Array.from(el.options || []);
      const lower = value.trim().toLowerCase();
      const option = options.find((item) => !item.disabled && (item.value === value || collapse(item.textContent) === value)) || options.find((item) => !item.disabled && collapse(item.textContent).toLowerCase() === lower);
      if (!option) raise('option_not_found', 'No matching option was found.');
      targetValue = option.value;
    } else if (el.maxLength >= 0 && value.length > el.maxLength) {
      raise('value_too_long', 'The value is longer than the field allows.');
    }
    try {
      el.focus({ preventScroll: true });
      let proto = HTMLInputElement.prototype;
      if (tag === 'textarea') proto = HTMLTextAreaElement.prototype;
      else if (tag === 'select') proto = HTMLSelectElement.prototype;
      const descriptor = Object.getOwnPropertyDescriptor(proto, 'value');
      if (descriptor && descriptor.set) descriptor.set.call(el, targetValue);
      else el.value = targetValue;
      el.dispatchEvent(new Event('input', { bubbles: true }));
      el.dispatchEvent(new Event('change', { bubbles: true }));
    } catch (error) {
      raise('fill_failed', 'The field could not be filled.');
    }
    if (el.value !== targetValue) raise('fill_failed', 'The field rejected that value.');
    return Object.assign({}, info, { ref: action.ref });
  }

  chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
    if (window.top !== window) return;
    if (!sender || sender.id !== chrome.runtime.id) return;
    if (!message || message.channel !== CHANNEL) return;
    let response;
    try {
      const payload = message.payload && typeof message.payload === 'object' ? message.payload : {};
      if (message.op === 'read') response = { ok: true, result: doRead(payload) };
      else if (message.op === 'scroll') response = { ok: true, result: doScroll(payload) };
      else if (message.op === 'click') response = { ok: true, result: doClick(payload) };
      else if (message.op === 'fill') response = { ok: true, result: doFill(payload) };
      else response = fail('unsupported_command', 'The page operation is not supported.');
    } catch (error) {
      response = fail((error && error.code) || 'content_error', (error && error.message) || 'The page operation failed.');
    }
    sendResponse(response);
  });
})();
