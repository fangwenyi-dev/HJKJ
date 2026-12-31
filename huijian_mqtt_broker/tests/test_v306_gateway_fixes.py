# -*- coding: utf-8 -*-
"""v3.0.6 网关侧 12 项修复的回归钉（控制时序/令牌/配对/卸载/运行时健康）。

重点回归 v3.0.4→v3.0.5 引入的两处回归：
  1) blocking=True 把慢 handler 的执行时间算进控制回执 → 必须回到 v3.0.4 的
     非阻塞服务调用 + 最多等 state_changed 1.5s；
  2) 共享 WS 令牌反向覆盖首个可用条目的运行令牌 / 休眠旧自定义令牌升级上位。
"""
from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace

from custom_components.window_controller_gateway import (
    config_flow as cf_mod,
    ha_bridge,
    pairing,
    ws_gateway as wsg,
)
from custom_components.window_controller_gateway.const import (
    CONF_WS_GATEWAY_ENABLED,
    CONF_WS_GATEWAY_TOKEN,
    DEFAULT_WS_GATEWAY_TOKEN,
    DOMAIN,
    WS_GATEWAY_SHARED_TOKEN_KEY,
)

ROOT = Path(__file__).resolve().parents[1]
RUNSH = (ROOT / "run.sh").read_text(encoding="utf-8")
PKG = ROOT / "custom_components" / "window_controller_gateway"
INIT_SRC = (PKG / "__init__.py").read_text(encoding="utf-8")
CONFIG_YAML = (ROOT / "config.yaml").read_text(encoding="utf-8")
INGRESS = (ROOT / "ingress.conf").read_text(encoding="utf-8")

SNAPSHOT = {
    "devices": [{"id": "light.a", "entity_id": "light.a", "domain": "light",
                 "online": True}],
    "scenes": [],
    "areas": [],
}


# ── 1. 控制时序（P1 回归）────────────────────────────────────────────

class _Bus:
    def __init__(self):
        self.listeners = []

    def async_listen(self, event_type, cb):
        self.listeners.append(cb)

        def _unsub():
            if cb in self.listeners:
                self.listeners.remove(cb)

        return _unsub

    def fire(self, entity_id):
        for cb in list(self.listeners):
            cb(SimpleNamespace(data={"entity_id": entity_id}))


def test_control_fast_when_service_writes_state_before_return(monkeypatch):
    """v3.0.4 速度：非阻塞提交服务后，控制最多等 state_changed 1.5s。

    v3.0.5 的 blocking=True 会把慢 handler 的完整执行时间算进回执；v3.0.6
    复核回退为 v3.0.4 的非阻塞调用。用一个“handler 2s 后才返回、但状态
    立即变化”的服务，控制必须仍然快速返回。
    """
    monkeypatch.setattr(ha_bridge, "build_snapshot", lambda *a, **k: SNAPSHOT)
    monkeypatch.setattr(ha_bridge, "clear_cache", lambda hass=None: None)
    monkeypatch.setattr(ha_bridge, "STATE_SETTLE_TIMEOUT", 0.8)
    bus = _Bus()
    tasks = []

    class _Services:
        async def async_call(self, domain, service, data, blocking=False):
            assert blocking is False, "必须保持 v3.0.4 的非阻塞服务调用"

            async def slow_handler():
                await asyncio.sleep(0.01)
                bus.fire("light.a")   # 状态先于 handler 返回
                await asyncio.sleep(2.0)   # 模拟慢集成等待设备回执

            tasks.append(asyncio.ensure_future(slow_handler()))
            return None

    hass = SimpleNamespace(services=_Services(), bus=bus, data={})
    async def scenario():
        started = time.monotonic()
        result = await ha_bridge.async_control(hass, "light.a", "on")
        elapsed = time.monotonic() - started
        for task in tasks:
            task.cancel()
        return result, elapsed

    (ok, err), elapsed = asyncio.run(scenario())
    assert (ok, err) == (True, "")
    assert elapsed < 0.25, f"控制被慢 handler 拖住：{elapsed:.2f}s"
    assert bus.listeners == [], "控制结束后必须退订 state_changed 监听"


