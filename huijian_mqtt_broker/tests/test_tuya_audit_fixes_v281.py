# -*- coding: utf-8 -*-
"""v2.8.1 涂鸦审计修复回归（A7/A9/A13/A14/A15/A16/A17 + flow_id 白名单）。

后端用真实 Agent + 临时目录/假 HA；日志脱敏用真实 vendored tuya_openapi 函数；
前端关键状态机用 node 抽取生产函数真跑，避免“只断言字符串存在”的假绿。
"""
from __future__ import annotations

import asyncio
import importlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import types
import urllib.error
import urllib.request
from pathlib import Path

import pytest

import tuya_cloud_agent as agent_mod


ROOT = Path(__file__).resolve().parents[1]
VENDOR = ROOT / "vendor" / "tuya_cloud_ha_bridge"
JS_PATH = ROOT / "www" / "js" / "tuya-life.js"
AGENT_PATH = ROOT / "tuya_cloud_agent.py"

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_tuya_cloud_agent import (  # noqa: E402
    _drop_tuya_entries,
    build_env,
)


# ---------------------------------------------------------------------------
# A7: 取消失败不再静默（后端）
# ---------------------------------------------------------------------------


def test_cancel_tuya_flow_404_is_treated_as_cleaned(tmp_path, monkeypatch):
    agent, ha, _config = build_env(tmp_path)

    def fake_request(method, path, payload=None, *, timeout=None):
        assert method == "DELETE"
        assert path == "/config/config_entries/flow/flow-gone"
        raise agent_mod.AgentError(
            "HA API DELETE 失败（HTTP 404）：Invalid flow specified",
            502,
            "ha_api_error",
        )

    monkeypatch.setattr(ha, "request", fake_request)
    assert agent.cancel_tuya_flow("flow-gone") == {
        "ok": True,
        "cancelled": True,
        "already_gone": True,
    }


def test_cancel_tuya_flow_real_failure_is_502(tmp_path, monkeypatch):
    agent, ha, _config = build_env(tmp_path)

    def fake_request(method, path, payload=None, *, timeout=None):
        raise agent_mod.AgentError("请求超时", 502, "ha_api_error")

    monkeypatch.setattr(ha, "request", fake_request)
    with pytest.raises(agent_mod.AgentError) as excinfo:
        agent.cancel_tuya_flow("flow-1")
    assert excinfo.value.status == 502
    assert excinfo.value.code == "flow_cancel_failed"
    assert "重试" in excinfo.value.message


def test_http_cancel_failure_is_502_not_ok(tmp_path, monkeypatch):
    """前端靠 HTTP 状态判断取消是否成功；真实失败不能再是 200+ok。"""
    agent, ha, _config = build_env(tmp_path)

    def fake_request(method, path, payload=None, *, timeout=None):
        raise agent_mod.AgentError("请求超时", 502, "ha_api_error")

    monkeypatch.setattr(ha, "request", fake_request)
    server = agent_mod.make_server(agent, "127.0.0.1", 0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        body = json.dumps({"flow_id": "flow-1"}).encode("utf-8")
        request = urllib.request.Request(
            f"http://127.0.0.1:{port}/integration/flow/cancel",
            data=body,
            method="POST",
            headers={"Content-Type": "application/json", "X-Huijian-UI": "1"},
        )
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            urllib.request.urlopen(request, timeout=5)
        assert excinfo.value.code == 502
        payload = json.loads(excinfo.value.read().decode("utf-8"))
        assert payload["ok"] is False
        assert payload["code"] == "flow_cancel_failed"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


# ---------------------------------------------------------------------------
# A8 可选加固：flow_id 白名单，挡住拼进 HA URL 的路径注入
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad",
    ["../../services/light/turn_on", "flow/../x", "flow?x=1", "flow id", "flow%2Fgone"],
)
def test_flow_id_path_injection_rejected(tmp_path, bad):
    agent, ha, _config = build_env(tmp_path)
    for call in (
        lambda: agent.cancel_tuya_flow(bad),
        lambda: agent.submit_tuya_api_key(bad, "sk-AY-test"),
        lambda: agent.confirm_tuya_bind(bad),
    ):
        with pytest.raises(agent_mod.AgentError) as excinfo:
            call()
        assert excinfo.value.status == 400
        assert excinfo.value.code == "flow_id_invalid"
    assert ha.calls == []


