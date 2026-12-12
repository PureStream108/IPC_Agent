// Read-only "契约 / 验收" panel for foundation-engine projects.
//
// renderFoundationPanel(detail) is the single entry point used by the project
// detail view. It is a pure function: it never touches the DOM and returns null
// whenever the panel must stay invisible, so a backend that has not wired the
// foundation field yet produces no markup at all -- never an empty shell.
function foundationPanelValue(value) {
  if (typeof value === 'string') return value;
  if (typeof value === 'number' || typeof value === 'boolean') return String(value);
  return '';
}

function foundationPanelHas(map, key) {
  return typeof key === 'string' && Object.prototype.hasOwnProperty.call(map, key);
}

const FOUNDATION_VERDICT_LABELS = {
  supported: '证据支持',
  contradicted: '存在反证',
  insufficient: '证据不足',
  not_applicable: '不适用',
};

// Same semantic colours the project/run badges already use.
const FOUNDATION_VERDICT_CLASSES = {
  supported: 'bg-emerald-50 text-emerald-700',
  contradicted: 'bg-rose-50 text-rose-700',
  insufficient: 'bg-amber-50 text-amber-700',
  not_applicable: 'bg-slate-100 text-slate-600',
};

const FOUNDATION_POLICY_LABELS = {
  verified_flag: '本地验证 Flag',
  platform_flags: '平台裁决 Flag',
  goals: '目标验收',
};

const FOUNDATION_KIND_LABELS = {flag: 'FLAG', goal: '目标', objective: '总体目标'};

function foundationPanelDescription(item) {
  const candidates = [
    item.description,
    item.criteria && item.criteria.description,
    item.target && item.target.description,
  ];
  for (const candidate of candidates) {
    const text = foundationPanelValue(candidate).trim();
    if (text) return text;
  }
  return '';
}

function foundationPanelItem(item, index) {
  const raw = item && typeof item === 'object' ? item : {};
  const result = foundationPanelValue(raw.result).trim();
  const kind = foundationPanelValue(raw.kind).trim().toLowerCase();
  const gaps = Array.isArray(raw.gaps)
    ? raw.gaps.map(gap => foundationPanelValue(gap).trim()).filter(Boolean)
    : [];
  return {
    key: foundationPanelValue(raw.key).trim() || 'item-' + index,
    kind,
    kindLabel: foundationPanelHas(FOUNDATION_KIND_LABELS, kind) ? FOUNDATION_KIND_LABELS[kind] : kind.toUpperCase(),
    description: foundationPanelDescription(raw),
    required: raw.required !== false,
    requiredLabel: raw.required === false ? '可选' : '必需',
    result,
    resultLabel: foundationPanelHas(FOUNDATION_VERDICT_LABELS, result) ? FOUNDATION_VERDICT_LABELS[result] : '待判定',
    resultClass: foundationPanelHas(FOUNDATION_VERDICT_CLASSES, result)
      ? FOUNDATION_VERDICT_CLASSES[result]
      : 'bg-slate-100 text-slate-500',
    gaps,
  };
}

// The engine travels on the detail, on its project summary or inside the
// foundation payload itself, depending on how far the backend wiring has gone.
function foundationPanelEngine(detail, foundation) {
  const candidates = [
    detail.engine,
    detail.project && typeof detail.project === 'object' ? detail.project.engine : '',
    foundation && typeof foundation === 'object' ? foundation.engine : '',
  ];
  for (const candidate of candidates) {
    if (typeof candidate === 'string' && candidate) return candidate;
  }
  return '';
}

function renderFoundationPanel(detail) {
  if (!detail || typeof detail !== 'object') return null;
  const foundation = detail.foundation;
  if (!foundation || typeof foundation !== 'object' || Array.isArray(foundation)) return null;
  if (foundationPanelEngine(detail, foundation) !== 'foundation') return null;

  const version = foundationPanelValue(foundation.version).trim();
  const policy = foundationPanelValue(foundation.policy).trim();
  const verdict = foundationPanelValue(foundation.verdict).trim();
  const objective = foundationPanelValue(foundation.objective).trim();
  const scope = foundationPanelValue(foundation.scope).trim();
  const items = (Array.isArray(foundation.items) ? foundation.items : []).map(foundationPanelItem);
  // "foundation: {}" carries no contract version, item or scope yet; stay quiet
  // instead of reserving an empty card while the backend field is being wired.
  if (!version && !policy && !verdict && !objective && !scope && !items.length) return null;

  const meta = [];
  if (version) meta.push('契约 v' + version);
  if (policy) meta.push('策略 ' + (foundationPanelHas(FOUNDATION_POLICY_LABELS, policy) ? FOUNDATION_POLICY_LABELS[policy] : policy));

  return {
    verdict,
    verdictLabel: foundationPanelHas(FOUNDATION_VERDICT_LABELS, verdict) ? FOUNDATION_VERDICT_LABELS[verdict] : '待判定',
    verdictClass: foundationPanelHas(FOUNDATION_VERDICT_CLASSES, verdict)
      ? FOUNDATION_VERDICT_CLASSES[verdict]
      : 'bg-slate-100 text-slate-500',
    version,
    policy,
    metaLabel: meta.join(' · '),
    objective,
    scope,
    items,
  };
}

if (typeof window !== 'undefined') window.renderFoundationPanel = renderFoundationPanel;
