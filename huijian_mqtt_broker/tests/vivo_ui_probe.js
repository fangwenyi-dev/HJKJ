const fs = require('fs');
const vm = require('vm');
const jsPath = __JS_PATH__;
const source = fs.readFileSync(jsPath, 'utf8');
const needle = 'window.VivoLife = { init: init, refresh: refresh };';
if (source.indexOf(needle) < 0) throw new Error('export anchor missing');
const replacement = [
  'window.VivoLife = { init: init, refresh: refresh, __test: {',
  '  S: S, TIMEOUTS: TIMEOUTS, init: init, refresh: refresh, refreshOnce: refreshOnce,',
  '  resetRefresh: function () { _refreshPromise = null; },',
  '  setEnabled: setEnabled, ackRestart: ackRestart, openModal: openModal, closeModal: closeModal,',
  '  confirmInstall: confirmInstall, confirmSync: confirmSync, confirmAddIntegration: confirmAddIntegration,',
  '  startBind: startBind, retryBind: retryBind, pollFlow: pollFlow, saveBindOptions: saveBindOptions,',
  '  selectAllFiltered: selectAllFiltered, clearSelected: clearSelected, updateSelectUi: updateSelectUi,',
  '  applyFilterUi: applyFilterUi, hasValidQr: hasValidQr, activeEntry: activeEntry, clearFlowState: clearFlowState,',
  '  stopPoll: stopPoll, render: render, renderModal: renderModal, onRootClick: onRootClick, onRootChange: onRootChange,',
  '  onModalClick: onModalClick, onModalChange: onModalChange, onModalInput: onModalInput,',
  '  filteredOptions: filteredOptions, entriesOf: entriesOf, modalSignature: modalSignature',
  '} };'
].join('\n');
const instrumented = source.replace(needle, replacement);

const toasts = [];
const calls = [];
const responses = {};
const defaults = {};
let hostInnerSets = 0;
let hostQueryMap = {};
let hostQueryAllMap = {};
let fakeTimers = new Map();
let timerSeq = 0;

function makeClassList() {
  const set = new Set();
  return {
    _set: set,
    add: function (n) { set.add(n); },
    remove: function (n) { set.delete(n); },
    contains: function (n) { return set.has(n); },
    toggle: function (n, v) {
      const on = v === undefined ? !set.has(n) : !!v;
      if (on) set.add(n); else set.delete(n);
      return on;
    }
  };
}

const hostEl = {
  id: '', className: '', hidden: true, _html: '', listeners: {},
  addEventListener: function (type, fn) { (this.listeners[type] = this.listeners[type] || []).push(fn); },
  querySelector: function (sel) { return hostQueryMap[sel] || null; },
  querySelectorAll: function (sel) { return hostQueryAllMap[sel] || []; }
};
Object.defineProperty(hostEl, 'innerHTML', {
  get: function () { return this._html; },
  set: function (v) { this._html = String(v); hostInnerSets += 1; }
});
const rootEl = { id: 'vivoRoot', innerHTML: '', listeners: {},
  addEventListener: function (type, fn) { (this.listeners[type] = this.listeners[type] || []).push(fn); } };
const countEl = { textContent: '' };
const saveBtn = { disabled: false, textContent: '' };
const visibleEl = { textContent: '' };
const searchEl = { disabled: false, value: '' };
const extraEls = { vivoSelectedCount: countEl, vivoSaveBtn: saveBtn, vivoVisibleCount: visibleEl, vivoDeviceSearch: searchEl };
const bodyEl = { classList: makeClassList(), children: [], appendChild: function (el) { this.children.push(el); } };
const docListeners = {};
const documentStub = {
  readyState: 'loading',
  body: bodyEl,
  activeElement: null,
  getElementById: function (id) {
    if (id === 'vivoRoot') return rootEl;
    if (id === 'vivoModalRoot') return hostEl;
    return extraEls[id] || null;
  },
  createElement: function () { return hostEl; },
  addEventListener: function (type, fn) { (docListeners[type] = docListeners[type] || []).push(fn); },
  querySelector: function () { return null; },
  querySelectorAll: function () { return []; }
};
const windowStub = { location: { pathname: '/local/', origin: 'http://ha.local' }, open: function () {} };

function status(extra) {
  const base = {
    ok: true, enabled: true, ha_version: '2026.12.0', ha_version_ok: true,
    min_ha_version: '2026.3.0', ha_api_ok: true, ha_api_error: null,
    bridge: {
      installed: true, version: '2026.09.22.1', vendor_available: true,
      vendor_version: '2026.09.22.1', vendor_matches_installed: true,
      update_available: false, config_flow_ready: true, config_flow_error: null,
      restart_pending: null, entries: []
    }
  };
  const out = Object.assign({}, base, extra || {});
  out.bridge = Object.assign({}, base.bridge, (extra && extra.bridge) || {});
  return out;
}
function entry(extra) {
  return Object.assign({ entry_id: 'e1', title: 'vivo 桥接', state: 'loaded', disabled: false,
    bound: false, selected_count: 0, selected: [] }, extra || {});
}
const QR1 = 'data:image/png;base64,QUFBQQ==';
const QR2 = 'data:image/png;base64,QkJCQg==';
function qrFlow(id, qr) {
  return { ok: true, entry_id: 'e1', flow_id: id || 'f1', state: 'qr', step_id: 'qr',
    qr_data_url: qr || QR1, qr_available: true };
}
function selectFlow(extra) {
  return Object.assign({ ok: true, entry_id: 'e1', flow_id: 'f1', state: 'select', step_id: 'init',
    selection_key: 'deviceList',
    options: [ { value: 'light.a', label: '客厅灯' }, { value: 'light.b', label: '卧室灯' },
      { value: 'cover.c', label: '窗帘' }, { value: 'sensor.d', label: '温度' } ],
    selected: ['light.a'] }, extra || {});
}
function enqueue(rel, item) { (responses[rel] = responses[rel] || []).push(item); return item; }
function mkResponse(st, body) {
  return { ok: st >= 200 && st < 300, status: st, json: function () { return Promise.resolve(body); } };
}
async function fetchStub(url, init) {
  const full = String(url);
  const rel = full.split('api/vivo/')[1] || full;
  const qi = rel.indexOf('?');
  const key = qi >= 0 ? rel.slice(0, qi) : rel;
  const call = { rel: rel, key: key, method: (init && init.method) || 'GET',
    body: init && init.body ? JSON.parse(init.body) : null,
    headers: init && init.headers };
  calls.push(call);
  const list = responses[key];
  const item = (list && list.length) ? list.shift() : (defaults[key] || { status: 200, body: { ok: true } });
  if (item.defer) {
    return new Promise(function (resolve, reject) {
      item.resolve = function (body, st) { resolve(mkResponse(st || 200, body)); };
      item.reject = function (err) { reject(err || new Error('deferred failure')); };
    });
  }
  if (item.error) throw item.error;
  return mkResponse(item.status || 200, item.body);
}
function fakeSetTimeout(fn, ms) { const id = ++timerSeq; fakeTimers.set(id, { fn: fn, ms: ms }); return id; }
function fakeClearTimeout(id) { fakeTimers.delete(id); }
const sandbox = {
  window: windowStub, document: documentStub, console: console,
  setTimeout: fakeSetTimeout, clearTimeout: fakeClearTimeout,
  AbortController: AbortController, fetch: fetchStub,
  showToast: function (message, type) { toasts.push({ message: message, type: type }); },
  INGRESS_BASE: '/local/'
};
vm.createContext(sandbox);
vm.runInContext(instrumented, sandbox, { filename: 'vivo-life.js' });
const M = windowStub.VivoLife.__test;
const S = M.S;

