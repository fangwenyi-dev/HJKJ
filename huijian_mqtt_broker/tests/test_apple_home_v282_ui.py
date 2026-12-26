# -*- coding: utf-8 -*-
"""v2.8.2：Apple Home 前端的真实 Node VM 行为测试（不再只抽函数/断言字符串）。

脚本把真实 apple-home.js 放进 Node vm 执行（仅追加一个测试用导出钩子），
用最小 DOM/fetch 替身驱动 refresh/refreshPairing/submitOptions 的真实 Promise
时序，覆盖旧 /status 反向关弹窗、pairing_error、entry 消失、过期 flow、预算。
"""
from __future__ import annotations

import re
from pathlib import Path

import test_apple_home_fixes_v273 as fx

ROOT = Path(__file__).resolve().parents[1]
JS_PATH = ROOT / "www" / "js" / "apple-home.js"


def _vm_script() -> str:
    js_path = str(JS_PATH).replace("\\", "\\\\")
    return r"""
const fs = require('fs');
const vm = require('vm');
const jsPath = '__JS_PATH__';
const source = fs.readFileSync(jsPath, 'utf8');
const needle = 'window.AppleHome = { init: init, refresh: refresh };';
if (source.indexOf(needle) < 0) throw new Error('export anchor missing');
const replacement = [
  'window.AppleHome = { init: init, refresh: refresh, __test: {',
  '  S: S, refresh: refresh, refreshOnce: refreshOnce,',
  '  refreshPairing: refreshPairing, submitOptions: submitOptions,',
  '  renderModal: renderModal, bridgesCardHtml: bridgesCardHtml,',
  '  resetRefresh: function () { _refreshPromise = null; }',
  '} };'
].join('\n');
const instrumented = source.replace(needle, replacement);

const toasts = [];
let statusQueue = [];
let deferredResolve = null;
let optionsNext = null;
const NEW_PAIRING = { pin: '123-45-678', qr_data_url: 'data:image/svg+xml;base64,NEW', qr_available: true };

function response(status, body) {
  return { ok: status >= 200 && status < 300, status: status, json: function () { return Promise.resolve(body); } };
}
function fetchStub(url, init) {
  const path = String(url);
  if (path.endsWith('status')) {
    if (statusQueue.length) {
      const item = statusQueue.shift();
      if (item.defer) {
        return new Promise(function (resolve) {
          item.resolve = function (body) { resolve(response(200, body)); };
          deferredResolve = item.resolve;
        });
      }
      return Promise.resolve(response(item.status || 200, item.body));
    }
    return Promise.resolve(response(200, { ok: true, ha_version_ok: false, entries: [] }));
  }
  if (path.endsWith('openers')) return Promise.resolve(response(200, { ok: true, items: [], total: 0 }));
  if (path.endsWith('integration/pairing/refresh')) {
    return Promise.resolve(response(200, { ok: true, pairing: NEW_PAIRING }));
  }
  if (path.endsWith('options/flow/advance')) {
    const next = optionsNext || { status: 200, body: { ok: true, done: true } };
    optionsNext = null;
    return Promise.resolve(response(next.status, next.body));
  }
  return Promise.resolve(response(200, { ok: true }));
}
const host = {
  hidden: true, innerHTML: '', scrollTop: 0,
  querySelector: function () { return null; },
  querySelectorAll: function () { return []; },
  addEventListener: function () {},
  classList: { add: function () {}, remove: function () {} }
};
const documentStub = {
  readyState: 'loading',
  body: { classList: { add: function () {}, remove: function () {}, contains: function () { return false; } }, appendChild: function () {} },
  activeElement: null,
  getElementById: function (id) { return id === 'apModalRoot' ? host : null; },
  createElement: function () { return { style: {}, addEventListener: function () {}, setAttribute: function () {}, appendChild: function () {}, classList: { add: function () {}, remove: function () {} } }; },
  addEventListener: function () {},
  querySelectorAll: function () { return []; }
};
const windowStub = { location: { pathname: '/local/', origin: 'http://ha.local' }, open: function () {} };
const sandbox = {
  window: windowStub, document: documentStub, console: console,
  setTimeout: setTimeout, clearTimeout: clearTimeout, AbortController: AbortController,
  fetch: fetchStub, showToast: function (message, type) { toasts.push({ message: message, type: type }); }
};
vm.createContext(sandbox);
vm.runInContext(instrumented, sandbox, { filename: 'apple-home.js' });
const A = windowStub.AppleHome.__test;
const S = A.S;

function resetState(overrides) {
  Object.assign(S, {
    status: null, loading: false, error: null, busy: false, modal: null, modalBusy: false,
    modalError: null, flowId: null, pairing: null, pairingEntry: null, pairingError: null,
    optionEntryId: null, optionFlowId: null, optionStepId: '', optionFields: [],
    optionValues: {}, optionRemovedTriggers: [], optionRemovedAggregates: [],
    renameEntryId: null, renameValue: '', dangerAction: null, dangerEntry: null, openers: null
  });
  if (overrides) Object.assign(S, overrides);
  A.resetRefresh();
  toasts.length = 0;
  statusQueue = [];
  deferredResolve = null;
  optionsNext = null;
  host.innerHTML = '';
}
function tick(ms) { return new Promise(function (resolve) { setTimeout(resolve, ms || 0); }); }
function check(cond, msg) { if (!cond) throw new Error(msg); }

(async function main() {
  // 1) 写前已启动的旧 /status 不得反向关闭 refreshPairing 刚打开的新弹窗。
  resetState();
  statusQueue.push({ defer: true });
  statusQueue.push({ body: { ok: true, ha_version_ok: false, entries: [
    { entry_id: 'entry', pairing: NEW_PAIRING, pairing_error: null }
  ] } });
  const first = A.refresh();
  await tick(10);
  check(first, 'refresh did not start');
  await tick(10);
  if (!deferredResolve) throw new Error('deferred /status was not captured');
  const rp = A.refreshPairing('entry', false);
  await tick(20);
  check(S.modal === 'pairing', 'precondition: refreshPairing should open pairing modal');
  // 旧快照：entry 还在，但没有 pairing、没有 pairing_error（写前状态）。
  deferredResolve({ ok: true, ha_version_ok: false, entries: [
    { entry_id: 'entry', pairing: null, pairing_error: null }
  ] });
  deferredResolve = null;
  await first;
  await rp;
  await tick(30);
  check(S.modal === 'pairing', 'stale /status closed the new pairing modal (modal=' + S.modal + ')');
  check(S.pairing && S.pairing.pin === '123-45-678', 'new pairing was cleared by stale /status');

  // 2) pairing_error ≠ 无通知：保留旧 PIN/QR，弹窗内显示错误。
  resetState({ modal: 'pairing', pairing: { pin: 'old-pin', qr_data_url: 'data:old' }, pairingEntry: { entry_id: 'entry', name: 'Bridge' } });
  statusQueue.push({ body: { ok: true, ha_version_ok: false, entries: [
    { entry_id: 'entry', pairing: null, pairing_error: '读取 HA 配对通知失败：无法连接 HA WebSocket' }
  ] } });
  await A.refresh();
  check(S.modal === 'pairing', 'pairing_error closed the pairing modal');
  check(S.pairing && S.pairing.pin === 'old-pin', 'pairing_error cleared the still-valid PIN/QR');
  check(S.pairingError && S.pairingError.indexOf('配对通知') >= 0, 'pairingError not set');
  check(host.innerHTML.indexOf('读取配对通知失败') >= 0, 'pairing modal did not render pairing_error');

  // 3) entry 已不存在：合理关闭并提示，不留下僵尸弹窗。
  resetState({ modal: 'pairing', pairing: { pin: 'old-pin' }, pairingEntry: { entry_id: 'gone' } });
  statusQueue.push({ body: { ok: true, ha_version_ok: false, entries: [] } });
  await A.refresh();
  check(S.modal === null && S.pairing === null, 'missing entry did not close pairing modal');
  check(toasts.some(function (t) { return t.message.indexOf('已不存在') >= 0; }), 'missing entry toast missing');

  // 4) 真没有通知（无 pairing_error）：沿用原有关闭语义。
  resetState({ modal: 'pairing', pairing: { pin: 'old-pin' }, pairingEntry: { entry_id: 'entry' } });
  statusQueue.push({ body: { ok: true, ha_version_ok: false, entries: [
    { entry_id: 'entry', pairing: null, pairing_error: null }
  ] } });
  await A.refresh();
  check(S.modal === null && S.pairing === null, 'genuine no-notification did not close modal');
  check(toasts.some(function (t) { return t.message.indexOf('没有可用的配对通知') >= 0; }), 'no-notification toast missing');

  // 5) 选项 flow 过期（专用 code）：清死 flowId，提示重新打开。
  resetState({
    modal: 'options', optionEntryId: 'entry', optionFlowId: 'dead-flow', optionStepId: 'include',
    optionFields: [{ name: 'entities', type: 'entity', multiple: true, options: [{ value: 'cover.a', label: 'cover.a' }], default: [] }],
    optionValues: { entities: [] },
    status: { entries: [{ entry_id: 'entry', pairing: null, pairing_error: null }] }
  });
  optionsNext = { status: 404, body: { ok: false, error: 'HomeKit 选项编辑流程已过期或不存在', code: 'options_flow_expired' } };
  await A.submitOptions();
  check(S.optionFlowId === null, 'expired options flow id was not cleared');
  check(S.modal === 'options', 'expired options flow should stay on the options modal with retry guidance');
  check(S.modalError && S.modalError.indexOf('重新打开') >= 0, 'expired flow error does not tell user to reopen');
  check(host.innerHTML.indexOf('重新打开') >= 0, 'modal did not render expired-flow guidance');

  // 6) 普通校验错误（flow 仍活）：保留 flowId/输入，原位重试。
  resetState({
    modal: 'options', optionEntryId: 'entry', optionFlowId: 'live-flow', optionStepId: 'include',
    optionFields: [{ name: 'entities', type: 'entity', multiple: true, options: [{ value: 'cover.a', label: 'cover.a' }], default: [] }],
    optionValues: { entities: [] },
    status: { entries: [{ entry_id: 'entry', pairing: null, pairing_error: null }] }
  });
  optionsNext = { status: 400, body: { ok: false, error: 'HomeKit 选项校验失败：bad entities', code: 'options_flow_invalid' } };
  await A.submitOptions();
  check(S.optionFlowId === 'live-flow', 'validation error wrongly cleared a still-live option flow');
  check(S.modalError && S.modalError.indexOf('校验失败') >= 0, 'validation error message missing');

  // 7) A1 降级态 UI：filter 未同步时不得误报“未包含 cover”/诱导新建重复桥。
  resetState({
    status: { entries: [{
      entry_id: 'entry', title: 'Bridge:21064', name: 'Bridge', state: 'loaded',
      filter_synced: false, covers_included: null, effective_domains: [],
      include_domains: [], include_entities: [], exclude_entities: [],
      homekit_mode: '', source: 'user', yaml_managed: false, pairing: null, pairing_error: null
    }] }
  });
  const html = A.bridgesCardHtml();
  check(html.indexOf('配置同步中') >= 0, 'filter_synced=false not shown as syncing');
  check(html.indexOf('未包含 cover') < 0, 'filter_synced=false still shows 未包含 cover');
  check(html.indexOf('新建仅含 cover 的 Bridge') < 0, 'filter_synced=false still triggers duplicate-bridge CTA');

  console.log('OK');
})().catch(function (err) { console.error(err && err.stack ? err.stack : String(err)); process.exit(1); });
""".replace("__JS_PATH__", js_path)


