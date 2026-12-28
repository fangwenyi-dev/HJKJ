# -*- coding: utf-8 -*-
"""2026-12-28 Web UI 审计 vivo 页修复回归。

覆盖：
- P2-1：2xx 非 JSON / 缺 ok 字段不得被前端当成成功；
- P2-3：保存后的三种结果——稳定子集（options_save_incomplete + 清单）、
  全部成功（saved）、仍无法确认（options_save_timeout）；
- P2-4：options/start 显式 fresh、持久化 created_at/TTL、旧格式兼容、
  新增实体、助手重启、双标签页；
- P3：前端 TIMEOUTS 与后端缩短后的最坏耗时对齐且 < nginx 150s；
- P3：版本闸前的通信错误、隐藏页签 init 不请求 /status。
"""

from __future__ import annotations

import copy
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
JS_PATH = ROOT / "www" / "js" / "vivo-life.js"
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_vivo_home_agent as helpers  # noqa: E402

import vivo_home_agent as agent_mod  # noqa: E402

ENTRY = helpers.ENTRY_ID


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------


def _drop_entity_on_write(ha, entity_id: str) -> None:
    """模拟上游注册只成功一部分：HA 接受提交，但磁盘少了某台实体。"""

    original = ha._update_entry

    def update_entry(entry_id, updater):
        def wrapped(raw):
            updater(raw)
            data = raw.get("data") or {}
            data["config_devices"] = [
                item
                for item in (data.get("config_devices") or [])
                if item.get("entity_id") != entity_id
            ]

        return original(entry_id, wrapped)

    ha._update_entry = update_entry


def _write_empty_selection(ha) -> None:
    original = ha._update_entry

    def update_entry(entry_id, updater):
        def wrapped(raw):
            updater(raw)
            raw.setdefault("data", {})["config_devices"] = []

        return original(entry_id, wrapped)

    ha._update_entry = update_entry


def _add_entries(config: Path, count: int) -> list[str]:
    path = config / ".storage" / "core.config_entries"
    doc = json.loads(path.read_text(encoding="utf-8"))
    entries = doc["data"]["entries"]
    ids: list[str] = []
    for index in range(2, count + 1):
        second = copy.deepcopy(entries[0])
        second["entry_id"] = f"entry-{index}"
        second["title"] = f"vivo{index}"
        entries.append(second)
        ids.append(second["entry_id"])
    path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
    return ids


def _read_active_mapping(tmp_path: Path) -> dict:
    return json.loads(
        (tmp_path / "data" / "vivo_home_options_flows.json").read_text(encoding="utf-8")
    )


def _node() -> str:
    node = os.environ.get("NODE_BIN") or shutil.which("node") or shutil.which("node.exe")
    assert node, "node 不可用"
    return node


