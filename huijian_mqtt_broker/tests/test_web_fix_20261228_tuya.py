# -*- coding: utf-8 -*-
"""2026-12-28 Web 审计修复回归：涂鸦页 P2-1 / P2-5 / P2-6。

- 后端：真实 TuyaCloudAgent + 临时 data_dir + 假 HA flow（不碰真实 HA/涂鸦云）。
- 前端：用 node 抽取生产函数真跑，验证 2xx 非 JSON / 缺失字段不再伪装成功、
  刷新后恢复 bind_gateway 步骤的二维码与提示。
- 涂鸦桥：抽取 vendored ``__init__.py`` 的可用性函数，验证慧尖失联的
  unknown(+position_stale) 被判离线并 logout，而普通 idle unknown 不误判。
"""
from __future__ import annotations

import ast
import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import types
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

import tuya_cloud_agent as agent_mod


ROOT = Path(__file__).resolve().parents[1]
JS_PATH = ROOT / "www" / "js" / "tuya-life.js"
VENDOR_INIT = ROOT / "vendor" / "tuya_cloud_ha_bridge" / "__init__.py"
BRIDGE_DOMAIN = "tuya_cloud_ha_bridge"
SECRET_API_KEY = "sk-AY-super-secret-api-key-20261228"

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_tuya_cloud_agent import _drop_tuya_entries, build_env  # noqa: E402


# ---------------------------------------------------------------------------
# 假 HA：在 test_tuya_cloud_agent.FakeHA 上补 config flow 创建/推进/绑定
# ---------------------------------------------------------------------------


def _bind_form(flow_id: str) -> dict:
    return {
        "type": "form",
        "flow_id": flow_id,
        "handler": BRIDGE_DOMAIN,
        "step_id": "bind_gateway",
        "errors": {},
        "data_schema": [
            {
                "type": "qr_code",
                "name": "qr_code",
                "optional": True,
                "selector": {
                    "qr_code": {"data": f"https://tuya.example/bind/{flow_id}"}
                },
            }
        ],
        "description_placeholders": {
            "device_id": f"gw-{flow_id}",
            "device_name": "慧尖虚拟网关",
        },
    }


class FlowHA:
    """可控的 HA config flow 替身（与 build_env 的 FakeHA 共用 ha.flows）。"""

    def __init__(self, agent, ha, config: Path):
        self.agent = agent
        self.ha = ha
        self.entries_path = config / ".storage" / "core.config_entries"
        self.original = ha.request
        self.lock = threading.Lock()
        self.flow_seq = 0
        self.created_flows: list[str] = []
        self.deleted_flows: list[str] = []
        self.confirm_posts = 0
        self.fail_delete = False
        self.create_delay = 0.0
        self.confirm_delay = 0.0
        ha.request = self.request

    def add_entry(self, entry_id: str = "entry-created") -> None:
        data = json.loads(self.entries_path.read_text(encoding="utf-8"))
        entries = data["data"]["entries"]
        if not any(entry.get("entry_id") == entry_id for entry in entries):
            entries.append(
                {
                    "entry_id": entry_id,
                    "domain": BRIDGE_DOMAIN,
                    "title": "慧尖虚拟网关",
                    "data": {
                        "device_name": "慧尖虚拟网关",
                        "product_id": "p-fake",
                        "device_id": "d-fake",
                    },
                    "disabled_by": None,
                }
            )
        self.entries_path.write_text(json.dumps(data), encoding="utf-8")

    def request(self, method: str, path: str, payload=None, *, timeout=None):
        if method == "GET" and path == "/config":
            return {"version": self.ha.version}
        if method == "GET" and path == "/config/config_entries/flow_handlers":
            return [BRIDGE_DOMAIN]
        if method == "POST" and path == "/config/config_entries/flow":
            if self.create_delay:
                time.sleep(self.create_delay)
            with self.lock:
                self.flow_seq += 1
                flow_id = f"flow-{self.flow_seq}"
                self.created_flows.append(flow_id)
                flow = {
                    "type": "form",
                    "flow_id": flow_id,
                    "handler": BRIDGE_DOMAIN,
                    "step_id": "user",
                    "errors": {},
                    "data_schema": [
                        {"type": "string", "name": "api_key", "required": True}
                    ],
                    "description_placeholders": {"guide_url": "https://tuya.ai"},
                }
                self.ha.flows[flow_id] = flow
            return flow
        if method == "POST" and path.startswith("/config/config_entries/flow/"):
            flow_id = path.rsplit("/", 1)[-1]
            if payload and "api_key" in payload:
                with self.lock:
                    if flow_id not in self.ha.flows:
                        raise agent_mod.AgentError(
                            f"HA API POST {path} 失败（HTTP 404）：Invalid flow specified",
                            502,
                            "ha_api_error",
                        )
                    flow = _bind_form(flow_id)
                    self.ha.flows[flow_id] = flow
                return flow
            if self.confirm_delay:
                time.sleep(self.confirm_delay)
            with self.lock:
                self.confirm_posts += 1
                self.add_entry(f"entry-{flow_id}")
                self.ha.flows.pop(flow_id, None)
            return {"type": "create_entry", "title": "慧尖虚拟网关", "data": {}}
        if method == "DELETE" and path.startswith("/config/config_entries/flow/"):
            if self.fail_delete:
                raise agent_mod.AgentError(
                    "HA API DELETE 失败（HTTP 500）", 502, "ha_api_error"
                )
            self.deleted_flows.append(path.rsplit("/", 1)[-1])
            return self.original(method, path, payload, timeout=timeout)
        return self.original(method, path, payload, timeout=timeout)