def test_control_still_waits_for_async_state_change_after_return(monkeypatch):
    """反向：服务返回后才改状态的设备，仍要等到 state_changed 才作废缓存。"""
    monkeypatch.setattr(ha_bridge, "build_snapshot", lambda *a, **k: SNAPSHOT)
    monkeypatch.setattr(ha_bridge, "clear_cache", lambda hass=None: None)
    monkeypatch.setattr(ha_bridge, "STATE_SETTLE_TIMEOUT", 0.5)
    bus = _Bus()

    class _Services:
        async def async_call(self, domain, service, data, blocking=False):
            return None

    async def scenario():
        hass = SimpleNamespace(services=_Services(), bus=bus, data={})
        task = asyncio.create_task(ha_bridge.async_control(hass, "light.a", "on"))
        await asyncio.sleep(0.05)
        bus.fire("light.a")
        return await task

    ok, err = asyncio.run(scenario())
    assert (ok, err) == (True, "")


# ── 2. WS 令牌：运行态只认首个可用条目，共享槽仅作镜像 ────────────────

class _Entry:
    def __init__(self, entry_id, options, disabled_by=None):
        self.entry_id = entry_id
        self.options = dict(options)
        self.disabled_by = disabled_by
        self.data = {}


class _CE:
    def __init__(self, entries):
        self.entries = entries

    def async_entries(self, domain):
        assert domain == DOMAIN
        return list(self.entries)

    def async_update_entry(self, entry, options=None, **kwargs):
        if options is not None:
            entry.options = dict(options)


async def _executor(fn, *args):
    return fn(*args)


def _hass(tmp_path, entries, shared=None):
    data = {DOMAIN: {}}
    if shared is not None:
        data[DOMAIN][WS_GATEWAY_SHARED_TOKEN_KEY] = shared
    return SimpleNamespace(
        data=data,
        config=SimpleNamespace(config_dir=str(tmp_path)),
        config_entries=_CE(entries),
        async_add_executor_job=_executor,
    )


def test_shared_slot_cannot_override_current_entry_token(tmp_path):
    """旧共享自定义令牌不能覆盖当前条目值（v3.0.5 升级 401 根因）。"""
    entries = [
        _Entry("e1", {CONF_WS_GATEWAY_TOKEN: "current-token-1"}),
        _Entry("e2", {CONF_WS_GATEWAY_ENABLED: False,
                      CONF_WS_GATEWAY_TOKEN: "dormant-old-token"}),
    ]
    hass = _hass(tmp_path, entries, shared="dormant-old-token")
    assert wsg.ws_gateway_wanted(hass) == (9001, "current-token-1")
    asyncio.run(wsg._async_migrate_shared_ws_token(hass))
    assert hass.data[DOMAIN][WS_GATEWAY_SHARED_TOKEN_KEY] == "current-token-1"


def test_v305_broken_migration_state_is_repaired_to_first_entry_default(tmp_path):
    """v3.0.5 已把休眠自定义写进共享槽的安装：升级后运行态回到默认并清共享。"""
    entries = [
        _Entry("e1", {}),
        _Entry("e2", {CONF_WS_GATEWAY_ENABLED: False,
                      CONF_WS_GATEWAY_TOKEN: "dormant-old-token"}),
    ]
    hass = _hass(tmp_path, entries, shared="dormant-old-token")
    assert wsg.ws_gateway_wanted(hass) == (9001, DEFAULT_WS_GATEWAY_TOKEN)
    asyncio.run(wsg._async_migrate_shared_ws_token(hass))
    assert WS_GATEWAY_SHARED_TOKEN_KEY not in hass.data[DOMAIN]
    data = json.loads((tmp_path / "window_controller_gateway_data.json")
                      .read_text(encoding="utf-8"))
    assert "ws_gateway_token" not in data