# ---------------------------------------------------------------------------
# A13: 已有 entry 时，只有本 flow 已不存在才允许幂等恢复
# ---------------------------------------------------------------------------


def test_confirm_existing_entry_live_flow_is_cancelled_and_errors(tmp_path):
    agent, ha, _config = build_env(tmp_path)
    ha.flows["flow-live"] = {
        "type": "form",
        "flow_id": "flow-live",
        "step_id": "bind_gateway",
    }
    with pytest.raises(agent_mod.AgentError) as excinfo:
        agent.confirm_tuya_bind("flow-live")
    assert excinfo.value.status == 409
    assert excinfo.value.code == "already_configured"
    assert "已取消" in excinfo.value.message
    assert "flow-live" not in ha.flows
    assert ("DELETE", "/config/config_entries/flow/flow-live", None) in ha.calls
    assert not [c for c in ha.calls if c[0] == "POST"]


def test_confirm_existing_entry_cancel_failure_is_502_and_keeps_flow(
    tmp_path, monkeypatch
):
    agent, ha, _config = build_env(tmp_path)
    ha.flows["flow-live"] = {"type": "form", "flow_id": "flow-live"}
    original = ha.request

    def fake_request(method, path, payload=None, *, timeout=None):
        if method == "DELETE":
            raise agent_mod.AgentError(
                "HA API DELETE 失败（HTTP 500）", 502, "ha_api_error"
            )
        return original(method, path, payload, timeout=timeout)

    monkeypatch.setattr(ha, "request", fake_request)
    with pytest.raises(agent_mod.AgentError) as excinfo:
        agent.confirm_tuya_bind("flow-live")
    assert excinfo.value.status == 502
    assert excinfo.value.code == "flow_cancel_failed"
    assert "flow-live" in ha.flows


def test_confirm_timeout_entry_written_live_flow_not_falsely_recovered(
    tmp_path, monkeypatch
):
    agent, ha, _config = build_env(tmp_path)
    monkeypatch.setattr(agent, "_require_tuya_integration_ready", lambda: None)
    rows: list[dict] = []
    monkeypatch.setattr(agent, "_bridge_entries", lambda: list(rows))

    def fake_request(method, path, payload=None, *, timeout=None):
        if method == "POST" and path == "/config/config_entries/flow/flow-timeout":
            rows.append({"entry_id": "entry-timeout", "title": "Tuya Gateway"})
            raise agent_mod.AgentError("请求超时", 502, "integration_flow_failed")
        if method == "GET" and path == "/config/config_entries/flow/flow-timeout":
            # 条目已经写出来，但本 flow 仍在 HA 里（并发/其他页签留下的活 flow）。
            return {"type": "form", "flow_id": "flow-timeout", "step_id": "bind_gateway"}
        if method == "DELETE" and path == "/config/config_entries/flow/flow-timeout":
            return {"message": "Flow aborted"}
        raise AssertionError(f"unexpected request: {method} {path}")

    monkeypatch.setattr(ha, "request", fake_request)
    with pytest.raises(agent_mod.AgentError) as excinfo:
        agent.confirm_tuya_bind("flow-timeout")
    assert excinfo.value.status == 409
    assert excinfo.value.code == "already_configured"


# ---------------------------------------------------------------------------
# A15: confirm-bind 的过期 flow 给专门 flow_expired
# ---------------------------------------------------------------------------


def test_confirm_flow_expired_404_without_entry_returns_flow_expired(
    tmp_path, monkeypatch
):
    agent, ha, config = build_env(tmp_path)
    _drop_tuya_entries(config)

    def fake_request(method, path, payload=None, *, timeout=None):
        if method == "GET" and path == "/config":
            return {"version": ha.version}
        if method == "POST" and path == "/config/config_entries/flow/flow-gone":
            raise agent_mod.AgentError(
                "HA API POST 失败（HTTP 404）：Invalid flow specified",
                502,
                "ha_api_error",
            )
        raise AssertionError(f"unexpected request: {method} {path}")

    monkeypatch.setattr(ha, "request", fake_request)
    with pytest.raises(agent_mod.AgentError) as excinfo:
        agent.confirm_tuya_bind("flow-gone")
    assert excinfo.value.status == 409
    assert excinfo.value.code == "flow_expired"
    assert "重新打开" in excinfo.value.message