def _env(tmp_path: Path, *, drop_entries: bool = True):
    agent, ha, config = build_env(tmp_path, data_dir=tmp_path / "data")
    if drop_entries:
        _drop_tuya_entries(config)
    return agent, ha, config, FlowHA(agent, ha, config)


def _age_active_flow(agent, seconds: int) -> None:
    record = json.loads(agent.active_flow_path.read_text(encoding="utf-8"))
    record["created_at"] = time.time() - seconds
    agent.active_flow_path.write_text(json.dumps(record), encoding="utf-8")


def _read_active_flow(agent) -> dict:
    return json.loads(agent.active_flow_path.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# P2-5：活动 flow 持久化 / 恢复 / 单飞 / TTL
# ---------------------------------------------------------------------------


def test_start_persists_flow_and_reuses_after_refresh_and_agent_restart(tmp_path):
    agent, ha, config, flow_ha = _env(tmp_path)

    first = agent.start_tuya_integration()
    assert first["flow_id"] == "flow-1"
    assert first["step"] == "api_key"
    assert not first.get("resumed")
    record = _read_active_flow(agent)
    assert record["entry"] == BRIDGE_DOMAIN
    assert record["flow_id"] == "flow-1"
    assert record["step"] == "user"
    assert isinstance(record["created_at"], float)
    assert record["ttl_seconds"] == agent_mod.ACTIVE_FLOW_TTL_SECONDS

    # 同一浏览器刷新后再次点「一键添加」：复用旧 flow，不创建第二个。
    refreshed = agent.start_tuya_integration()
    assert refreshed["flow_id"] == "flow-1"
    assert refreshed["step"] == "api_key"
    assert refreshed["resumed"] is True
    assert refreshed["placeholders"]["guide_url"] == "https://tuya.ai"
    assert flow_ha.created_flows == ["flow-1"]
    assert list(ha.flows) == ["flow-1"]

    # 助手进程崩溃/重启（模块重建 agent，同一 data_dir + 同一 HA）也能恢复。
    restarted = agent_mod.TuyaCloudAgent(
        config, ha=ha, vendor_dir=None, data_dir=tmp_path / "data"
    )
    resumed = restarted.start_tuya_integration()
    assert resumed["flow_id"] == "flow-1"
    assert resumed["resumed"] is True
    assert flow_ha.created_flows == ["flow-1"]
    assert len(ha.flows) == 1


def test_start_reuses_bind_step_with_qr_and_placeholders_and_no_secret_on_disk(
    tmp_path,
):
    agent, ha, config, flow_ha = _env(tmp_path)
    first = agent.start_tuya_integration()
    bound = agent.submit_tuya_api_key(first["flow_id"], SECRET_API_KEY)
    assert bound["step"] == "bind_gateway"
    assert bound["qr_available"] is True
    assert _read_active_flow(agent)["step"] == "bind_gateway"

    # 页面刷新/助手重启后点「一键添加」应直接回到扫码步骤并带回同一二维码。
    restarted = agent_mod.TuyaCloudAgent(
        config, ha=ha, vendor_dir=None, data_dir=tmp_path / "data"
    )
    resumed = restarted.start_tuya_integration()
    assert resumed["flow_id"] == first["flow_id"]
    assert resumed["step"] == "bind_gateway"
    assert resumed["step_id"] == "bind_gateway"
    assert resumed["qr_code"] == bound["qr_code"]
    assert resumed["qr_available"] is True
    assert resumed["placeholders"]["device_name"] == "慧尖虚拟网关"
    assert resumed["resumed"] is True
    assert flow_ha.created_flows == ["flow-1"]

    # 落盘记录只有 flow 定位元数据，不能包含 API Key。
    assert SECRET_API_KEY not in restarted.active_flow_path.read_text(encoding="utf-8")
    status_blob = json.dumps(restarted.status(), ensure_ascii=False)
    assert SECRET_API_KEY not in status_blob
    assert restarted.status()["active_flow"]["step"] == "bind_gateway"


def test_start_expired_ttl_cleans_old_flow_then_creates_new(tmp_path):
    agent, ha, config, flow_ha = _env(tmp_path)
    agent.start_tuya_integration()
    _age_active_flow(agent, agent_mod.ACTIVE_FLOW_TTL_SECONDS + 5)
    assert agent.status()["active_flow"]["expired"] is True
    assert agent.status()["active_flow"]["resumable"] is False

    second = agent.start_tuya_integration()
    assert second["flow_id"] == "flow-2"
    assert second["replaced_expired"] is True
    assert not second.get("resumed")
    assert flow_ha.created_flows == ["flow-1", "flow-2"]
    assert "flow-1" in flow_ha.deleted_flows
    assert list(ha.flows) == ["flow-2"]
    assert _read_active_flow(agent)["flow_id"] == "flow-2"
    assert agent.status()["active_flow"]["expired"] is False


def test_ttl_reaper_cleans_abandoned_flow_without_page_revisit(tmp_path):
    """页面崩溃后没人再点「一键添加」，后台 TTL 清扫也要回收旧 flow/临时连接。"""
    agent, ha, config, flow_ha = _env(tmp_path)
    flow_id = agent.start_tuya_integration()["flow_id"]
    _age_active_flow(agent, agent_mod.ACTIVE_FLOW_TTL_SECONDS + 5)

    assert agent.expire_stale_active_flow() is True
    assert flow_id not in ha.flows
    assert flow_id in flow_ha.deleted_flows
    assert not agent.active_flow_path.exists()

    # 新 flow 未过期时清扫不得误删。
    newer = agent.start_tuya_integration()
    assert agent.expire_stale_active_flow() is False
    assert newer["flow_id"] in ha.flows
    assert _read_active_flow(agent)["flow_id"] == newer["flow_id"]


@pytest.mark.parametrize("mode", ["gone", "aborted"])
def test_start_cleans_terminal_flow_then_creates_new(tmp_path, mode):
    agent, ha, config, flow_ha = _env(tmp_path)
    agent.start_tuya_integration()
    if mode == "gone":
        # HA 已把旧 flow 清掉（例如超时/重启/另一次确认后），记录里还留着 flow_id。
        ha.flows.pop("flow-1")
    else:
        ha.flows["flow-1"] = {
            "type": "abort",
            "flow_id": "flow-1",
            "handler": BRIDGE_DOMAIN,
            "reason": "already_configured",
        }

    second = agent.start_tuya_integration()
    assert second["flow_id"] == "flow-2"
    assert second.get("replaced") is True
    assert not second.get("resumed")
    assert flow_ha.created_flows == ["flow-1", "flow-2"]
    assert list(ha.flows) == ["flow-2"]
    if mode == "aborted":
        assert "flow-1" in flow_ha.deleted_flows
    else:
        assert "flow-1" not in flow_ha.deleted_flows


def test_start_blocks_when_expired_flow_cleanup_fails_until_retry(tmp_path):
    agent, ha, config, flow_ha = _env(tmp_path)
    agent.start_tuya_integration()
    _age_active_flow(agent, agent_mod.ACTIVE_FLOW_TTL_SECONDS + 5)
    flow_ha.fail_delete = True

    with pytest.raises(agent_mod.AgentError) as excinfo:
        agent.start_tuya_integration()
    assert excinfo.value.status == 502
    assert excinfo.value.code == "flow_cancel_failed"
    # 清理失败就不允许新建：不能叠加两个临时 flow / 两个 MQTT 客户端。
    assert flow_ha.created_flows == ["flow-1"]
    assert list(ha.flows) == ["flow-1"]
    assert _read_active_flow(agent)["flow_id"] == "flow-1"

    flow_ha.fail_delete = False
    second = agent.start_tuya_integration()
    assert second["flow_id"] == "flow-2"
    assert "flow-1" in flow_ha.deleted_flows
    assert list(ha.flows) == ["flow-2"]


def test_start_with_existing_entry_cleans_own_live_flow_and_early_exits(tmp_path):
    agent, ha, config, flow_ha = _env(tmp_path)
    agent.start_tuya_integration()
    # 另一个页面已经创建了 entry，但本页的 flow 还没处理完（HA 里仍活着）。
    flow_ha.add_entry("entry-other-page")

    with pytest.raises(agent_mod.AgentError) as excinfo:
        agent.start_tuya_integration()
    assert excinfo.value.status == 409
    assert excinfo.value.code == "already_configured"
    assert "flow-1" in flow_ha.deleted_flows
    assert "flow-1" not in ha.flows
    assert not agent.active_flow_path.exists()
    assert flow_ha.created_flows == ["flow-1"]


def test_submit_api_key_with_existing_entry_cleans_own_flow_and_record(tmp_path):
    agent, ha, config, flow_ha = _env(tmp_path)
    flow_id = agent.start_tuya_integration()["flow_id"]
    flow_ha.add_entry("entry-other-page")

    with pytest.raises(agent_mod.AgentError) as excinfo:
        agent.submit_tuya_api_key(flow_id, SECRET_API_KEY)
    assert excinfo.value.code == "already_configured"
    assert flow_id in flow_ha.deleted_flows
    assert flow_id not in ha.flows
    assert not agent.active_flow_path.exists()
    assert flow_ha.created_flows == [flow_id]


def test_concurrent_start_single_flight_creates_only_one_flow(tmp_path):
    agent, ha, config, flow_ha = _env(tmp_path)
    flow_ha.create_delay = 0.15
    barrier = threading.Barrier(2)

    def call_start():
        barrier.wait(timeout=5)
        return agent.start_tuya_integration()

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(call_start) for _ in range(2)]
        results = [future.result(timeout=10) for future in futures]

    assert {result["flow_id"] for result in results} == {"flow-1"}
    assert flow_ha.created_flows == ["flow-1"]
    assert list(ha.flows) == ["flow-1"]
    assert sum(1 for result in results if result.get("resumed")) == 1
    assert _read_active_flow(agent)["flow_id"] == "flow-1"