function tick(ms) { return new Promise(function (resolve) { setTimeout(resolve, ms || 0); }); }
function check(cond, msg) { if (!cond) throw new Error(msg); }
async function waitFor(fn, label) {
  for (let i = 0; i < 400; i++) { if (fn()) return; await tick(5); }
  throw new Error('timeout waiting for: ' + label);
}
function TIMER_MS(ms) {
  let n = 0;
  for (const t of fakeTimers.values()) if (t.ms === ms) n += 1;
  return n;
}
async function flushTimerMs(ms) {
  for (const pair of Array.from(fakeTimers.entries())) {
    if (pair[1].ms === ms) { fakeTimers.delete(pair[0]); pair[1].fn(); }
  }
  await tick(20);
}
function reset() {
  Object.assign(S, {
    status: null, loading: false, error: null, busy: false, modal: null, modalBusy: false,
    cancelling: false, modalError: null, installConfirm: false, syncConfirm: false, addConfirm: false,
    flowId: null, flowEntryId: null, flowState: '', flowStepId: '', selectionKey: '', qrDataUrl: '',
    qrAvailable: false, options: [], filter: '', pollError: '', pollGen: 0, pollTimer: null,
    lastFocus: null, _modalSig: '', _modalShown: false
  });
  S.selected = new Set();
  M.resetRefresh();
  calls.length = 0;
  toasts.length = 0;
  fakeTimers.clear();
  for (const k of Object.keys(responses)) delete responses[k];
  for (const k of Object.keys(defaults)) delete defaults[k];
  defaults.status = { status: 200, body: status() };
  hostEl._html = '';
  hostEl.hidden = true;
  hostInnerSets = 0;
  for (const k of Object.keys(hostQueryMap)) delete hostQueryMap[k];
  for (const k of Object.keys(hostQueryAllMap)) delete hostQueryAllMap[k];
  bodyEl.classList = makeClassList();
  rootEl.innerHTML = '';
  countEl.textContent = '';
  saveBtn.disabled = false;
  saveBtn.textContent = '';
  visibleEl.textContent = '';
  searchEl.disabled = false;
  searchEl.value = '';
}