# ---------------------------------------------------------------------------
# A16: 待重启 ack 在 loading 时仍可点击并有反馈（前端 Node 真跑）
# ---------------------------------------------------------------------------


def _node() -> str:
    node = os.environ.get("NODE_BIN") or shutil.which("node") or shutil.which("node.exe")
    assert node, "node 不可用"
    return node


def _extract(name: str, src: str) -> str:
    pat = re.compile(r"(?:async\s+)?function\s+" + re.escape(name) + r"\s*\(")
    hits = [m.start() for m in pat.finditer(src)]
    assert len(hits) == 1, f"{name} 出现 {len(hits)} 次"
    i = hits[0]
    j = src.index("{", i)
    depth = 0
    for k in range(j, len(src)):
        if src[k] == "{":
            depth += 1
        elif src[k] == "}":
            depth -= 1
            if depth == 0:
                return src[i:k + 1]
    raise AssertionError(f"{name} 花括号不配平")


def _run_node(script: str) -> str:
    with tempfile.TemporaryDirectory() as d:
        probe = Path(d) / "probe.js"
        probe.write_text(script, encoding="utf-8")
        result = subprocess.run(
            [_node(), str(probe)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
    assert result.returncode == 0 and "OK" in (result.stdout or ""), (
        f"node 真跑失败\nSTDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
    )
    return result.stdout


def _js() -> str:
    return JS_PATH.read_text(encoding="utf-8")


def test_ack_restart_notice_click_has_feedback_while_loading():
    fn = _extract("ackRestartNotice", _js())
    script = (
        r"""
const S = { loading: true, busy: false };
const toasts = [];
let requests = 0;
let refreshes = 0;
function render() {}
function toast(message, type) { toasts.push({ message, type }); }
function request(path, options) { requests += 1; return Promise.resolve({ ok: true }); }
function refreshAfterWrite() { refreshes += 1; return Promise.resolve(); }
"""
        + fn
        + r"""
(async () => {
  await ackRestartNotice();
  if (requests !== 1) throw new Error('loading 时点击仍应发请求: ' + requests);
  if (refreshes !== 1) throw new Error('应刷新一次: ' + refreshes);
  if (toasts.length !== 1 || toasts[0].type !== 'ok') {
    throw new Error('缺少成功反馈: ' + JSON.stringify(toasts));
  }
  if (S.busy !== false) throw new Error('busy 未复位');
  console.log('OK');
})().catch((e) => { console.error(e); process.exit(1); });
"""
    )
    _run_node(script)


# ---------------------------------------------------------------------------
# A7/A15 前端状态机：取消失败保留弹窗/flow/QR；flow_expired 清旧状态
# ---------------------------------------------------------------------------


def test_close_modal_cancel_failure_keeps_flow_and_retry_state():
    js = _js()
    script = (
        r"""
const S = {
  modal: 'add-integration', modalBusy: false, cancelling: false,
  integrationFlow: 'flow-1', integrationStep: 'bind_gateway',
  integrationApiKey: '', integrationQr: 'qr-old', integrationQrAvailable: true,
  integrationPlaceholders: { device_name: 'gw' }, modalError: null,
  installConfirm: false, syncConfirm: false, lastFocus: null,
};
let failCancel = true;
const calls = [];
function request(path, options) {
  calls.push({ path, options });
  if (failCancel) return Promise.reject(new Error('HA API timeout'));
  return Promise.resolve({ ok: true, cancelled: true, already_gone: false });
}
function renderModal() {
  calls.push({ renderModal: true, modalBusy: S.modalBusy, cancelling: S.cancelling, modal: S.modal });
}
function render() { calls.push({ render: true }); }
function toast() {}
"""
        + _extract("clearIntegrationState", js)
        + "\n"
        + _extract("closeModal", js)
        + r"""
(async () => {
  await closeModal();
  if (S.modal !== 'add-integration') throw new Error('取消失败不应关弹窗: ' + S.modal);
  if (S.integrationFlow !== 'flow-1') throw new Error('取消失败丢了 flow_id');
  if (S.integrationStep !== 'bind_gateway') throw new Error('取消失败丢了步骤');
  if (S.integrationQr !== 'qr-old' || S.integrationQrAvailable !== true) {
    throw new Error('取消失败丢了旧 QR');
  }
  if (!S.modalError || S.modalError.indexOf('取消失败') < 0 || S.modalError.indexOf('重试') < 0) {
    throw new Error('取消失败没有可重试错误: ' + S.modalError);
  }
  if (S.modalBusy !== false || S.cancelling !== false) throw new Error('取消失败后忙态未复位');
  if (!calls.some((c) => c.renderModal && c.modalBusy && c.cancelling)) {
    throw new Error('取消期间没有显示“正在取消”忙态');
  }
  if (!calls.some((c) => c.path === 'integration/flow/cancel'
      && c.options.body.flow_id === 'flow-1')) {
    throw new Error('取消请求没带原 flow_id');
  }

  failCancel = false;
  await closeModal();
  if (S.modal !== null) throw new Error('取消成功后弹窗未关闭');
  if (S.integrationFlow !== '' || S.integrationQr !== '' || S.integrationQrAvailable !== false) {
    throw new Error('取消成功后旧状态未清理');
  }
  if (S.modalError !== null) throw new Error('取消成功后错误未清理');
  console.log('OK');
})().catch((e) => { console.error(e); process.exit(1); });
"""
    )
    _run_node(script)


def test_close_modal_without_flow_closes_without_calling_cancel():
    js = _js()
    script = (
        r"""
const S = {
  modal: 'install', modalBusy: false, cancelling: false,
  integrationFlow: '', integrationStep: '', integrationApiKey: '',
  integrationQr: '', integrationQrAvailable: false, integrationPlaceholders: null,
  modalError: 'x', installConfirm: true, syncConfirm: true, lastFocus: null,
};
let requests = 0;
function request() { requests += 1; return Promise.resolve({ ok: true }); }
function renderModal() {}
function render() {}
"""
        + _extract("clearIntegrationState", js)
        + "\n"
        + _extract("closeModal", js)
        + r"""
(async () => {
  await closeModal();
  if (requests !== 0) throw new Error('没有 flow 时不应发 cancel 请求');
  if (S.modal !== null) throw new Error('关闭失败');
  if (S.installConfirm !== false || S.syncConfirm !== false) throw new Error('确认框状态未清');
  if (S.modalError !== null) throw new Error('modalError 未清');
  console.log('OK');
})().catch((e) => { console.error(e); process.exit(1); });
"""
    )
    _run_node(script)


def test_confirm_flow_expired_clears_old_flow_and_qr():
    js = _js()
    script = (
        r"""
const S = {
  modal: 'add-integration', modalBusy: false, cancelling: false,
  integrationFlow: 'flow-old', integrationStep: 'bind_gateway',
  integrationApiKey: '', integrationQr: 'qr-old', integrationQrAvailable: true,
  integrationPlaceholders: { device_name: 'gw' }, modalError: null,
};
let error = null;
function request() { return Promise.reject(error); }
function renderModal() {}
function render() {}
function toast() {}
function refreshAfterWrite() { return Promise.resolve(); }
"""
        + _extract("clearIntegrationState", js)
        + "\n"
        + _extract("handleFlowExpired", js)
        + "\n"
        + _extract("confirmTuyaBind", js)
        + r"""
(async () => {
  error = Object.assign(new Error('涂鸦配置流程已失效，请重新打开「一键添加」'), { code: 'flow_expired' });
  await confirmTuyaBind();
  if (S.integrationFlow !== '') throw new Error('flow_expired 后 flow_id 未清');
  if (S.integrationStep !== '' || S.integrationQr !== '' || S.integrationQrAvailable !== false) {
    throw new Error('flow_expired 后旧步骤/QR 未清');
  }
  if (!S.modalError || S.modalError.indexOf('旧二维码') < 0 || S.modalError.indexOf('重试') < 0) {
    throw new Error('flow_expired 提示不可操作: ' + S.modalError);
  }
  if (S.modal !== 'add-integration' || S.modalBusy !== false) {
    throw new Error('flow_expired 后弹窗/忙态异常');
  }
  console.log('OK');
})().catch((e) => { console.error(e); process.exit(1); });
"""
    )
    _run_node(script)


def test_confirm_ordinary_error_keeps_flow_for_retry():
    js = _js()
    script = (
        r"""
const S = {
  modal: 'add-integration', modalBusy: false, cancelling: false,
  integrationFlow: 'flow-old', integrationStep: 'bind_gateway',
  integrationApiKey: '', integrationQr: 'qr-old', integrationQrAvailable: true,
  integrationPlaceholders: { device_name: 'gw' }, modalError: null,
};
function request() { return Promise.reject(new Error('请求超时，请稍后再试')); }
function renderModal() {}
function render() {}
function toast() {}
function refreshAfterWrite() { return Promise.resolve(); }
"""
        + _extract("clearIntegrationState", js)
        + "\n"
        + _extract("handleFlowExpired", js)
        + "\n"
        + _extract("confirmTuyaBind", js)
        + r"""
(async () => {
  await confirmTuyaBind();
  if (S.integrationFlow !== 'flow-old' || S.integrationQr !== 'qr-old') {
    throw new Error('普通失败不应清 flow/QR（否则无法重试）');
  }
  if (S.modal !== 'add-integration' || S.modalBusy !== false) throw new Error('弹窗状态异常');
  if (S.modalError !== '请求超时，请稍后再试') throw new Error('错误信息丢失: ' + S.modalError);
  console.log('OK');
})().catch((e) => { console.error(e); process.exit(1); });
"""
    )
    _run_node(script)


def test_submit_api_key_flow_expired_clears_key_and_flow():
    js = _js()
    script = (
        r"""
const S = {
  modal: 'add-integration', modalBusy: false, cancelling: false,
  integrationFlow: 'flow-old', integrationStep: 'api_key',
  integrationApiKey: 'sk-AY-secret', integrationQr: '', integrationQrAvailable: false,
  integrationPlaceholders: null, modalError: null,
};
function request() {
  return Promise.reject(Object.assign(
    new Error('涂鸦配置流程已失效，请重新打开「一键添加」'), { code: 'flow_expired' }));
}
function renderModal() {}
function render() {}
function toast() {}
"""
        + _extract("clearIntegrationState", js)
        + "\n"
        + _extract("handleFlowExpired", js)
        + "\n"
        + _extract("submitTuyaApiKey", js)
        + r"""
(async () => {
  await submitTuyaApiKey();
  if (S.integrationFlow !== '' || S.integrationApiKey !== '') {
    throw new Error('flow_expired 后 flow/api key 未清');
  }
  if (!S.modalError || S.modalError.indexOf('重试') < 0) throw new Error('缺少重开提示');
  if (S.modalBusy !== false) throw new Error('忙态未复位');
  console.log('OK');
})().catch((e) => { console.error(e); process.exit(1); });
"""
    )
    _run_node(script)


# ---------------------------------------------------------------------------
# A17: manifest 必须 domain + 非空 version；坏 manifest 走修复安装
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"domain": "tuya_cloud_ha_bridge"},
        {"version": "1.1.2"},
        {"domain": "someone_else", "version": "1.1.2"},
        {"domain": "tuya_cloud_ha_bridge", "version": ""},
        {"domain": "tuya_cloud_ha_bridge", "version": None},
        [],
    ],
)
def test_invalid_manifest_counts_as_not_installed_and_gives_repair_path(tmp_path, payload):
    agent, _ha, config = build_env(tmp_path)
    target = config / "custom_components" / "tuya_cloud_ha_bridge"
    (target / "manifest.json").write_text(json.dumps(payload), encoding="utf-8")
    assert agent._manifest(target) is None
    bridge = agent.status()["bridge"]
    assert bridge["installed"] is False
    assert bridge["version"] is None

    vendor = tmp_path / "vendor"
    vendor.mkdir()
    (vendor / "manifest.json").write_text(
        json.dumps({"domain": "tuya_cloud_ha_bridge", "version": "1.1.2"}),
        encoding="utf-8",
    )
    (vendor / "hello.py").write_text("# fresh\n", encoding="utf-8")
    agent.vendor_dir = vendor

    result = agent.install_bridge(True)
    assert result["ok"] is True
    assert result["repaired_invalid"] is True
    assert result["backup"]
    assert agent._manifest(target)["version"] == "1.1.2"
    assert (target / "hello.py").read_text(encoding="utf-8") == "# fresh\n"