def test_concurrent_confirm_is_idempotent_and_single_entry(tmp_path):
    agent, ha, config, flow_ha = _env(tmp_path)
    started = agent.start_tuya_integration()
    flow_id = started["flow_id"]
    agent.submit_tuya_api_key(flow_id, SECRET_API_KEY)
    flow_ha.confirm_delay = 0.15
    barrier = threading.Barrier(2)

    def call_confirm():
        barrier.wait(timeout=5)
        return agent.confirm_tuya_bind(flow_id)

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(call_confirm) for _ in range(2)]
        results = [future.result(timeout=10) for future in futures]

    assert all(result["ok"] is True and result["created"] is True for result in results)
    assert {result["entry_id"] for result in results} == {"entry-flow-1"}
    assert flow_ha.confirm_posts == 1
    assert len(agent._bridge_entries()) == 1
    assert not agent.active_flow_path.exists()


def test_cancel_failure_keeps_active_record_for_retry_and_success_clears(tmp_path):
    agent, ha, config, flow_ha = _env(tmp_path)
    flow_id = agent.start_tuya_integration()["flow_id"]
    flow_ha.fail_delete = True

    with pytest.raises(agent_mod.AgentError) as excinfo:
        agent.cancel_tuya_flow(flow_id)
    assert excinfo.value.status == 502
    assert excinfo.value.code == "flow_cancel_failed"
    assert _read_active_flow(agent)["flow_id"] == flow_id
    assert flow_id in ha.flows

    flow_ha.fail_delete = False
    assert agent.cancel_tuya_flow(flow_id) == {
        "ok": True,
        "cancelled": True,
        "already_gone": False,
    }
    assert not agent.active_flow_path.exists()
    assert flow_id not in ha.flows

    # 旧标签页晚到的 cancel（旧 flow 已不在）不能清掉另一个标签页的新记录。
    newer = agent.start_tuya_integration()
    assert newer["flow_id"] == "flow-2"
    stale_cancel = agent.cancel_tuya_flow(flow_id)
    assert stale_cancel["already_gone"] is True
    assert _read_active_flow(agent)["flow_id"] == "flow-2"
    assert "flow-2" in ha.flows