def test_stale_shared_file_after_save_failure_does_not_override_entries(tmp_path):
    """共享盘写失败/滞后：重启仍以条目（首个可用）为准，运行态不回退。"""
    entries = [_Entry("e1", {CONF_WS_GATEWAY_TOKEN: "new-token-1"})]
    hass = _hass(tmp_path, entries, shared="old-token-1")
    assert wsg.ws_gateway_wanted(hass) == (9001, "new-token-1")
    asyncio.run(wsg._async_migrate_shared_ws_token(hass))
    assert hass.data[DOMAIN][WS_GATEWAY_SHARED_TOKEN_KEY] == "new-token-1"


def test_new_config_entry_inherits_current_custom_token(tmp_path):
    entries = [_Entry("e1", {CONF_WS_GATEWAY_TOKEN: "current-token-1"})]
    hass = _hass(tmp_path, entries)
    flow = object.__new__(cf_mod.ConfigFlow)
    flow.hass = hass
    assert flow._ws_entry_options() == {CONF_WS_GATEWAY_TOKEN: "current-token-1"}
    entries[0].options[CONF_WS_GATEWAY_TOKEN] = DEFAULT_WS_GATEWAY_TOKEN
    assert flow._ws_entry_options() is None


def test_saving_inactive_entry_options_does_not_change_active_ws_token(tmp_path):
    """v3.0.6 残留回归：保存非生效条目的选项，不得把它的旧令牌写进生效条目。

    v3.0.4 语义：条目 A 生效（默认令牌），条目 B 只是保存自己的选项，运行态
    仍应是 A 的令牌。旧共享同步会把 B 的 `legacy-token-1` 广播给 A，下一次
    ensure / 入口重载后服务器切令牌，默认令牌客户端全部 401。
    """
    entries = [
        _Entry("e1", {CONF_WS_GATEWAY_ENABLED: True,
                      CONF_WS_GATEWAY_TOKEN: DEFAULT_WS_GATEWAY_TOKEN}),
        _Entry("e2", {CONF_WS_GATEWAY_ENABLED: True,
                      CONF_WS_GATEWAY_TOKEN: "legacy-token-1"}),
    ]
    hass = _hass(tmp_path, entries)
    assert wsg.ws_gateway_wanted(hass) == (9001, DEFAULT_WS_GATEWAY_TOKEN)

    flow = object.__new__(cf_mod.OptionsFlow)
    flow._config_entry = entries[1]
    flow.hass = hass
    captured = {}

    def _create(title="", data=None):
        captured.update(data or {})
        return {"type": "create_entry", "data": data}

    flow.async_create_entry = _create
    flow.async_show_form = lambda **kw: {"type": "form", **kw}
    asyncio.run(flow.async_step_options({
        "discovery_interval": 300,
        "auto_discovery": True,
        "debug_logging": False,
        CONF_WS_GATEWAY_ENABLED: True,
        "ws_gateway_port": 9001,
        CONF_WS_GATEWAY_TOKEN: "legacy-token-1",
    }))

    assert captured[CONF_WS_GATEWAY_TOKEN] == "legacy-token-1"
    assert entries[1].options[CONF_WS_GATEWAY_TOKEN] == "legacy-token-1"
    assert entries[0].options[CONF_WS_GATEWAY_TOKEN] == DEFAULT_WS_GATEWAY_TOKEN, \
        "保存非生效条目不得改动生效条目的令牌"
    assert wsg.ws_gateway_wanted(hass) == (9001, DEFAULT_WS_GATEWAY_TOKEN), \
        "运行态 WS 令牌不得因非生效条目保存选项而切换"


# ── 3. 并发配对：锁串行化，孤儿 timer 不得清掉新会话 ─────────────────

class _PairHandler:
    def __init__(self, gate):
        self.gate = gate
        self.pairing_active = False
        self.pairing_timeout_handle = None
        self.connected = True
        self.gateway_sn = "GATEWAY-1"
        self.sent = 0

    def _notify_status_change(self):
        return None

    async def send_command(self, sn, cmd):
        self.sent += 1
        await self.gate.wait()
        return True