def test_valid_manifest_still_reports_installed(tmp_path):
    agent, _ha, _config = build_env(tmp_path)
    bridge = agent.status()["bridge"]
    assert bridge["installed"] is True
    assert bridge["version"] == "1.1.2"


# ---------------------------------------------------------------------------
# A9: vendored OpenAPI DEBUG 日志不输出 deviceSecret / shortUrl / 原始响应
# ---------------------------------------------------------------------------


def _load_vendored_tuya_openapi():
    helpers = sys.modules.get("homeassistant.helpers")
    if helpers is None:
        helpers = types.ModuleType("homeassistant.helpers")
        helpers.__path__ = []
        sys.modules["homeassistant.helpers"] = helpers
    if "homeassistant.helpers.aiohttp_client" not in sys.modules:
        aio = types.ModuleType("homeassistant.helpers.aiohttp_client")
        aio.async_get_clientsession = lambda hass: None
        sys.modules["homeassistant.helpers.aiohttp_client"] = aio
        helpers.aiohttp_client = aio
    pkg_name = "_tuya_vendor_v281"
    if pkg_name not in sys.modules:
        pkg = types.ModuleType(pkg_name)
        pkg.__path__ = [str(VENDOR)]
        sys.modules[pkg_name] = pkg
    return importlib.import_module(pkg_name + ".tuya_openapi")