# ---------------------------------------------------------------------------
# P2-1：前端严格 JSON / 缺失字段（node 真跑生产函数）
# ---------------------------------------------------------------------------


def _node() -> str:
    node = os.environ.get("NODE_BIN") or shutil.which("node") or shutil.which("node.exe")
    assert node, "node 不可用"
    return node


def _extract(name: str, src: str) -> str:
    pat = re.compile(r"(?:async\s+)?function\s+" + re.escape(name) + r"\s*\(")
    hits = [m.start() for m in pat.finditer(src)]
    assert len(hits) == 1, f"{name} 出现 {len(hits)} 次"
    start = hits[0]
    brace = src.index("{", start)
    depth = 0
    for index in range(brace, len(src)):
        if src[index] == "{":
            depth += 1
        elif src[index] == "}":
            depth -= 1
            if depth == 0:
                return src[start : index + 1]
    raise AssertionError(f"{name} 花括号不配平")


def _run_node(script: str) -> str:
    with tempfile.TemporaryDirectory() as directory:
        probe = Path(directory) / "probe.js"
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


def test_tuya_request_rejects_2xx_non_json_and_missing_ok():
    js = _js()
    script = (
        r"""
const INGRESS_BASE = '/';
"""
        + _extract("apiBase", js)
        + "\n"
        + _extract("request", js)
        + r"""
function response(status, body) {
  return { ok: status >= 200 && status < 300, status, text: async () => body };
}
let nextResponse = null;
global.fetch = async () => nextResponse;

(async () => {
  nextResponse = response(200, '<!doctype html><html><body>SSO login</body></html>');
  let err = null;
  try { await request('status'); } catch (e) { err = e; }
  if (!err) throw new Error('2xx HTML 不应被当成成功');
  if (err.message.indexOf('200') < 0 || err.message.indexOf('JSON') < 0) {
    throw new Error('2xx 非 JSON 错误不可读: ' + err.message);
  }

  for (const body of ['', '{"foo":"bar"}', '{"ok":false,"error":"nope"}', '[]']) {
    nextResponse = response(200, body);
    err = null;
    try { await request('status'); } catch (e) { err = e; }
    if (!err) throw new Error('2xx 非成功 JSON 不应通过: ' + body);
  }

  nextResponse = response(200, '{"ok":true,"value":7}');
  const data = await request('status');
  if (data.value !== 7) throw new Error('合法 JSON 被误拒: ' + JSON.stringify(data));

  nextResponse = response(500, '{"ok":false,"error":"boom","code":"bad"}');
  err = null;
  try { await request('status'); } catch (e) { err = e; }
  if (!err || err.message !== 'boom' || err.code !== 'bad' || err.status !== 500) {
    throw new Error('非 2xx JSON 错误信息丢失: ' + JSON.stringify(err));
  }

  nextResponse = response(502, '<html>bad gateway</html>');
  err = null;
  try { await request('status'); } catch (e) { err = e; }
  if (!err || err.message.indexOf('HTTP 502') < 0) {
    throw new Error('非 2xx 非 JSON 错误不可读: ' + (err && err.message));
  }
  console.log('OK');
})().catch((e) => { console.error(e); process.exit(1); });
"""
    )
    _run_node(script)