def _run_node(script: str, label: str) -> str:
    with tempfile.TemporaryDirectory() as tmp:
        target = Path(tmp) / (label + ".js")
        target.write_text(script, encoding="utf-8")
        result = subprocess.run(
            [_node(), str(target)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
        )
    assert result.returncode == 0 and (result.stdout or "").strip().endswith("OK"), (
        f"Node 行为测试失败\nSTDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
    )
    return result.stdout


# ---------------------------------------------------------------------------
# P2-3：保存结果三态
# ---------------------------------------------------------------------------


def test_save_stable_subset_returns_incomplete_with_missing_list(tmp_path, monkeypatch):
    agent, ha, _config, _vendor = helpers.build_env(tmp_path)
    monkeypatch.setattr(agent_mod, "OPTIONS_SAVE_STABLE_SECONDS", 0.15)
    agent.save_sync_timeout = 2.0
    started = agent.start_options(ENTRY)
    assert started["state"] == "select"
    _drop_entity_on_write(ha, "sensor.d")

    t0 = time.monotonic()
    with pytest.raises(agent_mod.AgentError) as excinfo:
        agent.save_options(started["flow_id"], ENTRY, ["light.b", "sensor.d"])
    elapsed = time.monotonic() - t0
    error = excinfo.value

    assert error.code == "options_save_incomplete"
    assert error.status == 409
    assert error.extra["selected"] == [{"entity_id": "light.b", "name": "卧室灯"}]
    assert error.extra["missing"] == [{"entity_id": "sensor.d", "name": "温湿度"}]
    assert error.extra["selected_count"] == 1
    assert error.extra["missing_count"] == 1
    assert error.extra["requested_count"] == 2
    assert "已保存 1 台" in error.message
    assert "未成功" in error.message
    # 不能再把「已稳定为子集」说成尚未写盘/稍后落盘。
    assert "尚未写入磁盘" not in error.message
    assert "稍后" not in error.message
    # 稳定后提前返回，不耗满 2s。
    assert elapsed < 1.8, f"稳定子集应在超时前返回，实际 {elapsed:.2f}s"
    # 磁盘是稳定子集；flow 已被 HA 消费，映射清空。
    on_disk = [
        item["entity_id"]
        for item in agent.status()["bridge"]["entries"][0]["selected"]
    ]
    assert on_disk == ["light.b"]
    assert agent._active_flows == {}


def test_save_all_success_keeps_saved_contract(tmp_path):
    agent, ha, _config, _vendor = helpers.build_env(tmp_path)
    started = agent.start_options(ENTRY)
    ha.save_disk_delay = 0.25
    result = agent.save_options(started["flow_id"], ENTRY, ["light.b", "sensor.d", "light.b"])
    assert result["ok"] is True
    assert result["state"] == "saved"
    assert result["entry_id"] == ENTRY
    assert result["selected_count"] == 2
    assert result["selected"] == [
        {"entity_id": "light.b", "name": "卧室灯"},
        {"entity_id": "sensor.d", "name": "温湿度"},
    ]
    assert agent._active_flows == {}


def test_save_still_timeout_when_disk_is_not_a_subset(tmp_path, monkeypatch):
    agent, ha, _config, _vendor = helpers.build_env(tmp_path)
    monkeypatch.setattr(agent_mod, "OPTIONS_SAVE_STABLE_SECONDS", 0.05)
    agent.save_sync_timeout = 0.3
    started = agent.start_options(ENTRY)
    ha.save_disk_delay = None  # HA 接受但磁盘始终不更新（仍是 light.a/switch.c）
    with pytest.raises(agent_mod.AgentError) as excinfo:
        agent.save_options(started["flow_id"], ENTRY, ["light.b"])
    error = excinfo.value
    assert error.code == "options_save_timeout"
    assert error.status == 504
    assert "selected" not in error.extra and "missing" not in error.extra
    assert "稍后" not in error.message
    # 旧选择不是请求的子集，不能误报成部分成功。
    assert [
        item["entity_id"] for item in agent.status()["bridge"]["entries"][0]["selected"]
    ] == ["light.a", "switch.c"]


def test_save_empty_disk_is_stable_subset_not_timeout(tmp_path, monkeypatch):
    agent, ha, _config, _vendor = helpers.build_env(tmp_path)
    monkeypatch.setattr(agent_mod, "OPTIONS_SAVE_STABLE_SECONDS", 0.1)
    agent.save_sync_timeout = 1.5
    started = agent.start_options(ENTRY)
    _write_empty_selection(ha)
    with pytest.raises(agent_mod.AgentError) as excinfo:
        agent.save_options(started["flow_id"], ENTRY, ["light.b"])
    error = excinfo.value
    assert error.code == "options_save_incomplete"
    assert error.extra["selected"] == []
    assert error.extra["missing"] == [{"entity_id": "light.b", "name": "卧室灯"}]
    assert error.status == 409


def test_save_incomplete_http_response_exposes_lists(tmp_path, monkeypatch):
    agent, ha, _config, _vendor = helpers.build_env(tmp_path)
    monkeypatch.setattr(agent_mod, "OPTIONS_SAVE_STABLE_SECONDS", 0.15)
    agent.save_sync_timeout = 1.5
    server = agent_mod.make_server(agent, "127.0.0.1", 0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{port}"

    def post(path: str, body: dict):
        request = urllib.request.Request(
            base + path,
            data=json.dumps(body).encode("utf-8"),
            method="POST",
            headers={"Content-Type": "application/json", "X-Huijian-UI": "1"},
        )
        return urllib.request.urlopen(request, timeout=10)

    try:
        with post("/options/start", {"entry_id": ENTRY, "fresh": True}) as resp:
            started = json.loads(resp.read())
        assert started["state"] == "select"
        _drop_entity_on_write(ha, "sensor.d")
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            post(
                "/options/save",
                {
                    "flow_id": started["flow_id"],
                    "entry_id": ENTRY,
                    "entity_ids": ["light.b", "sensor.d"],
                },
            )
        assert excinfo.value.code == 409
        payload = json.loads(excinfo.value.read().decode("utf-8"))
        assert payload["ok"] is False
        assert payload["code"] == "options_save_incomplete"
        assert payload["selected"] == [{"entity_id": "light.b", "name": "卧室灯"}]
        assert payload["missing"] == [{"entity_id": "sensor.d", "name": "温湿度"}]
        assert payload["selected_count"] == 1 and payload["missing_count"] == 1
        # 不泄露 entry.data 的敏感字段。
        blob = json.dumps(payload, ensure_ascii=False)
        for secret in (
            helpers.SECRET_UC,
            helpers.SECRET_MAC,
            helpers.SECRET_HOST,
            helpers.SECRET_LOGIC,
            helpers.SECRET_PHY,
        ):
            assert secret not in blob

        # HTTP 层：fresh 必填类型校验；旧的省略写法仍按 false 处理。
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            post("/options/start", {"entry_id": ENTRY, "fresh": "yes"})
        assert excinfo.value.code == 400
        assert json.loads(excinfo.value.read().decode("utf-8"))["code"] == "invalid_fresh"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


# ---------------------------------------------------------------------------
# P2-4：fresh / TTL / 复用
# ---------------------------------------------------------------------------


def test_fresh_start_rebuilds_with_new_entity_and_new_defaults(tmp_path):
    agent, ha, _config, _vendor = helpers.build_env(tmp_path)
    first = agent.start_options(ENTRY)
    assert {item["value"] for item in first["options"]} == set(helpers.LABELS)

    # 浏览器被刷新/关闭（没走 cancel）后，HA 侧新增实体并改了当前选择。
    ha.labels["light.new"] = "新灯"
    ha._update_entry(
        ENTRY,
        lambda raw: raw["data"].__setitem__(
            "config_devices", [{"entity_id": "light.b", "friendly_name": "卧室灯"}]
        ),
    )

    second = agent.start_options(ENTRY, fresh=True)
    assert second["flow_id"] != first["flow_id"]
    assert ha.create_options_calls == 2
    assert first["flow_id"] not in ha.flows, "fresh 必须先取消旧 flow，避免孤儿"
    assert {item["value"] for item in second["options"]} == {
        "light.a",
        "light.b",
        "switch.c",
        "sensor.d",
        "light.new",
    }
    assert second["selected"] == ["light.b"]
    assert agent._active_flows[ENTRY] == second["flow_id"]
    persisted = _read_active_mapping(tmp_path)
    assert persisted["version"] == 2
    entry = persisted["flows"][ENTRY]
    assert entry["flow_id"] == second["flow_id"]
    assert isinstance(entry["created_at"], (int, float))


def test_fresh_flag_must_be_bool_and_missing_flow_is_fine(tmp_path):
    agent, ha, _config, _vendor = helpers.build_env(tmp_path)
    with pytest.raises(agent_mod.AgentError) as excinfo:
        agent.start_options(ENTRY, fresh="yes")
    assert excinfo.value.code == "invalid_fresh" and excinfo.value.status == 400
    assert ha.create_options_calls == 0
    # fresh 且当前没有活动 flow：直接新建，不需要 DELETE。
    started = agent.start_options(ENTRY, fresh=True)
    assert started["state"] == "select" and ha.create_options_calls == 1


def test_default_start_reuses_across_agent_restart_and_legacy_mapping(tmp_path):
    agent, ha, config, vendor = helpers.build_env(tmp_path)
    first = agent.start_options(ENTRY)
    agent2 = agent_mod.VivoHomeAgent(config, ha=ha, vendor_dir=vendor, data_dir=tmp_path / "data")
    reused = agent2.start_options(ENTRY)
    assert reused["flow_id"] == first["flow_id"]
    assert ha.create_options_calls == 1

    # 旧格式（{"flows": {entry_id: flow_id}}，没有 created_at）仍可加载复用。
    (tmp_path / "data" / "vivo_home_options_flows.json").write_text(
        json.dumps({"flows": {ENTRY: first["flow_id"]}}), encoding="utf-8"
    )
    agent3 = agent_mod.VivoHomeAgent(config, ha=ha, vendor_dir=vendor, data_dir=tmp_path / "data")
    assert agent3._active_flows[ENTRY] == first["flow_id"]
    again = agent3.start_options(ENTRY)
    assert again["flow_id"] == first["flow_id"]
    assert ha.create_options_calls == 1


def test_ttl_expired_flow_is_rebuilt_on_start_and_rejected_on_save(tmp_path, monkeypatch):
    agent, ha, config, vendor = helpers.build_env(tmp_path)
    first = agent.start_options(ENTRY)
    agent._active_flow_created[ENTRY] = time.time() - agent_mod.OPTIONS_FLOW_TTL_SECONDS - 1
    agent._persist_active_flows()
    persisted = _read_active_mapping(tmp_path)
    assert persisted["flows"][ENTRY]["created_at"] < time.time() - agent_mod.OPTIONS_FLOW_TTL_SECONDS

    agent2 = agent_mod.VivoHomeAgent(config, ha=ha, vendor_dir=vendor, data_dir=tmp_path / "data")
    second = agent2.start_options(ENTRY)  # 即使不传 fresh，TTL 过期也要重建
    assert second["flow_id"] != first["flow_id"]
    assert first["flow_id"] not in ha.flows
    assert ha.create_options_calls == 2

    # select 状态过期后保存：拒绝用旧列表覆盖当前配置，提示重新打开。
    agent2._active_flow_created[ENTRY] = time.time() - agent_mod.OPTIONS_FLOW_TTL_SECONDS - 1
    with pytest.raises(agent_mod.AgentError) as excinfo:
        agent2.save_options(second["flow_id"], ENTRY, ["light.a"])
    assert excinfo.value.code == "flow_expired"
    assert excinfo.value.status == 409
    assert "管理同步设备" in excinfo.value.message
    assert ha.create_options_calls == 2
    assert [
        item["entity_id"] for item in agent2.status()["bridge"]["entries"][0]["selected"]
    ] == ["light.a", "switch.c"]


def test_two_tabs_fresh_replaces_other_tabs_flow_but_default_reuses(tmp_path):
    agent, ha, _config, _vendor = helpers.build_env(tmp_path)
    tab_a = agent.start_options(ENTRY, fresh=True)
    # 普通复连（前端之外的调用/另一轮 poll 路径）不传 fresh 时复用同一份。
    reused = agent.start_options(ENTRY)
    assert reused["flow_id"] == tab_a["flow_id"]
    assert ha.create_options_calls == 1

    # 第二个标签页显式「管理同步设备」：校验并取消旧 flow，新建最新列表。
    tab_b = agent.start_options(ENTRY, fresh=True)
    assert tab_b["flow_id"] != tab_a["flow_id"]
    assert ha.create_options_calls == 2
    assert tab_a["flow_id"] not in ha.flows
    with pytest.raises(agent_mod.AgentError) as excinfo:
        agent.poll_options(tab_a["flow_id"])
    assert excinfo.value.code == "flow_expired"


def test_concurrent_fresh_starts_coalesce_into_one_rebuild(tmp_path):
    agent, ha, _config, _vendor = helpers.build_env(tmp_path)
    ha.create_options_delay = 0.15
    barrier = threading.Barrier(4)
    results: list[dict] = []
    errors: list[BaseException] = []

    def worker() -> None:
        try:
            barrier.wait(timeout=3)
            results.append(agent.start_options(ENTRY, fresh=True))
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=8)
    assert errors == []
    assert len(results) == 4
    assert {item["flow_id"] for item in results} == {"flow-1"}
    # 等锁期间已有一份新建 flow：其余 fresh 请求复用它，不再各自删除重建。
    assert ha.create_options_calls == 1
    assert all(item["state"] == "select" for item in results)


def test_fresh_get_failure_does_not_destroy_active_flow(tmp_path):
    agent, ha, _config, _vendor = helpers.build_env(tmp_path)
    first = agent.start_options(ENTRY)
    real_request = ha.request

    def failing_get(method, path, payload=None, *, timeout=None):
        if method == "GET" and path == agent._options_flow_url(first["flow_id"]):
            raise agent_mod.AgentError("模拟 HA 暂时不可达", 502, "ha_api_unreachable")
        return real_request(method, path, payload, timeout=timeout)

    ha.request = failing_get
    with pytest.raises(agent_mod.AgentError) as excinfo:
        agent.start_options(ENTRY, fresh=True)
    assert excinfo.value.code == "options_poll_failed"
    assert excinfo.value.extra.get("flow_id") == first["flow_id"]
    # 无法确认旧 flow 状态时不 DELETE、不新建，也不丢映射。
    assert first["flow_id"] in ha.flows
    assert agent._active_flows[ENTRY] == first["flow_id"]
    assert ha.create_options_calls == 1


# ---------------------------------------------------------------------------
# P3：超时预算
# ---------------------------------------------------------------------------


def _frontend_timeouts() -> dict[str, int]:
    js = JS_PATH.read_text(encoding="utf-8")
    block = re.search(r"var TIMEOUTS = \{([\s\S]*?)\};", js).group(1)
    return {k: int(v) for k, v in re.findall(r"(\w+):\s*(\d+)", block)}


def test_frontend_budgets_cover_backend_worst_case_and_stay_under_nginx():
    values = _frontend_timeouts()
    assert values == {
        "status": 60000,
        "optionsStart": 90000,
        "poll": 25000,
        "save": 90000,
        "cancel": 20000,
        "install": 60000,
        "sync": 60000,
        "integrationAdd": 90000,
        "enabled": 15000,
        "restartAck": 20000,
    }
    assert all(0 < value < 150_000 for value in values.values())
    assert max(values.values()) < 150_000

    g = agent_mod.OPTIONS_FLOW_GET_TIMEOUT
    d = agent_mod.OPTIONS_FLOW_DELETE_TIMEOUT
    c = agent_mod.OPTIONS_FLOW_CREATE_TIMEOUT
    s = agent_mod.OPTIONS_SAVE_POST_TIMEOUT
    w = agent_mod.OPTIONS_SAVE_TIMEOUT
    hs = g + d + c  # 一次 start 持锁最坏（校验旧 flow + 清理 + 新建）
    assert hs < 60
    assert (hs + g) * 1000 <= values["optionsStart"]  # 并发 fresh 合并：一次重建 + 一次复用
    assert (hs + g + s + w) * 1000 <= values["save"]  # 等一个 start + 自己 + 锁外等盘
    assert g * 1000 <= values["poll"]
    assert d * 1000 <= values["cancel"]
    assert (
        agent_mod.ENABLE_DISABLE_LOCK_WAIT + agent_mod.ENABLE_DISABLE_CLEANUP_BUDGET
    ) * 1000 <= values["enabled"]
    # install/sync：版本读取 + 等一个 start + 文件复制余量 1s。
    assert (agent_mod.HA_VERSION_TIMEOUT + hs + 1.0) * 1000 <= values["install"]
    # integration/add：版本读取 + 等一个 start + handlers(8) + 两次 POST + 新条目落盘等待。
    add_own = 8 + 2 * agent_mod.ADD_CONFIG_FLOW_POST_TIMEOUT + agent_mod.INTEGRATION_ADD_TIMEOUT
    assert (agent_mod.HA_VERSION_TIMEOUT + hs + add_own) * 1000 <= values["integrationAdd"]


def test_backend_calls_use_shortened_timeouts(tmp_path):
    agent, ha, _config, _vendor = helpers.build_env(tmp_path)
    recorded: list[tuple[str, str, float | None]] = []
    original = ha.request

    def record(method, path, payload=None, *, timeout=None):
        recorded.append((method, path, timeout))
        return original(method, path, payload, timeout=timeout)

    ha.request = record
    started = agent.start_options(ENTRY, fresh=True)
    fresh_calls = [item for item in recorded if "/options/flow" in item[1]]
    assert ("POST", "/config/config_entries/options/flow", agent_mod.OPTIONS_FLOW_CREATE_TIMEOUT) in fresh_calls

    recorded.clear()
    agent.start_options(ENTRY, fresh=True)  # 校验 + 清理 + 新建
    assert ("GET", agent._options_flow_url(started["flow_id"]), agent_mod.OPTIONS_FLOW_GET_TIMEOUT) in recorded
    assert (
        "DELETE",
        agent._options_flow_url(started["flow_id"]),
        agent_mod.OPTIONS_FLOW_DELETE_TIMEOUT,
    ) in recorded

    recorded.clear()
    agent.poll_options(agent._active_flows[ENTRY])
    assert ("GET", agent._options_flow_url(agent._active_flows[ENTRY]), agent_mod.OPTIONS_FLOW_GET_TIMEOUT) in recorded

    flow_id = agent._active_flows[ENTRY]
    recorded.clear()
    agent.save_options(flow_id, ENTRY, ["light.b"])
    post_calls = [
        item
        for item in recorded
        if item[0] == "POST" and "/options/flow/" in item[1]
    ]
    assert post_calls and post_calls[-1][2] == agent_mod.OPTIONS_SAVE_POST_TIMEOUT


def test_disable_cleanup_budget_caps_multiple_entries(tmp_path, monkeypatch):
    agent, ha, config, _vendor = helpers.build_env(tmp_path)
    extra_ids = _add_entries(config, 4)
    flows = [agent.start_options(ENTRY)["flow_id"]]
    for entry_id in extra_ids:
        flows.append(agent.start_options(entry_id)["flow_id"])
    assert len(agent._active_flows) == 4

    monkeypatch.setattr(agent_mod, "OPTIONS_FLOW_DELETE_TIMEOUT", 0.3)
    monkeypatch.setattr(agent_mod, "ENABLE_DISABLE_CLEANUP_BUDGET", 0.5)
    monkeypatch.setattr(agent_mod, "ENABLE_DISABLE_LOCK_WAIT", 0.2)
    original = ha.request

    def slow_delete(method, path, payload=None, *, timeout=None):
        if method == "DELETE" and path.startswith("/config/config_entries/options/flow/"):
            time.sleep(min(float(timeout or 0.3), 0.3))
        return original(method, path, payload, timeout=timeout)

    ha.request = slow_delete
    t0 = time.monotonic()
    result = agent.set_enabled(False)
    elapsed = time.monotonic() - t0
    assert result == {"ok": True, "enabled": False}
    # N=4 不再按 N*DELETE 单步超时线性膨胀：总耗时受清理预算封顶。
    assert elapsed < 1.5, f"关闭清理超过预算：{elapsed:.2f}s"
    deleted = sum(1 for flow_id in flows if flow_id not in ha.flows)
    assert 1 <= deleted < len(flows), "预算耗尽后的剩余 flow/映射应保留，等待下次处理"
    assert len(agent._active_flows) == len(flows) - deleted
    persisted = _read_active_mapping(tmp_path)
    assert set(persisted["flows"]) == set(agent._active_flows)


# ---------------------------------------------------------------------------
# P3：版本闸先呈现通信失败
# ---------------------------------------------------------------------------


def test_status_and_version_gate_surface_ha_api_error_instead_of_too_old(tmp_path):
    agent, ha, config, _vendor = helpers.build_env(tmp_path)
    (config / ".HA_VERSION").unlink()
    ha.fail_config = True
    status = agent.status()
    assert status["ha_api_ok"] is False
    assert status["ha_api_error"]
    assert status["ha_version"] == ""
    assert status["ha_version_ok"] is False

    for action in (
        lambda: agent.install_bridge(True),
        lambda: agent.sync_bridge(True),
        lambda: agent.add_integration(True),
    ):
        with pytest.raises(agent_mod.AgentError) as excinfo:
            action()
        assert excinfo.value.code == "ha_api_unavailable"
        assert excinfo.value.status == 502
        assert "版本过低" not in excinfo.value.message

    # 版本文件可读且确实过旧时，仍按版本闸拒绝。
    (config / ".HA_VERSION").write_text("2024.12.0", encoding="utf-8")
    second, _ha2, _config2, _vendor2 = helpers.build_env(tmp_path / "old", version="2024.12.0")
    with pytest.raises(agent_mod.AgentError) as excinfo:
        second.install_bridge(True)
    assert excinfo.value.code == "ha_version_too_old"
    assert excinfo.value.status == 409


# ---------------------------------------------------------------------------
# 前端：Node 行为（严格 JSON / 版本闸 / 隐藏页签懒加载）
# ---------------------------------------------------------------------------

_NODE_SCRIPT = r"""
const fs = require('fs');
const vm = require('vm');
const jsPath = __JS_PATH__;
const source = fs.readFileSync(jsPath, 'utf8');
const needle = 'window.VivoLife = { init: init, refresh: refresh };';
if (source.indexOf(needle) < 0) throw new Error('export anchor missing');
const replacement = 'window.VivoLife = { init: init, refresh: refresh, __test: { request: request, S: S, render: render, init: init, refresh: refresh } };';
const instrumented = source.replace(needle, replacement);

function check(cond, msg) { if (!cond) throw new Error(msg); }
function makeDom(readyState) {
  const root = { innerHTML: '', addEventListener: function () {} };
  const host = { id: '', className: '', hidden: true, addEventListener: function () {},
    querySelector: function () { return null; }, querySelectorAll: function () { return []; } };
  const panel = { hidden: true };
  const doc = {
    readyState: readyState,
    body: { classList: { add: function () {}, remove: function () {} }, appendChild: function () {} },
    activeElement: null,
    getElementById: function (id) {
      if (id === 'vivoRoot') return root;
      if (id === 'vivoPanel') return panel;
      if (id === 'vivoModalRoot') return host;
      return null;
    },
    createElement: function () { return host; },
    addEventListener: function () {}
  };
  return { root: root, host: host, panel: panel, doc: doc };
}
function build(readyState, fetchImpl) {
  const dom = makeDom(readyState);
  const sandbox = {
    window: { location: { pathname: '/local/', origin: 'http://ha.local' }, open: function () {} },
    document: dom.doc,
    console: console,
    setTimeout: setTimeout,
    clearTimeout: clearTimeout,
    AbortController: AbortController,
    fetch: fetchImpl,
    INGRESS_BASE: '/local/',
    showToast: function () {}
  };
  vm.createContext(sandbox);
  vm.runInContext(instrumented, sandbox, { filename: 'vivo-life.js' });
  return { M: sandbox.window.VivoLife.__test, dom: dom };
}
function response(status, body, throwParse) {
  return { ok: status >= 200 && status < 300, status: status, json: function () {
    return throwParse ? Promise.reject(new SyntaxError('Unexpected token <')) : Promise.resolve(body);
  } };
}
function tick(ms) { return new Promise(function (resolve) { setTimeout(resolve, ms || 0); }); }

(async function main() {
  // ---- 1. 2xx 非 JSON / 缺 ok / 200 ok:false 都不能被当成成功 ----
  let current = null;
  const fetchStub = function () { return Promise.resolve(current); };
  const A = build('loading', fetchStub);
  const req = A.M.request;

  current = response(200, null, true);  // 200 HTML（response.json 抛 SyntaxError）
  let code = '', status = 0;
  try { await req('status', { timeout: 1000 }); } catch (e) { code = e.code; status = e.status; }
  check(code === 'invalid_response' && status === 200, '2xx HTML must fail as invalid_response, got ' + code);

  current = response(200, {});
  code = '';
  try { await req('status', { timeout: 1000 }); } catch (e) { code = e.code; }
  check(code === 'invalid_response', '2xx JSON without ok must be rejected');

  current = response(200, { ok: false, error: '业务失败', code: 'business_error' });
  let thrown = null;
  try { await req('status', { timeout: 1000 }); } catch (e) { thrown = e; }
  check(thrown && thrown.code === 'business_error' && thrown.message === '业务失败',
    '2xx ok:false must throw business error');

  current = response(200, { ok: true, value: 1 });
  const good = await req('status', { timeout: 1000 });
  check(good.value === 1, 'valid JSON response must resolve');

  current = response(502, { ok: false, error: '助手错误', code: 'ha_api_error' });
  thrown = null;
  try { await req('status', { timeout: 1000 }); } catch (e) { thrown = e; }
  check(thrown && thrown.code === 'ha_api_error' && thrown.status === 502, 'non-2xx code/status preserved');

  current = response(409, { ok: false, error: '部分', code: 'options_save_incomplete',
    selected: [{ entity_id: 'light.a', name: 'A' }],
    missing: [{ entity_id: 'light.b', name: 'B' }],
    selected_count: 1, missing_count: 1 });
  thrown = null;
  try { await req('options/save', { method: 'POST', body: {}, timeout: 1000 }); } catch (e) { thrown = e; }
  check(thrown && thrown.code === 'options_save_incomplete',
    'incomplete error code attached');
  check(thrown.missing && thrown.missing.length === 1 && thrown.missing[0].entity_id === 'light.b',
    'missing list attached to error');
  check(thrown.selected_count === 1 && thrown.missing_count === 1, 'counts attached to error');

  // ---- 2. 版本闸：通信失败/无版本文件时先显示重试，不谎报版本不支持 ----
  const B = build('loading', fetchStub);
  B.M.S.status = {
    ok: true, enabled: true, ha_version: '', ha_version_ok: false, min_ha_version: '2025.1.0',
    ha_api_ok: false, ha_api_error: 'HA API /config 失败', bridge: { installed: false, entries: [] }
  };
  B.M.render();
  let html = B.dom.root.innerHTML;
  check(html.indexOf('暂时无法确认 Home Assistant 版本') >= 0, 'HA API failure must show comm failure title');
  check(html.indexOf('当前 Home Assistant 版本暂不支持') < 0, 'must not claim version unsupported when version is unknown');
  check(html.indexOf('重试读取状态') >= 0, 'comm failure must offer retry');
  check(html.indexOf('HA API /config 失败') >= 0, 'HA API error detail shown');
  check(html.indexOf('HA 通信失败') >= 0, 'pill shows comm failure');

  B.M.S.status = {
    ok: true, enabled: true, ha_version: '2024.12.0', ha_version_ok: false, min_ha_version: '2025.1.0',
    ha_api_ok: true, ha_api_error: null, bridge: { installed: false, entries: [] }
  };
  B.M.render();
  html = B.dom.root.innerHTML;
  check(html.indexOf('当前 Home Assistant 版本暂不支持') >= 0, 'known old version still shows gate');
  check(html.indexOf('暂时无法确认 Home Assistant 版本') < 0, 'known old version must not show comm failure');

  // ---- 3. 隐藏页签 init 不请求 /status；切到本页 refresh 仍工作 ----
  let calls = 0;
  let lazyBody = null;
  const lazyFetch = function () { calls += 1; return Promise.resolve(lazyBody); };
  lazyBody = response(200, {
    ok: true, enabled: true, ha_version: '2026.10.3', ha_version_ok: true, min_ha_version: '2025.1.0',
    ha_api_ok: true, ha_api_error: null,
    bridge: { installed: false, vendor_available: false, entries: [], config_flow_ready: true }
  });
  const C = build('complete', lazyFetch);  // readyState=complete → 脚本自动 init
  await tick(30);
  check(C.dom.panel.hidden === true, 'precondition: panel hidden');
  check(calls === 0, 'hidden panel init must not request /status, got ' + calls);
  C.dom.panel.hidden = false;              // 模拟 switchTab('vivo') 显示面板后调用 refresh()
  await C.M.refresh();
  await tick(30);
  check(calls === 1, 'refresh after showing the tab still loads status');
  check(C.M.S.status && C.M.S.status.ha_version === '2026.10.3', 'status applied after refresh');

  console.log('OK');
})().catch(function (err) {
  console.error(err && err.stack ? err.stack : String(err));
  process.exit(1);
});
"""


def test_frontend_strict_json_version_gate_and_lazy_init_run_in_node():
    script = _NODE_SCRIPT.replace("__JS_PATH__", json.dumps(str(JS_PATH)))
    stdout = _run_node(script, "vivo-web-fix-probe")
    assert stdout.strip().endswith("OK")


def test_frontend_static_contract_for_new_ux_and_fresh():
    js = JS_PATH.read_text(encoding="utf-8")
    assert "data || { ok: true }" not in js, "不得保留 2xx 空响应成功兜底"
    assert "data.ok !== true" in js
    assert "invalid_response" in js
    # 保存部分成功：有专门错误码、清单卡片与不再说稍后落盘。
    assert "options_save_incomplete" in js
    assert "台未成功" in js
    assert "重新选择设备…" in js
    assert "data-vivo-action=\"reselect\"" in js
    assert "稍后落盘" not in js
    assert "尚未写入磁盘" not in js
    # 用户显式进入绑定/管理同步设备时传 fresh: true。
    assert "body: { entry_id: entry.entry_id, fresh: true }" in js
    # init 隐藏页签懒加载，且仍保留 refresh() 调用供可见页签/switchTab 使用。
    init_fn = js[js.index("function init()"):]
    assert "getElementById('vivoPanel')" in init_fn
    assert "panel.hidden" in init_fn
    assert "refresh();" in init_fn
    # 版本闸先呈现通信错误的分支。
    assert "haVersionUnknownHtml" in js
    assert "haApiUnknown ? haVersionUnknownHtml() : gateHtml()" in js