class _FakeResponse:
    def __init__(self, body):
        self._body = body

    def raise_for_status(self):
        return None

    async def json(self):
        return self._body


class _FakeSession:
    def __init__(self, body):
        self._body = body

    async def post(self, *args, **kwargs):
        return _FakeResponse(self._body)

    async def delete(self, *args, **kwargs):
        return _FakeResponse(self._body)

    async def get(self, *args, **kwargs):
        return _FakeResponse(self._body)


def test_vendored_openapi_debug_log_redacts_secrets(tmp_path):
    mod = _load_vendored_tuya_openapi()
    session = _FakeSession({})
    mod.async_get_clientsession = lambda hass: session

    # create: deviceSecret / shortUrl / 其它响应值都不能进日志
    session._body = {
        "success": True,
        "result": {
            "productId": "pid-value-123",
            "deviceId": "did-value-456",
            "deviceName": "name-value-789",
            "deviceSecret": "DEVICE_SECRET_VALUE_XYZ",
            "shortUrl": "https://bind/URL_SECRET_VALUE_XYZ",
        },
    }
    # 用 logging.Handler 子类按真实 LOGGER 收集（DEBUG 全开）。
    messages: list[str] = []

    class _Collect(logging.Handler):
        def emit(self, record):
            messages.append(record.getMessage())

    collector = _Collect()
    logger = logging.getLogger(mod.LOGGER.name)
    old_level = logger.level
    logger.setLevel(logging.DEBUG)
    logger.addHandler(collector)
    try:
        result = asyncio.run(mod.async_create_ha_gateway(object(), "sk-AY-test"))
        assert result.device_secret == "DEVICE_SECRET_VALUE_XYZ"
        assert result.short_url == "https://bind/URL_SECRET_VALUE_XYZ"
        joined = "\n".join(messages)
        for secret in (
            "DEVICE_SECRET_VALUE_XYZ",
            "URL_SECRET_VALUE_XYZ",
            "pid-value-123",
            "did-value-456",
            "name-value-789",
        ):
            assert secret not in joined, f"DEBUG 日志泄露响应值: {secret}\n{joined}"
        # 允许字段名（排障需要），但不能是原始 body
        assert "deviceSecret" in joined and "shortUrl" in joined

        messages.clear()
        session._body = {
            "success": True,
            "result": {"secret": "DELETE_SECRET_VALUE_XYZ"},
            "errorMsg": "ERR_MSG_SECRET_VALUE_DELETE",
        }
        assert asyncio.run(mod.async_delete_ha_gateway(object(), "sk-AY-test", "gw-1")) is True
        joined = "\n".join(messages)
        assert "DELETE_SECRET_VALUE_XYZ" not in joined
        assert "ERR_MSG_SECRET_VALUE_DELETE" not in joined

        messages.clear()
        session._body = {
            "success": True,
            "result": {"limitCount": 10, "secret": "LIMIT_SECRET_VALUE_XYZ"},
            "errorMsg": "ERR_MSG_SECRET_VALUE_LIMIT",
        }
        assert asyncio.run(mod.async_get_sub_device_limit(object(), "sk-AY-test")) == 10
        joined = "\n".join(messages)
        assert "LIMIT_SECRET_VALUE_XYZ" not in joined
        assert "ERR_MSG_SECRET_VALUE_LIMIT" not in joined

        messages.clear()
        session._body = {
            "success": False,
            "errorCode": "E_SECRET",
            "errorMsg": "ERR_MSG_SECRET_VALUE_ERROR",
            "result": {"deviceSecret": "FAIL_SECRET_VALUE_XYZ"},
        }
        with pytest.raises(mod.TuyaOpenApiError):
            asyncio.run(mod.async_create_ha_gateway(object(), "sk-AY-test"))
        joined = "\n".join(messages)
        assert "ERR_MSG_SECRET_VALUE_ERROR" not in joined
        assert "FAIL_SECRET_VALUE_XYZ" not in joined
        assert "errorCode=E_SECRET" in joined
    finally:
        logger.removeHandler(collector)
        logger.setLevel(old_level)