def test_refresh_once_rejects_status_missing_required_fields():
    js = _js()
    script = (
        r"""
const S = {
  loading: false, error: null, status: null, openers: null, openersError: null,
  justInstalled: false, restartNotice: '',
};
function render() {}
function restartNoticeText() { return ''; }
let statusReply = null;
async function request(path) {
  if (path === 'status') return statusReply;
  throw new Error('unexpected ' + path);
}
"""
        + _extract("refreshOnce", js)
        + r"""
(async () => {
  // 2xx 但缺 ha_version_ok/bridge：不能先赋 S.status 然后误显示“HA 版本不支持”。
  statusReply = { ok: true, bridge: { installed: true, entries: [] } };
  await refreshOnce();
  if (S.status !== null) throw new Error('缺字段的 status 不应被采用');
  if (!S.error || S.error.indexOf('缺少必要字段') < 0) {
    throw new Error('缺失字段没有可读错误: ' + S.error);
  }
  if (S.loading !== false) throw new Error('loading 未复位');

  statusReply = {
    ok: true, ha_version_ok: true,
    bridge: { installed: true, entries: [] },
  };
  await refreshOnce();
  if (!S.status || S.error !== null) throw new Error('合法状态仍未接受: ' + S.error);
  if (S.openers !== null) throw new Error('无 entry 时不应拉 openers');
  console.log('OK');
})().catch((e) => { console.error(e); process.exit(1); });
"""
    )
    _run_node(script)