def test_concurrent_pairing_does_not_leave_orphan_timer():
    async def scenario():
        gate = asyncio.Event()
        h = _PairHandler(gate)
        hass = SimpleNamespace(data={DOMAIN: {}}, loop=asyncio.get_running_loop())
        a = asyncio.create_task(pairing.begin_pairing(hass, h, duration=0.15))
        b = asyncio.create_task(pairing.begin_pairing(hass, h, duration=0.15))
        await asyncio.sleep(0.02)
        gate.set()
        await asyncio.gather(a, b)
        c = asyncio.create_task(pairing.begin_pairing(hass, h, duration=0.5))
        await c
        await asyncio.sleep(0.25)
        assert h.pairing_active is True, "并发配对留下的孤儿 timer 提前清掉了新会话"
        await asyncio.sleep(0.35)
        assert h.pairing_active is False, "新会话自己的 timer 应收尾"

    asyncio.run(scenario())


# ── 4. 运行时/发布面配置钉（卸载、健康、DNS 兜底、共享设备）─────────

def test_unload_failure_does_not_detach_home_sync():
    """v3.0.6：只有 unload_successful 才通知 home_sync 摘条目。"""
    body = INIT_SRC.split("async def async_unload_entry", 1)[1]
    body = body.split("async def async_update_options", 1)[0]
    assert ("if unload_successful:\n        try:\n"
            "            from .home_sync import async_note_entry_unloaded") in body
    assert "await async_note_entry_unloaded(hass, entry_id)" in body


def test_watchdog_uses_application_health_endpoint_and_probe():
    assert "watchdog: http://[HOST]:10998/healthz" in CONFIG_YAML
    assert "location = /healthz" in INGRESS
    assert "try_files /broker_healthy @broker_unhealthy;" in INGRESS
    assert "broker_healthy" in RUNSH
    assert 'mosquitto_pub -h 127.0.0.1 -p "${MQTT_PORT}"' in RUNSH
    # 探活必须用 QoS1（拿到 broker PUBACK 才算事件循环处理了，QoS0 写进内核缓冲即成功）
    assert '-m "health" -q 1' in RUNSH
    assert "BROKER_PROBE_FAILS" in RUNSH and "kill -TERM" in RUNSH


def test_supervisor_ip_fallback_is_exported_to_all_ha_api_agents():
    for var in ("APPLE_HOME_HA_API", "ONECONNECT_HA_API", "TUYA_HA_API",
                "VIVO_HA_API", "HUIJIAN_HA_API"):
        assert f'export {var}="http://${{SUPERVISOR_HOST}}/core/api"' in RUNSH, var
    # 计算顺序：先定 SUPERVISOR_HOST，再 export，再启动四个助手
    assert RUNSH.index('SUPERVISOR_HOST="supervisor"') < RUNSH.index("export APPLE_HOME_HA_API")
    assert RUNSH.index("export APPLE_HOME_HA_API") < RUNSH.index(
        "python3 /usr/bin/oneconnect_bridge_agent.py")


def test_shared_entry_removal_preserves_other_entry_children():
    body = INIT_SRC.split("async def async_remove_entry", 1)[1]
    assert "shared_parent = bool(entry_ids - {entry.entry_id})" in body
    assert "child_shared = bool(child_entry_ids - {entry.entry_id})" in body
    assert "if child_shared:" in body
    # 共享子设备保留，不作整删
    seg = body.split("if child_shared:", 1)[1][:500]
    assert "continue" in seg


def test_runtime_ws_token_source_is_entries_not_shared():
    """运行态不得再优先读共享槽；共享只作镜像/继承。"""
    body = (PKG / "ws_gateway.py").read_text(encoding="utf-8")
    wanted = body.split("def ws_gateway_wanted", 1)[1].split("\nasync def async_ensure_ws_gateway", 1)[0]
    assert "_get_shared_ws_token" not in wanted
    assert "options.get(CONF_WS_GATEWAY_TOKEN, DEFAULT_WS_GATEWAY_TOKEN)" in wanted