def test_apple_home_refresh_and_pairing_modal_real_vm_behavior():
    fx._run_node(_vm_script(), "apple-home-vm")


def test_apple_home_frontend_timeouts_cover_backend_budget_and_stay_under_nginx():
    js = JS_PATH.read_text(encoding="utf-8")
    timeouts = [int(value) for value in re.findall(r"timeout:\s*(\d+)", js)]
    assert timeouts, "no request timeouts found"
    assert max(timeouts) <= 180000, "frontend timeout exceeds nginx proxy_read_timeout 180s"

    # 关键入口必须覆盖后端合法最坏耗时（见 apple_home_agent.py 各请求 timeout 与
    # _wait_for_pairing/_prune_invalid_trigger_defaults 的预算），且低于 nginx 180s。
    expected_min = {
        "status": 150000,
        "integration/flow/start": 70000,
        "integration/create": 160000,
        "integration/pairing/refresh": 145000,
        "options/flow/start": 90000,
        "options/flow/advance": 140000,
        "integration/rename": 75000,
        "integration/unpair": 145000,
        "integration/delete": 90000,
    }
    for endpoint, minimum in expected_min.items():
        pattern = re.compile(
            re.escape("request('" + endpoint + "'") + r"[\s\S]{0,400}?timeout:\s*(\d+)"
        )
        match = pattern.search(js)
        assert match, f"no timeout found for {endpoint}"
        value = int(match.group(1))
        assert value >= minimum, f"{endpoint} timeout {value}ms below backend budget {minimum}ms"
        assert value < 180000, f"{endpoint} timeout {value}ms must stay below nginx 180s"

    nginx = (ROOT / "run.sh").read_text(encoding="utf-8")
    assert "proxy_read_timeout 180s;" in nginx