def test_open_add_integration_applies_resumed_step_qr_and_notice_flags():
    js = _js()
    script = (
        r"""
const S = {
  busy: false, modalBusy: false,
  status: { bridge: { installed: true, entries: [] } },
  modal: null, cancelling: false, modalError: null, lastFocus: null,
  integrationFlow: '', integrationStep: '', integrationApiKey: '',
  integrationQr: '', integrationQrAvailable: false, integrationPlaceholders: null,
  integrationResumed: false, integrationReplaced: false,
  integrationReplacedExpired: false,
};
const document = { activeElement: null };
let reply = null;
const calls = [];
function request(path, options) {
  calls.push({ path, options });
  return Promise.resolve(reply);
}
function render() {}
function renderModal() {}
function toast() {}
"""
        + _extract("clearIntegrationState", js)
        + "\n"
        + _extract("openAddIntegration", js)
        + r"""
(async () => {
  reply = {
    ok: true, flow_id: 'flow-9', step: 'bind_gateway', step_id: 'bind_gateway',
    qr_code: 'qr-9', qr_available: true,
    placeholders: { device_name: 'gw' }, resumed: true,
  };
  await openAddIntegration();
  if (S.integrationFlow !== 'flow-9' || S.integrationStep !== 'bind_gateway') {
    throw new Error('未恢复 flow/step: ' + S.integrationFlow + '/' + S.integrationStep);
  }
  if (S.integrationQr !== 'qr-9' || S.integrationQrAvailable !== true) {
    throw new Error('恢复扫码步骤丢失二维码');
  }
  if (S.integrationResumed !== true || S.integrationReplaced !== false) {
    throw new Error('恢复标记错误');
  }
  if (!S.integrationPlaceholders || S.integrationPlaceholders.device_name !== 'gw') {
    throw new Error('恢复占位符丢失');
  }
  if (calls[0].path !== 'integration/flow/start' || calls[0].options.timeout !== 100000) {
    throw new Error('start 请求/超时预算不对: ' + JSON.stringify(calls[0]));
  }
  if (S.busy !== false || S.modalBusy !== false) throw new Error('忙态未复位');

  reply = {
    ok: true, flow_id: 'flow-10', step: 'api_key', step_id: 'user',
    placeholders: null, replaced: true, replaced_expired: true,
  };
  await openAddIntegration();
  if (S.integrationFlow !== 'flow-10' || S.integrationStep !== 'api_key') {
    throw new Error('重建后的 flow/step 不对');
  }
  if (S.integrationQr !== '' || S.integrationQrAvailable !== false) {
    throw new Error('重建后不应残留旧二维码');
  }
  if (S.integrationResumed !== false || S.integrationReplaced !== true ||
      S.integrationReplacedExpired !== true) {
    throw new Error('清理/重建标记错误');
  }
  console.log('OK');
})().catch((e) => { console.error(e); process.exit(1); });
"""
    )
    _run_node(script)