(async function main() {
  // ---------------- A. init 单例 / 监听 / 首次 status ----------------
  reset();
  enqueue('status', { body: status() });
  M.init();
  M.init();
  await tick(30);
  check(hostEl.id === 'vivoModalRoot', 'init: host id');
  check(hostEl.className === 'oc-modal-root', 'init: host class');
  check(hostEl.hidden === true, 'init: host hidden');
  check(bodyEl.children.indexOf(hostEl) >= 0, 'init: host appended');
  check((rootEl.listeners.click || []).length === 1 && (rootEl.listeners.change || []).length === 1, 'init: root listeners');
  check((hostEl.listeners.click || []).length === 1 && (hostEl.listeners.change || []).length === 1, 'init: modal click/change listeners');
  check((hostEl.listeners.input || []).length === 1, 'init: modal input listener');
  check((docListeners.keydown || []).length === 1, 'init: esc listener');
  check(calls.filter(function (c) { return c.key === 'status'; }).length === 1, 'init: one status request (idempotent init)');
  check(S.status && S.status.bridge.installed === true, 'init: status loaded');
  check(calls[0].headers['X-Huijian-UI'] === '1', 'init: X-Huijian-UI header');
  check(calls[0].method === 'GET', 'init: status GET');

  // ---------------- B. 根页面：hero / 开关 / 状态卡 / 绑定卡 ----------------
  reset();
  S.status = status({ bridge: { entries: [entry()] } });
  M.render();
  let html = rootEl.innerHTML;
  check(html.indexOf('VIVO SMART LIFE · VIVOHOMEBRIDGE') >= 0, 'hero eyebrow');
  check(html.indexOf('>vivo智慧生活<') >= 0, 'hero title');
  check(html.indexOf('扫码绑定 vivo 智慧生活…') >= 0, 'unbound bind button');
  check(html.indexOf('打开 HA 集成页面') >= 0, 'open HA integrations button');
  check(html.indexOf('未绑定') >= 0, 'unbound state shown');
  check(html.indexOf('当前同步设备数') >= 0, 'synced count row');

  // bound entry -> 管理同步设备… + chips
  S.status = status({ bridge: { entries: [entry({ bound: true, selected_count: 2,
    selected: [{ entity_id: 'light.a', name: '客厅灯' }, { entity_id: 'light.b', name: '卧室灯' }] })] } });
  M.render();
  html = rootEl.innerHTML;
  check(html.indexOf('管理同步设备…') >= 0, 'bound button');
  check(html.indexOf('已同步设备（部分）') >= 0 && html.indexOf('客厅灯') >= 0 && html.indexOf('卧室灯') >= 0, 'selected chips');
  check(html.indexOf('已绑定') >= 0, 'bound state shown');

  // update_available warning + sync button + restart pending + config_flow_error
  S.status = status({
    ha_api_ok: false, ha_api_error: 'HA API 连不上',
    bridge: {
      entries: [entry()], update_available: true, version: '2026.09.01.1',
      vendor_version: '2026.09.22.1', config_flow_ready: false, config_flow_error: '请重启 HA',
      restart_pending: { action: 'install', version: '2026.09.22.1' }
    }
  });
  M.render();
  html = rootEl.innerHTML;
  check(html.indexOf('内置快照与已安装副本不一致') >= 0, 'update_available warning');
  check(html.indexOf('同步内置快照…') >= 0, 'sync button');
  check(html.indexOf('等待重启 Home Assistant') >= 0, 'restart pending warning');
  check(html.indexOf('我已重启 HA，清除提示') >= 0, 'clear restart button');
  check(html.indexOf('已安装 vivohomebridge v2026.09.22.1') >= 0, 'restart pending text');
  check(html.indexOf('请重启 HA') >= 0, 'config_flow_error shown');
  check(html.indexOf('HA API 连不上') >= 0, 'ha_api_error shown');

  // enabled=false: 只读，没有安装/添加/绑定卡
  reset();
  S.status = status({ enabled: false, bridge: { installed: false, entries: [] } });
  M.render();
  html = rootEl.innerHTML;
  check(html.indexOf('开启之前，本页只做只读检测') >= 0, 'readonly hint before enabling');
  check(html.indexOf('从内置快照安装…') < 0, 'install card hidden while disabled');
  check(html.indexOf('添加 vivohomebridge 集成…') < 0, 'add card hidden while disabled');
  check(html.indexOf('扫码绑定 vivo 智慧生活…') < 0, 'bind button hidden while disabled');
  check(html.indexOf('我已知悉风险，启用「vivo智慧生活」') >= 0, 'enable switch text');
  check(html.indexOf('data-vivo-change="enabled"') >= 0, 'enable switch input');
  // 开启：POST enabled true → refresh
  enqueue('enabled', { body: { ok: true, enabled: true } });
  enqueue('status', { body: status({ enabled: true, bridge: { installed: false, entries: [] } }) });
  M.onRootChange({ target: { getAttribute: function (n) { return n === 'data-vivo-change' ? 'enabled' : null; }, checked: true } });
  await waitFor(function () { return S.status && S.status.enabled === true; }, 'enable refresh');
  const enCall = calls.filter(function (c) { return c.key === 'enabled'; })[0];
  check(enCall && enCall.method === 'POST' && enCall.body.enabled === true, 'enabled POST body');
  check(calls.filter(function (c) { return c.key === 'status'; }).length === 1, 'refresh after enabled');
  check(hostEl.hidden === true, 'enable does not open modal');
  check(S.busy === false, 'enable busy reset');
  M.render();
  check(rootEl.innerHTML.indexOf('从内置快照安装…') >= 0, 'install card appears after enabling (not installed)');

  // ---------------- C. QR 绑定 + 轮询不闪烁 ----------------
  reset();
  S.status = status({ bridge: { entries: [entry()] } });
  M.render();
  enqueue('options/start', { body: qrFlow('f1', QR1) });
  await M.startBind(entry());
  check(S.modal === 'bind' && S.flowId === 'f1' && S.flowState === 'qr', 'startBind: qr state');
  check(S.modalBusy === false && S.busy === false, 'startBind: busy reset');
  check(hostEl.hidden === false, 'startBind: modal visible');
  check(hostEl.innerHTML.indexOf('src="' + QR1 + '"') >= 0, 'QR img src rendered');
  check(hostEl.innerHTML.indexOf('vivo 智慧生活 App（≥ 6.0）') >= 0, 'QR instruction app version');
  check(hostEl.innerHTML.indexOf('本页会自动进入设备选择') >= 0, 'QR auto-advance copy');
  check(hostEl.innerHTML.indexOf('每 2 秒') >= 0, 'QR polling copy');
  const startCall = calls.filter(function (c) { return c.key === 'options/start'; })[0];
  check(startCall.method === 'POST' && startCall.body.entry_id === 'e1', 'options/start body');
  check(TIMER_MS(2000) === 1, 'startBind: poll scheduled in 2s');

  // 状态/QR 未变：poll 后不重建 modal（防闪烁）
  hostInnerSets = 0;
  enqueue('options/poll', { body: qrFlow('f1', QR1) });
  await flushTimerMs(2000);
  await waitFor(function () { return calls.some(function (c) { return c.key === 'options/poll'; }); }, 'same-qr poll');
  await tick(20);
  const pollCall = calls.filter(function (c) { return c.key === 'options/poll'; })[0];
  check(pollCall.rel === 'options/poll?flow_id=f1' && pollCall.method === 'GET', 'poll url/method');
  check(hostInnerSets === 0, 'unchanged QR rebuilt the modal (sets=' + hostInnerSets + ')');
  check(hostEl.innerHTML.indexOf(QR1) >= 0, 'old QR still displayed');
  check(TIMER_MS(2000) === 1, 'next poll scheduled after unchanged QR');

  // 新 QR：重建一次并显示新图
  hostInnerSets = 0;
  enqueue('options/poll', { body: qrFlow('f1', QR2) });
  await flushTimerMs(2000);
  await waitFor(function () { return hostInnerSets > 0; }, 'new QR rerender');
  check(hostEl.innerHTML.indexOf(QR2) >= 0, 'new QR shown');
  check(hostEl.innerHTML.indexOf(QR1) < 0, 'old QR replaced');
  check(TIMER_MS(2000) === 1, 'poll continues after new QR');

  // 一次 poll 失败：显示可重试文案并继续轮询，恢复后清错误
  enqueue('options/poll', { status: 502, body: { ok: false, error: '读取绑定状态失败', code: 'options_poll_failed' } });
  await flushTimerMs(2000);
  await waitFor(function () { return S.pollError.indexOf('查询绑定状态失败') >= 0; }, 'poll error state');
  check(hostEl.innerHTML.indexOf('查询绑定状态失败') >= 0, 'poll error rendered');
  check(TIMER_MS(2000) === 1, 'poll retries after poll error');
  enqueue('options/poll', { body: qrFlow('f1', QR2) });
  await flushTimerMs(2000);
  await waitFor(function () { return S.pollError === ''; }, 'poll error cleared');
  check(hostEl.innerHTML.indexOf('查询绑定状态失败') < 0, 'poll error cleared from modal');

  // ---------------- D. QR → select 转换与本地选择 ----------------
  enqueue('options/poll', { body: selectFlow({ selected: ['light.a'] }) });
  await flushTimerMs(2000);
  await waitFor(function () { return S.flowState === 'select'; }, 'select state');
  check(S.flowId === 'f1' && S.options.length === 4, 'select: options stored');
  check(S.selected.size === 1 && S.selected.has('light.a'), 'select: server preselection');
  check(TIMER_MS(2000) === 0 && S.pollTimer === null, 'select: polling stopped');
  html = hostEl.innerHTML;
  check(html.indexOf('客厅灯') >= 0 && html.indexOf('卧室灯') >= 0 && html.indexOf('窗帘') >= 0, 'select: labels rendered');
  check(html.indexOf('保存并同步 1 台') >= 0, 'select: save button count');
  check(html.indexOf('全选当前筛选') >= 0 && html.indexOf('清空') >= 0, 'select: tools');
  check(html.indexOf('id="vivoDeviceSearch"') >= 0, 'select: search input');
  check(html.indexOf('id="vivoSelectedCount"') >= 0 && html.indexOf('id="vivoVisibleCount"') >= 0, 'select: counters');

  // 搜索只隐藏行、不重绘
  const rowA = { getAttribute: function (n) { return n === 'data-vivo-row' ? 'light.a' : null; }, hidden: false };
  const rowB = { getAttribute: function (n) { return n === 'data-vivo-row' ? 'light.b' : null; }, hidden: false };
  const rowC = { getAttribute: function (n) { return n === 'data-vivo-row' ? 'cover.c' : null; }, hidden: false };
  const rowD = { getAttribute: function (n) { return n === 'data-vivo-row' ? 'sensor.d' : null; }, hidden: false };
  hostQueryAllMap['[data-vivo-row]'] = [rowA, rowB, rowC, rowD];
  hostInnerSets = 0;
  M.onModalInput({ target: { getAttribute: function (n) { return n === 'data-vivo-input' ? 'search' : null; }, value: '灯' } });
  check(S.filter === '灯', 'search filter stored');
  check(rowA.hidden === false && rowB.hidden === false && rowC.hidden === true && rowD.hidden === true, 'search hides non-matching rows');
  check(visibleEl.textContent === '2', 'visible count updated');
  check(hostInnerSets === 0, 'search must not rebuild modal');
  check(S.selected.size === 1, 'search does not change selection');

  // 全选当前筛选：只加当前筛选匹配的
  hostQueryAllMap['[data-vivo-change="device"]'] = [];
  M.selectAllFiltered();
  check(S.selected.has('light.a') && S.selected.has('light.b') && !S.selected.has('cover.c') && !S.selected.has('sensor.d'), 'select all filtered only');
  check(S.selected.size === 2 && saveBtn.textContent === '保存并同步 2 台' && saveBtn.disabled === false, 'select-all updates count/button');
  // 清空
  M.clearSelected();
  check(S.selected.size === 0 && saveBtn.textContent === '保存并同步 0 台' && saveBtn.disabled === true, 'clear empties selection and disables save');

  // 单个 checkbox 变更：只改计数/按钮，不重绘
  hostInnerSets = 0;
  M.onModalChange({ target: { getAttribute: function (n) {
      if (n === 'data-vivo-change') return 'device';
      if (n === 'data-vivo-value') return 'light.b';
      return null;
    }, checked: true, closest: function () { return { classList: { toggle: function () {} } }; } } });
  check(S.selected.has('light.b'), 'checkbox adds entity');
  check(countEl.textContent === '1', 'checkbox updates selected counter');
  check(saveBtn.textContent === '保存并同步 1 台' && saveBtn.disabled === false, 'checkbox updates save button');
  check(hostInnerSets === 0, 'checkbox change rebuilt modal');
  M.onModalChange({ target: { getAttribute: function (n) {
      if (n === 'data-vivo-change') return 'device';
      if (n === 'data-vivo-value') return 'light.b';
      return null;
    }, checked: false, closest: function () { return { classList: { toggle: function () {} } }; } } });
  check(!S.selected.has('light.b') && countEl.textContent === '0' && saveBtn.disabled === true, 'checkbox uncheck updates');
  // 恢复 filter 供后续（S.filter 仍为 灯）
  S.filter = '';

  // ---------------- E. 保存成功 ----------------
  M.onModalChange({ target: { getAttribute: function (n) {
      if (n === 'data-vivo-change') return 'device';
      if (n === 'data-vivo-value') return 'light.b';
      return null;
    }, checked: true, closest: function () { return { classList: { toggle: function () {} } }; } } });
  M.onModalChange({ target: { getAttribute: function (n) {
      if (n === 'data-vivo-change') return 'device';
      if (n === 'data-vivo-value') return 'light.a';
      return null;
    }, checked: true, closest: function () { return { classList: { toggle: function () {} } }; } } });
  check(S.selected.size === 2, 'precondition: two selected');
  M.renderModal(true); // reset stale filter in DOM after direct S.filter reset
  enqueue('options/save', { body: { ok: true, state: 'saved', entry_id: 'e1', selected_count: 2,
    selected: [{ entity_id: 'light.a', name: '客厅灯' }, { entity_id: 'light.b', name: '卧室灯' }] } });
  enqueue('status', { body: status({ bridge: { entries: [entry({ bound: true, selected_count: 2,
    selected: [{ entity_id: 'light.a', name: '客厅灯' }, { entity_id: 'light.b', name: '卧室灯' }] })] } }) });
  await M.saveBindOptions();
  const saveCall = calls.filter(function (c) { return c.key === 'options/save'; })[0];
  check(saveCall, 'save request sent');
  check(saveCall.method === 'POST', 'save is POST');
  check(saveCall.body.flow_id === 'f1' && saveCall.body.entry_id === 'e1', 'save flow/entry');
  check(saveCall.body.entity_ids.length === 2 && saveCall.body.entity_ids.indexOf('light.a') >= 0 && saveCall.body.entity_ids.indexOf('light.b') >= 0, 'save entity_ids');
  check(S.modal === null && S.flowId === null && S.flowState === '' && S.flowEntryId === null, 'save: modal/flow cleared');
  check(hostEl.hidden === true && hostEl.innerHTML === '', 'save: modal hidden/cleared');
  check(bodyEl.classList.contains('oc-modal-open') === false, 'save: body modal class removed');
  check(toasts.some(function (t) { return t.message.indexOf('已保存并同步 2 台') >= 0 && t.type === 'ok'; }), 'save: toast');
  check(calls.filter(function (c) { return c.key === 'status'; }).length === 1, 'save: refreshAfterWrite ran');
  check(S.status.bridge.entries[0].bound === true, 'save: refreshed status applied');
  check(TIMER_MS(2000) === 0, 'save: no poll left');

  // ---------------- F. 保存失败 / flow_expired / 重新获取二维码 ----------------
  reset();
  S.status = status({ bridge: { entries: [entry()] } });
  M.render();
  enqueue('options/start', { body: selectFlow({ flow_id: 'f1' }) });
  await M.startBind(entry());
  check(S.modal === 'bind' && S.flowState === 'select' && S.flowId === 'f1', 'precondition: select');
  enqueue('options/save', { status: 502, body: { ok: false, error: '保存超时，请稍后刷新确认', code: 'options_save_failed' } });
  await M.saveBindOptions();
  check(S.modal === 'bind' && S.modalBusy === false && S.busy === false, 'save failure keeps modal open');
  check(S.flowId === 'f1' && S.flowState === 'select' && S.selected.has('light.a'), 'save failure keeps flow/selection');
  check(S.modalError === '保存超时，请稍后刷新确认', 'save failure error message');
  check(hostEl.innerHTML.indexOf('保存超时，请稍后刷新确认') >= 0, 'save failure error rendered');
  check(hostEl.innerHTML.indexOf('保存并同步 1 台') >= 0, 'save retry button still rendered');
  check(hostEl.hidden === false, 'save failure modal visible');

  enqueue('options/save', { status: 409, body: { ok: false, error: 'vivo 配置流程已失效，请重新发起', code: 'flow_expired' } });
  await M.saveBindOptions();
  check(S.modal === 'bind' && S.flowId === null && S.flowState === '', 'flow_expired clears flow but keeps modal');
  check(S.modalBusy === false && S.busy === false, 'flow_expired resets busy');
  check(S.modalError.indexOf('重新获取二维码') >= 0, 'flow_expired guides to retry QR');
  check(hostEl.innerHTML.indexOf('data-vivo-action="retry-bind"') >= 0, 'flow_expired retry button');
  check(hostEl.innerHTML.indexOf('重新获取二维码') >= 0, 'flow_expired retry copy');
  check(TIMER_MS(2000) === 0, 'flow_expired no poll');

  enqueue('options/start', { body: qrFlow('f2', QR2) });
  await M.retryBind();
  check(S.modal === 'bind' && S.flowId === 'f2' && S.flowState === 'qr' && S.modalError === null, 'retryBind starts new flow');
  check(hostEl.innerHTML.indexOf(QR2) >= 0, 'retryBind shows new QR');
  check(TIMER_MS(2000) === 1, 'retryBind resumes polling');

  // ---------------- G. 取消/关闭语义 ----------------
  // 成功：必须 await options/cancel，期间 busy，完成后关闭
  reset();
  S.status = status({ bridge: { entries: [entry()] } });
  M.render();
  enqueue('options/start', { body: qrFlow('f1', QR1) });
  await M.startBind(entry());
  check(TIMER_MS(2000) === 1, 'cancel test precondition: poll scheduled');
  const cancelItem = enqueue('options/cancel', { defer: true });
  const closing = M.closeModal();
  await waitFor(function () { return calls.some(function (c) { return c.key === 'options/cancel'; }); }, 'cancel request dispatched');
  const cancelCall = calls.filter(function (c) { return c.key === 'options/cancel'; })[0];
  check(cancelCall.method === 'POST' && cancelCall.body.flow_id === 'f1', 'cancel body flow_id');
  check(S.modal === 'bind' && S.modalBusy === true && S.cancelling === true, 'cancelling state');
  check(S.flowId === 'f1', 'flow retained while cancel in flight');
  check(TIMER_MS(2000) === 0, 'poll stopped while cancelling');
  cancelItem.resolve({ ok: true, cancelled: true, already_gone: false });
  await closing;
  await tick(10);
  check(S.modal === null && S.flowId === null && S.flowEntryId === null, 'closed after cancel resolves');
  check(S.modalBusy === false && S.cancelling === false, 'cancel busy flags reset');
  check(hostEl.hidden === true && hostEl.innerHTML === '', 'modal hidden after cancel');
  check(calls.filter(function (c) { return c.key === 'status'; }).length === 0, 'closing itself does not refresh');

  // 失败：保留弹窗/flow，显示可重试错误，恢复轮询
  reset();
  S.status = status({ bridge: { entries: [entry()] } });
  M.render();
  enqueue('options/start', { body: qrFlow('f1', QR1) });
  await M.startBind(entry());
  enqueue('options/cancel', { status: 502, body: { ok: false, error: 'Home Assistant 取消失败', code: 'flow_cancel_failed' } });
  await M.closeModal();
  check(S.modal === 'bind' && S.modalBusy === false && S.cancelling === false, 'cancel failure keeps modal');
  check(S.flowId === 'f1' && S.flowState === 'qr', 'cancel failure keeps flow');
  check(S.modalError.indexOf('取消失败') >= 0 && S.modalError.indexOf('重试') >= 0, 'cancel failure retryable error');
  check(hostEl.innerHTML.indexOf('取消失败') >= 0, 'cancel failure error rendered');
  check(TIMER_MS(2000) === 1, 'cancel failure resumes polling in qr');
  enqueue('options/cancel', { body: { ok: true, cancelled: true, already_gone: false } });
  await M.closeModal();
  check(S.modal === null && S.flowId === null, 'second cancel succeeds and closes');
  check(TIMER_MS(2000) === 0, 'retry cancel does not leave poll timer');

  // busy 时 Esc / closeModal 不生效
  reset();
  S.modal = 'bind'; S.modalBusy = true; S.flowId = 'f1'; S.flowState = 'qr'; S.qrAvailable = true; S.qrDataUrl = QR1;
  M.renderModal(true);
  await M.closeModal();
  docListeners.keydown[0]({ key: 'Escape' });
  await tick(10);
  check(calls.length === 0 && S.modal === 'bind', 'busy modal ignores closeModal and Escape');
  S.modalBusy = false;
  S.modal = 'install';
  docListeners.keydown[0]({ key: 'Escape' });
  await tick(10);
  check(S.modal === null, 'Escape closes non-busy modal');

  // 无 flow 的普通弹窗关闭不发 cancel
  reset();
  S.status = status({ bridge: { installed: false, entries: [] } });
  M.openModal('install');
  check(S.modal === 'install', 'openModal install');
  await M.closeModal();
  check(S.modal === null && calls.length === 0, 'plain modal close makes no requests');

  // select 弹窗关闭也必须调 options/cancel
  reset();
  S.modal = 'bind'; S.flowId = 'f1'; S.flowState = 'select'; S.flowEntryId = 'e1';
  S.options = [{ value: 'light.a', label: '客厅灯' }]; S.selected = new Set(['light.a']);
  M.renderModal(true);
  enqueue('options/cancel', { body: { ok: true, cancelled: true } });
  await M.closeModal();
  check(calls.length === 1 && calls[0].key === 'options/cancel' && calls[0].body.flow_id === 'f1', 'select close calls options/cancel');
  check(S.modal === null && S.flowId === null, 'select close completes');

  // ---------------- H. 安装 / 同步 / 添加确认与旧刷新竞态 ----------------
  reset();
  S.status = status({ bridge: { installed: false, entries: [] } });
  M.render();
  check(rootEl.innerHTML.indexOf('从内置快照安装…') >= 0, 'install card button');
  check(rootEl.innerHTML.indexOf('Apache-2.0') >= 0, 'install card license copy');
  M.openModal('install');
  check(S.modal === 'install' && S.installConfirm === false, 'install modal opened, unchecked');
  const confirmBtn = { disabled: true };
  hostQueryMap['[data-vivo-action="confirm-install"]'] = confirmBtn;
  await M.confirmInstall();
  check(calls.filter(function (c) { return c.key === 'install'; }).length === 0, 'unchecked install sends no request');
  M.onModalChange({ target: { getAttribute: function (n) { return n === 'data-vivo-change' ? 'install-confirm' : null; }, checked: true } });
  check(S.installConfirm === true && confirmBtn.disabled === false, 'install checkbox enables confirm button');

  // 旧刷新在写之前发起并延迟返回；写成功后 refreshAfterWrite 必须等它结束再刷一轮且最终是新快照
  const oldStatus = enqueue('status', { defer: true });
  const inFlightRefresh = M.refresh();
  await tick(10);
  const installItem = enqueue('install', { defer: true });
  enqueue('status', { body: status({ bridge: { installed: true, entries: [], version: '2026.09.22.1',
    config_flow_ready: false, config_flow_error: '请先完整重启 Home Assistant',
    restart_pending: { action: 'install', version: '2026.09.22.1' } } }) });
  const installing = M.confirmInstall();
  await waitFor(function () { return calls.some(function (c) { return c.key === 'install'; }); }, 'install request');
  const installCall = calls.filter(function (c) { return c.key === 'install'; })[0];
  check(installCall.method === 'POST' && installCall.body.confirm === true, 'install confirm body');
  check(S.modalBusy === true && S.busy === true, 'install busy state');
  check(S.modal === 'install' && hostEl.hidden === false, 'install modal stays during request');
  check(hostEl.innerHTML.indexOf('安装中…') >= 0, 'install busy button text');
  installItem.resolve({ ok: true, version: '2026.09.22.1', restart_required: true });
  await tick(20);
  check(S.modal === null, 'install success closes modal before refresh');
  check(calls.filter(function (c) { return c.key === 'status'; }).length === 1, 'old refresh still pending, no fresh status yet');
  // 旧刷新返回安装前旧状态
  oldStatus.resolve(status({ bridge: { installed: false, entries: [] } }));
  await installing;
  check(calls.filter(function (c) { return c.key === 'status'; }).length === 2, 'refreshAfterWrite ran a fresh status after old refresh');
  check(S.status.bridge.installed === true, 'fresh post-write status wins over stale in-flight response');
  check(S.status.bridge.restart_pending && S.status.bridge.restart_pending.action === 'install', 'new restart_pending state visible');
  check(toasts.some(function (t) { return t.message.indexOf('已安装 vivohomebridge') >= 0; }), 'install success toast');
  check(S.busy === false && S.modalBusy === false, 'install busy reset');
  M.render();
  check(rootEl.innerHTML.indexOf('等待重启 Home Assistant') >= 0, 'restart notice after install');

  // 安装失败：保留弹窗 + 错误，可重试
  reset();
  S.status = status({ bridge: { installed: false, entries: [] } });
  M.openModal('install');
  M.onModalChange({ target: { getAttribute: function (n) { return n === 'data-vivo-change' ? 'install-confirm' : null; }, checked: true } });
  enqueue('install', { status: 409, body: { ok: false, error: '安装前需要显式确认（confirm: true）', code: 'confirm_required' } });
  await M.confirmInstall();
  check(S.modal === 'install' && S.modalBusy === false && S.busy === false, 'install failure keeps modal');
  check(S.modalError.indexOf('显式确认') >= 0, 'install failure error kept');
  check(hostEl.innerHTML.indexOf('显式确认') >= 0 && hostEl.innerHTML.indexOf('确认安装') >= 0, 'install failure error + retry rendered');
  check(S.installConfirm === true, 'install failure keeps checkbox');
  enqueue('install', { body: { ok: true, version: '2026.09.22.1' } });
  enqueue('status', { body: status({ bridge: { entries: [] } }) });
  await M.confirmInstall();
  check(S.modal === null && S.modalError === null && S.status.bridge.installed === true, 'install retry succeeds and refreshes');

  // 同步：需确认；POST sync {confirm:true}
  reset();
  S.status = status({ bridge: { entries: [entry()], version: '2026.09.01.1', update_available: true } });
  M.render();
  check(rootEl.innerHTML.indexOf('同步内置快照…') >= 0, 'sync button present');
  M.openModal('sync');
  check(S.modal === 'sync', 'sync modal');
  M.onModalChange({ target: { getAttribute: function (n) { return n === 'data-vivo-change' ? 'sync-confirm' : null; }, checked: true } });
  enqueue('sync', { body: { ok: true, changed: true, version: '2026.09.22.1' } });
  enqueue('status', { body: status({ bridge: { entries: [entry()] } }) });
  await M.confirmSync();
  const syncCall = calls.filter(function (c) { return c.key === 'sync'; })[0];
  check(syncCall.method === 'POST' && syncCall.body.confirm === true, 'sync confirm body');
  check(S.modal === null && S.syncConfirm === false, 'sync modal closed');
  check(toasts.some(function (t) { return t.message.indexOf('已同步 vivohomebridge') >= 0; }), 'sync toast');
  check(calls.filter(function (c) { return c.key === 'status'; }).length === 1, 'sync refresh');
  // 无需同步分支
  S.status = status({ bridge: { entries: [entry()], version: '2026.09.22.1', update_available: true } });
  M.openModal('sync');
  M.onModalChange({ target: { getAttribute: function (n) { return n === 'data-vivo-change' ? 'sync-confirm' : null; }, checked: true } });
  enqueue('sync', { body: { ok: true, changed: false, version: '2026.09.22.1' } });
  enqueue('status', { body: status({ bridge: { entries: [entry()] } }) });
  await M.confirmSync();
  check(toasts.some(function (t) { return t.message.indexOf('无需同步') >= 0; }), 'sync unchanged toast');

  // 添加集成：需勾选「我已知悉风险并同意添加」
  reset();
  S.status = status({ bridge: { installed: true, entries: [], config_flow_ready: true } });
  M.render();
  check(rootEl.innerHTML.indexOf('添加 vivohomebridge 集成…') >= 0, 'add button present');
  M.openModal('add');
  check(S.modal === 'add' && S.addConfirm === false, 'add modal opened');
  check(hostEl.innerHTML.indexOf('我已知悉风险并同意添加') >= 0, 'add confirm copy');
  await M.confirmAddIntegration();
  check(calls.filter(function (c) { return c.key === 'integration/add'; }).length === 0, 'unchecked add sends no request');
  M.onModalChange({ target: { getAttribute: function (n) { return n === 'data-vivo-change' ? 'add-confirm' : null; }, checked: true } });
  enqueue('integration/add', { body: { ok: true, entry_id: 'e9', title: 'vivo智慧生活桥接',
    entries: [entry({ entry_id: 'e9', title: 'vivo智慧生活桥接' })] } });
  enqueue('status', { body: status({ bridge: { entries: [entry({ entry_id: 'e9', title: 'vivo智慧生活桥接' })] } }) });
  await M.confirmAddIntegration();
  const addCall = calls.filter(function (c) { return c.key === 'integration/add'; })[0];
  check(addCall.method === 'POST' && addCall.body.confirm === true, 'integration/add confirm body');
  check(S.modal === null && S.addConfirm === false, 'add modal closed');
  check(toasts.some(function (t) { return t.message.indexOf('vivo智慧生活桥接') >= 0; }), 'add toast with title');
  check(calls.filter(function (c) { return c.key === 'status'; }).length === 1, 'add refresh');
  check(S.status.bridge.entries.length === 1 && S.status.bridge.entries[0].entry_id === 'e9', 'add refreshed status applied');

  // 添加失败：保留弹窗显示错误
  reset();
  S.status = status({ bridge: { installed: true, entries: [], config_flow_ready: true } });
  M.openModal('add');
  M.onModalChange({ target: { getAttribute: function (n) { return n === 'data-vivo-change' ? 'add-confirm' : null; }, checked: true } });
  enqueue('integration/add', { status: 409, body: { ok: false, error: 'vivo智慧生活桥接集成已存在，无需重复添加', code: 'already_configured' } });
  await M.confirmAddIntegration();
  check(S.modal === 'add' && S.modalBusy === false && S.busy === false, 'add failure keeps modal');
  check(S.modalError.indexOf('已存在') >= 0, 'add failure error retained');
  check(hostEl.innerHTML.indexOf('已存在') >= 0, 'add failure error rendered');

  // config_flow_ready=false 阻止打开添加弹窗
  reset();
  S.status = status({ bridge: { installed: true, entries: [], config_flow_ready: false, config_flow_error: '请先重启 HA' } });
  M.render();
  check(rootEl.innerHTML.indexOf('HA 尚未加载 vivohomebridge 的配置流程') >= 0, 'add card explains config flow not ready');
  check(rootEl.innerHTML.indexOf('data-vivo-action="open-add"') >= 0, 'add button exists (disabled)');
  M.openModal('add');
  check(S.modal === null, 'openModal(add) blocked while config flow not ready');

  // 重启提示 ack：POST restart/ack + refresh
  reset();
  S.status = status({ bridge: { entries: [], restart_pending: { action: 'install', version: '2026.09.22.1' } } });
  M.render();
  check(rootEl.innerHTML.indexOf('我已重启 HA，清除提示') >= 0, 'clear restart button rendered');
  enqueue('restart/ack', { body: { ok: true, cleared: true } });
  enqueue('status', { body: status({ bridge: { entries: [], restart_pending: null } }) });
  await M.ackRestart();
  const ackCall = calls.filter(function (c) { return c.key === 'restart/ack'; })[0];
  check(ackCall && ackCall.method === 'POST', 'restart/ack POST');
  check(calls.filter(function (c) { return c.key === 'status'; }).length === 1, 'ack refresh');
  check(S.status.bridge.restart_pending === null, 'ack cleared pending');
  check(S.busy === false, 'ack busy reset');
  check(toasts.some(function (t) { return t.message.indexOf('已清除重启提示') >= 0; }), 'ack toast');

  // ---------------- I. 根事件委托：点击绑定按钮打开弹窗 ----------------
  reset();
  S.status = status({ bridge: { entries: [entry()] } });
  M.render();
  enqueue('options/start', { body: qrFlow('f3', QR1) });
  const bindTarget = { getAttribute: function (n) { return n === 'data-vivo-action' ? 'bind' : null; },
    closest: function () { return this; } };
  rootEl.listeners.click[0]({ target: bindTarget });
  await waitFor(function () { return S.modal === 'bind' && S.flowId === 'f3'; }, 'root delegated bind click');
  check(hostEl.hidden === false && hostEl.innerHTML.indexOf(QR1) >= 0, 'delegated bind click shows modal');
  // 遮罩点击关闭（非 busy）：走同一个 closeModal → options/cancel
  enqueue('options/cancel', { body: { ok: true, cancelled: true } });
  const closeTarget = { getAttribute: function (n) { return n === 'data-vivo-action' ? 'close-modal' : null; },
    closest: function () { return this; } };
  hostEl.listeners.click[0]({ target: closeTarget });
  await waitFor(function () { return S.modal === null; }, 'mask click close');
  check(calls.some(function (c) { return c.key === 'options/cancel'; }), 'mask click awaited options/cancel');

  // ---------------- J. 代际 token：关闭重开后旧 poll 响应不得覆盖 ----------------
  reset();
  S.status = status({ bridge: { entries: [entry()] } });
  M.render();
  enqueue('options/start', { body: qrFlow('f1', QR1) });
  await M.startBind(entry());
  const oldPoll = enqueue('options/poll', { defer: true });
  await flushTimerMs(2000);
  check(calls.filter(function (c) { return c.key === 'options/poll'; }).length === 1, 'precondition: old poll in flight');
  enqueue('options/cancel', { body: { ok: true, cancelled: true } });
  await M.closeModal();
  enqueue('options/start', { body: qrFlow('f2', QR2) });
  await M.startBind(entry());
  check(S.flowId === 'f2' && S.flowState === 'qr', 'reopened with new flow');
  oldPoll.resolve(selectFlow({ flow_id: 'f1', options: [{ value: 'stale', label: 'STALE-OPTION' }], selected: ['stale'] }));
  await tick(40);
  check(S.flowId === 'f2' && S.flowState === 'qr', 'stale poll response ignored');
  check(S.options.length === 0 && !S.selected.has('stale'), 'stale select state not applied');
  check(hostEl.innerHTML.indexOf('STALE-OPTION') < 0 && hostEl.innerHTML.indexOf(QR2) >= 0, 'stale poll UI not rendered');
  check(TIMER_MS(2000) === 1, 'new flow keeps its own poll timer after stale response');
  // 新流程自己的 poll 仍然可用，且请求的是新 flow_id
  enqueue('options/poll', { body: qrFlow('f2', QR1) });
  await flushTimerMs(2000);
  await waitFor(function () { return calls.filter(function (c) { return c.key === 'options/poll'; }).length === 2; }, 'new-flow poll');
  check(calls.filter(function (c) { return c.key === 'options/poll'; })[1].rel === 'options/poll?flow_id=f2', 'new flow polls its own flow_id');
  check(hostEl.innerHTML.indexOf(QR1) >= 0 && S.flowId === 'f2', 'new flow QR updates after stale response');

  // ---------------- K. DOM XSS：服务端字符串必须转义 ----------------
  reset();
  S.status = status({
    ha_version: '<img src=x onerror=alert(1)>',
    min_ha_version: '<b>min</b>',
    ha_api_error: '<script>alert("ha")</script>',
    bridge: {
      version: '<i>v</i>', vendor_version: '<u>vv</u>',
      config_flow_error: '<svg onload=alert(2)>',
      update_available: true,
      restart_pending: { action: 'install', version: '<em>9</em>' },
      entries: [entry({
        title: '<img src=x onerror=alert(3)>', selected_count: 2,
        selected: [
          { entity_id: 'light.a', name: '<script>alert(4)</script>' },
          { entity_id: '" onmouseover="alert(5)', name: '<svg/onload=alert(6)>' }
        ]
      })]
    }
  });
  M.render();
  html = rootEl.innerHTML;
  ["<img src=x onerror", "<svg onload", "<svg/onload", "<script>alert", "<i>v</i>", "<u>vv</u>", "<em>9</em>", "<b>min</b>", '" onmouseover="'].forEach(function (bad) {
    check(html.indexOf(bad) < 0, 'raw server markup leaked into root HTML: ' + bad);
  });
  check(html.indexOf('&lt;img src=x onerror=alert(3)&gt;') >= 0, 'entry title escaped');
  check(html.indexOf('&lt;script&gt;alert(4)&lt;/script&gt;') >= 0, 'selected name escaped');
  check(html.indexOf('&lt;svg/onload=alert(6)&gt;') >= 0, 'second selected name escaped');
  check(html.indexOf('title="&quot; onmouseover=&quot;alert(5)"') >= 0, 'entity_id attr escaped');
  check(html.indexOf('读取 HA 状态失败：&lt;script&gt;alert(&quot;ha&quot;)&lt;/script&gt;') >= 0, 'ha_api_error escaped');
  check(html.indexOf('&lt;svg onload=alert(2)&gt;') >= 0, 'config_flow_error escaped');
  check(html.indexOf('&lt;b&gt;min&lt;/b&gt;') >= 0, 'min_ha_version escaped');

  // 选项 label / value / 保存错误 的转义
  reset();
  S.status = status({ bridge: { entries: [entry()] } });
  enqueue('options/start', { body: { ok: true, entry_id: 'e1', flow_id: 'f1', state: 'select', step_id: 'init',
    selection_key: 'deviceList',
    options: [
      { value: 'light."><img src=x onerror=alert(7)>', label: '<script>alert(8)</script>' },
      { value: 'light.ok', label: 'safe' }
    ], selected: ['light.ok'] } });
  await M.startBind(entry());
  let modalHtml = hostEl.innerHTML;
  check(modalHtml.indexOf('<script>alert(8)</script>') < 0, 'option label raw script leaked');
  check(modalHtml.indexOf('&lt;script&gt;alert(8)&lt;/script&gt;') >= 0, 'option label escaped');
  check(modalHtml.indexOf('"><img src=x onerror=alert(7)>') < 0, 'option value attr raw leaked');
  check(modalHtml.indexOf('light.&quot;&gt;&lt;img src=x onerror=alert(7)&gt;') >= 0, 'option value attr escaped');
  enqueue('options/save', { status: 400, body: { ok: false, error: '<img src=x onerror=alert(9)>', code: 'options_invalid' } });
  await M.saveBindOptions();
  check(hostEl.innerHTML.indexOf('<img src=x onerror=alert(9)>') < 0, 'save error raw leaked');
  check(hostEl.innerHTML.indexOf('&lt;img src=x onerror=alert(9)&gt;') >= 0, 'save error escaped');

  // 不安全二维码 URL：不得进入 img src
  reset();
  S.status = status({ bridge: { entries: [entry()] } });
  enqueue('options/start', { body: { ok: true, entry_id: 'e1', flow_id: 'f1', state: 'qr',
    qr_data_url: 'javascript:alert(11)', qr_available: true } });
  await M.startBind(entry());
  check(hostEl.innerHTML.indexOf('javascript:alert(11)') < 0, 'unsafe qr url rendered');
  check(hostEl.innerHTML.indexOf('<img class="vivo-qr-img"') < 0, 'no img for unsafe qr url');
  check(hostEl.innerHTML.indexOf('未能取得可用二维码') >= 0, 'missing QR guidance');
  check(hostEl.innerHTML.indexOf('data-vivo-action="retry-bind"') >= 0, 'retry QR offered when QR invalid');

  // ---------------- L. 轮询遇到 flow_expired ----------------
  reset();
  S.status = status({ bridge: { entries: [entry()] } });
  enqueue('options/start', { body: qrFlow('f1', QR1) });
  await M.startBind(entry());
  enqueue('options/poll', { status: 409, body: { ok: false, error: 'vivo 配置流程已失效，请重新发起', code: 'flow_expired' } });
  await flushTimerMs(2000);
  await waitFor(function () { return S.flowId === null; }, 'poll flow_expired');
  check(S.modal === 'bind' && S.modalBusy === false, 'poll flow_expired keeps bind modal');
  check(S.modalError.indexOf('重新获取二维码') >= 0, 'poll flow_expired guides retry');
  check(hostEl.innerHTML.indexOf('重新获取二维码') >= 0 && hostEl.innerHTML.indexOf('data-vivo-action="retry-bind"') >= 0, 'poll flow_expired retry button');
  check(TIMER_MS(2000) === 0, 'poll flow_expired stops polling');

  // ---------------- M. TIMEOUTS 常量健全性 ----------------
  check(M.TIMEOUTS.status === 60000 && M.TIMEOUTS.optionsStart === 90000 && M.TIMEOUTS.poll === 25000, 'timeouts a');
  check(M.TIMEOUTS.save === 90000 && M.TIMEOUTS.cancel === 20000 && M.TIMEOUTS.install === 60000, 'timeouts b');
  check(M.TIMEOUTS.sync === 60000 && M.TIMEOUTS.integrationAdd === 90000 && M.TIMEOUTS.enabled === 15000 && M.TIMEOUTS.restartAck === 20000, 'timeouts c');
  check(Object.keys(M.TIMEOUTS).every(function (k) { return M.TIMEOUTS[k] < 150000; }), 'all timeouts < nginx 150s');

  console.log('OK');
})().catch(function (err) {
  console.error(err && err.stack ? err.stack : String(err));
  process.exit(1);
});