# ---------------------------------------------------------------------------
# A14: 前端超时必须覆盖后端串行最坏耗时，并低于 nginx 150s
# ---------------------------------------------------------------------------


def _front_timeout(js: str, marker: str) -> int:
    idx = js.find(marker)
    assert idx >= 0, f"未找到前端请求: {marker}"
    match = re.search(r"timeout:\s*(\d+)", js[idx:idx + 600])
    assert match, f"未找到 timeout: {marker}"
    return int(match.group(1))


def test_frontend_timeout_budgets_match_backend_worst_case():
    js = _js()
    # 后端单请求上限（秒）与最坏串行链（见 tuya_cloud_agent.py）：
    #   status: /states 15 + /config 10 + flow_handlers 15 = 40
    #   openers: /states 15 + /config 10 = 25
    #   start: /config 10 + flow_handlers 15 + 旧 flow GET 15 + 清理 DELETE 10
    #          + POST flow 30 = 80（2026-12-28 修复起会校验/恢复持久化活动 flow）
    #   submit-api-key: /config 10 + GET flow 15 + POST 90 = 115
    #   confirm-bind: /config 10 + POST 90 + GET flow 10 + DELETE 10 = 120（+4s 轮询仅另一分支）
    #   cancel: DELETE 10
    budget_ms = {
        "request('status'": 40_000,
        "request('openers'": 25_000,
        "request('integration/flow/start'": 80_000,
        "request('integration/flow/submit-api-key'": 115_000,
        "request('integration/flow/confirm-bind'": 120_000,
        "request('integration/flow/cancel'": 10_000,
    }
    for marker, backend_worst in budget_ms.items():
        front = _front_timeout(js, marker)
        assert front >= backend_worst + 5_000, (
            f"{marker}: 前端 {front}ms 没有给后端最坏 {backend_worst}ms 留 5s 余量"
        )
        assert front < 150_000, f"{marker}: 前端 {front}ms 必须 < nginx 150s"
    # 关键改动值（防止以后误改回去）
    assert _front_timeout(js, "request('integration/flow/start'") == 100_000
    assert _front_timeout(js, "request('integration/flow/submit-api-key'") == 130_000
    assert _front_timeout(js, "request('integration/flow/confirm-bind'") == 135_000
    assert _front_timeout(js, "request('integration/flow/cancel'") == 20_000
    for src in (AGENT_PATH.read_text(encoding="utf-8"),):
        assert "timeout=90" in src and "timeout=30" in src and "timeout=15" in src