def test_flow_recovery_and_cleanup_hints_render():
    js = _js()
    script = (
        r"""
const S = {
  status: { active_flow: { step: 'bind_gateway', expired: false } },
  integrationResumed: false, integrationReplaced: false,
  integrationReplacedExpired: false, integrationStep: '',
};
"""
        + _extract("esc", js)
        + "\n"
        + _extract("activeFlowHintHtml", js)
        + "\n"
        + _extract("integrationRecoveryHtml", js)
        + r"""
let text = activeFlowHintHtml();
if (text.indexOf('扫码绑定') < 0 || text.indexOf('恢复') < 0) {
  throw new Error('未提示可恢复的扫码步骤: ' + text);
}
S.status.active_flow.expired = true;
text = activeFlowHintHtml();
if (text.indexOf('超过有效期') < 0 || text.indexOf('清理') < 0) {
  throw new Error('未提示过期清理: ' + text);
}
S.integrationResumed = true;
S.integrationStep = 'bind_gateway';
text = integrationRecoveryHtml();
if (text.indexOf('已恢复') < 0 || text.indexOf('data-ty-flow="resumed"') < 0) {
  throw new Error('未展示恢复态: ' + text);
}
S.integrationResumed = false;
S.integrationReplacedExpired = true;
text = integrationRecoveryHtml();
if (text.indexOf('超过有效期') < 0) throw new Error('未展示过期清理态: ' + text);
S.integrationReplacedExpired = false;
S.integrationReplaced = true;
text = integrationRecoveryHtml();
if (text.indexOf('已失效') < 0) throw new Error('未展示失效清理态: ' + text);
console.log('OK');
"""
    )
    _run_node(script)


def test_tuya_frontend_has_no_pagehide_auto_cancel_or_ok_true_fallback():
    js = _js()
    # 用户会切到涂鸦 App 扫码；pagehide/unload 自动取消会误伤正在进行的绑定。
    # 恢复与过期清理由助手侧持久记录承担，不依赖页面生命周期事件。
    for marker in (
        "addEventListener('pagehide'",
        'addEventListener("pagehide"',
        "onpagehide",
        "addEventListener('beforeunload'",
        'addEventListener("beforeunload"',
        "onbeforeunload",
    ):
        assert marker not in js, f"不应依赖页面生命周期自动取消 flow: {marker}"
    assert "|| { ok: true }" not in js
    assert "data || { ok: true }" not in js
    assert "timeout: 100000" in js


# ---------------------------------------------------------------------------
# P2-6：涂鸦桥识别慧尖失联（unknown + position_stale）并 logout
# ---------------------------------------------------------------------------


def _vendor_functions(*names: str) -> dict:
    tree = ast.parse(VENDOR_INIT.read_text(encoding="utf-8"))
    wanted = {
        node.name: node
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name in names
    }
    missing = [name for name in names if name not in wanted]
    assert not missing, f"vendor 缺少函数: {missing}"
    module = ast.Module(
        body=[
            ast.ImportFrom(
                module="__future__",
                names=[ast.alias(name="annotations")],
                level=0,
            ),
            *[wanted[name] for name in names],
        ],
        type_ignores=[],
    )
    ast.fix_missing_locations(module)
    namespace: dict[str, object] = {
        "STATE_UNAVAILABLE": "unavailable",
        "STATE_UNKNOWN": "unknown",
    }
    exec(compile(module, str(VENDOR_INIT), "exec"), namespace)
    return namespace


class _HAState:
    def __init__(self, value: str, attributes: dict | None = None) -> None:
        self.state = value
        self.attributes = attributes or {}


class _FakeHass:
    def __init__(self, states: dict) -> None:
        self.states = states


class _FakeClient:
    def __init__(self) -> None:
        self.logins: list[list[str]] = []
        self.logouts: list[list[str]] = []

    def publish_subdevice_login(self, device_ids):
        self.logins.append(list(device_ids))

    def publish_subdevice_logout(self, device_ids):
        self.logouts.append(list(device_ids))


def test_vendor_huijian_stale_unknown_is_offline_but_idle_unknown_is_not():
    ns = _vendor_functions("_state_is_available", "_state_can_be_reported")
    available = ns["_state_is_available"]
    reportable = ns["_state_can_be_reported"]

    stale = _HAState(
        "unknown",
        {
            "device_status": "unknown",
            "position_stale": True,
            "position_capable": True,
        },
    )
    idle = _HAState(
        "unknown",
        {"device_status": "unknown", "position_capable": True},
    )
    generic_unknown = _HAState("unknown", {})

    assert available(stale) is False
    assert available(idle) is True
    assert available(generic_unknown) is True
    assert available(_HAState("unavailable", {"position_stale": True})) is False
    assert available(_HAState("open", {})) is True
    assert available(None) is False
    # 明确写出的 offline/disconnected 也认；普通 unknown 仍可用。
    assert available(_HAState("unknown", {"device_status": "offline"})) is False
    assert available(_HAState("unknown", {"device_status": "disconnected"})) is False
    # 上报属性层：unknown（无论真假离线）本来就不发送属性报告。
    assert reportable(stale) is False
    assert reportable(idle) is False
    assert reportable(_HAState("open", {})) is True


def _bindings_for(*devices: tuple[str, str, str]) -> dict:
    return {
        "devices": {
            device_id: {
                "tuya_device_id": tuya_id,
                "entity_ids": [entity_id],
            }
            for device_id, tuya_id, entity_id in devices
        },
        "entities": {
            entity_id: {"device_id": device_id}
            for device_id, _tuya_id, entity_id in devices
        },
    }


def test_vendor_huijian_unknown_transition_publishes_logout_and_recovery_login():
    ns = _vendor_functions(
        "_state_is_available",
        "_device_is_available_for_bindings",
        "_async_handle_bound_entity_availability_change",
    )
    cover_id = "cover.stale_opener"
    bindings = _bindings_for(("dev-1", "tuya-1", cover_id))

    async def load_bindings(hass, entry_id):
        return bindings

    ns["async_load_gateway_bindings"] = load_bindings
    healthy = _HAState("open", {"position_capable": True})
    idle = _HAState(
        "unknown", {"device_status": "unknown", "position_capable": True}
    )
    stale = _HAState(
        "unknown",
        {
            "position_stale": True,
            "device_status": "unknown",
            "position_capable": True,
        },
    )
    hass = _FakeHass({cover_id: stale})
    client = _FakeClient()
    entry = types.SimpleNamespace(runtime_data=client, entry_id="entry-tuya-1")
    handler = ns["_async_handle_bound_entity_availability_change"]

    # 开窗器失联：open -> unknown(+position_stale) 应发 logout。
    asyncio.run(handler(hass, entry, cover_id, healthy, stale))
    assert client.logouts == [["tuya-1"]]
    assert client.logins == []

    # 普通 idle unknown（没有 position_stale）不算离线变化，不得误发 logout。
    hass.states[cover_id] = idle
    asyncio.run(handler(hass, entry, cover_id, healthy, idle))
    assert client.logouts == [["tuya-1"]]
    assert client.logins == []

    # 恢复：stale unknown -> open 应重新发 login。
    hass.states[cover_id] = healthy
    asyncio.run(handler(hass, entry, cover_id, stale, healthy))
    assert client.logins == [["tuya-1"]]
    assert client.logouts == [["tuya-1"]]


def test_vendor_subdevice_online_report_logs_in_and_out_per_huijian_availability():
    ns = _vendor_functions(
        "_state_is_available",
        "_device_is_available_for_bindings",
        "_async_report_subdevices_online",
    )
    bindings = _bindings_for(
        ("dev-stale", "tuya-stale", "cover.stale"),
        ("dev-ok", "tuya-ok", "cover.ok"),
    )

    async def load_bindings(hass, entry_id):
        return bindings

    ns["async_load_gateway_bindings"] = load_bindings
    hass = _FakeHass(
        {
            "cover.stale": _HAState(
                "unknown", {"position_stale": True, "device_status": "unknown"}
            ),
            "cover.ok": _HAState("open", {}),
        }
    )
    client = _FakeClient()
    entry = types.SimpleNamespace(runtime_data=client, entry_id="entry-tuya-1")

    asyncio.run(ns["_async_report_subdevices_online"](hass, entry, client))
    assert client.logins == [["tuya-ok"]]
    assert client.logouts == [["tuya-stale"]]
