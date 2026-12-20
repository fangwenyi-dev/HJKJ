"""2026-12-20：LAN `get_home` 目录不可用时**静默不回帧**（v2.5.7）。

现场体验缺陷：`build_snapshot` 不可用时旧实现回 `{"type":"error","msg":"home
unavailable"}`，而小程序 `lanErrorText` 表没收录该码 ⇒ 每次 60s 心跳都弹一次
英文 toast「网关错误（home unavailable）」。

修法：`_home_snapshot_payload()` 不可用时返回 None；`_session` 的发送口是
`if resp is not None`，于是**一个帧都不发**，客户端保留既有目录、等下一轮心跳
重试。`_push_home_snapshot` 同样跳过 None（两条出口口径一致）。

本文件钉住三件事：
1. 真·异常分支（`_build_ha_overview` 抛错 → `empty_snapshot("unavailable")`）
   下 `handle_json_message` 回 None；
2. **走真 `_session` 读取循环**，断言 `send_str` 一次都没被调用（不是只测返回值）；
3. 真·空房子（无 error）照常回空 `home_snapshot`——不能把"新装用户看不到刷新"
   当成修复。
"""
from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace

import pytest

from custom_components.window_controller_gateway import ha_bridge, ha_overview
import custom_components.window_controller_gateway.ws_gateway as wg
from custom_components.window_controller_gateway.const import DOMAIN
from custom_components.window_controller_gateway.ws_gateway import WsGatewayServer


CATALOG = {
    "devices": [
        {"device_id": "d1", "name": "射灯", "room": "办公室", "domain": "light",
         "entity_id": "light.she_deng", "id": "light.she_deng", "online": True},
    ],
    "scenes": [],
    "areas": ["办公室"],
}


@pytest.fixture(autouse=True)
def _clean_cache():
    ha_bridge.clear_cache()
    yield
    ha_bridge.clear_cache()


# ── 假件 ────────────────────────────────────────────────────────────────

class _FakeWS:
    """按脚本吐帧的假连接：记录所有出站帧（与 test_v184_ws_renewal 同形制）。"""

    def __init__(self, script):
        self._script = list(script)
        self._i = 0
        self.closed = False
        self.sent = []

    async def receive(self):
        await asyncio.sleep(0)
        item = self._script[min(self._i, len(self._script) - 1)]
        self._i += 1
        return item

    async def send_str(self, text):
        self.sent.append(text)

    async def close(self):
        self.closed = True


def _msg(type_, data=None):
    return SimpleNamespace(type=type_, data=data)


def _hass():
    return SimpleNamespace(
        data={DOMAIN: {}},
        config_entries=SimpleNamespace(async_entries=lambda domain: []),
        async_create_task=lambda coro, **kw: asyncio.ensure_future(coro),
    )


def _server(hass=None):
    return WsGatewayServer(hass or _hass(), host="127.0.0.1", port=9999, token="tok12345")


def _drive_session(server, ws):
    """跑一轮真读取循环直到脚本里的 CLOSE 帧（不会留后台任务）。"""
    asyncio.run(server._session(ws))


def _unavailable_build(hass, now=None, force=False):
    return ha_bridge.empty_snapshot("unavailable")


# ── 1. payload 层：不可用 → None（不再是 error 帧） ─────────────────────

def test_payload_is_none_for_real_unavailable_branch(monkeypatch):
    """真走生产异常分支（不是直接 mock 返回值）。"""
    def boom(_hass):
        raise RuntimeError("registry exploded")

    monkeypatch.setattr(ha_overview, "_build_ha_overview", boom)
    server = _server()
    assert ha_bridge.build_snapshot(server.hass, now=1.0).get("error") == "unavailable"
    assert server._home_snapshot_payload() is None


def test_payload_is_none_for_error_snapshot_with_other_reason(monkeypatch):
    monkeypatch.setattr(ha_bridge, "build_snapshot",
                        lambda hass, now=None: {"devices": [], "scenes": [],
                                                "areas": [], "error": "timeout"})
    assert _server()._home_snapshot_payload() is None


def test_payload_is_none_for_non_dict_snapshot(monkeypatch):
    monkeypatch.setattr(ha_bridge, "build_snapshot", lambda hass, now=None: None)
    assert _server()._home_snapshot_payload() is None


def test_real_empty_house_still_returns_empty_home_snapshot(monkeypatch):
    monkeypatch.setattr(ha_bridge, "build_snapshot",
                        lambda hass, now=None: {"devices": [], "scenes": [], "areas": []})
    payload = _server()._home_snapshot_payload()
    assert payload is not None
    assert payload["type"] == "home_snapshot"
    assert payload["devices"] == [] and payload["scenes"] == [] and payload["areas"] == []
    assert "error" not in payload


# ── 2. 发送路径：真 `_session` 下一帧都不发（不只是返回值） ─────────────

def test_get_home_unavailable_sends_no_frame_at_all(monkeypatch):
    """核心金标：不可用时 send_str 一次都不许调（旧实现会发 error 帧）。"""
    monkeypatch.setattr(ha_bridge, "build_snapshot", _unavailable_build)
    server = _server()
    ws = _FakeWS([
        _msg(wg.WSMsgType.TEXT, '{"cmd":"get_home"}'),
        _msg(wg.WSMsgType.CLOSE, None),
    ])
    _drive_session(server, ws)
    assert ws.sent == [], f"不可用仍发了帧（会弹 toast / 清目录）：{ws.sent}"


def test_get_home_unavailable_then_other_commands_still_answered(monkeypatch):
    """静默只针对 get_home：同一会话里 ping 等命令照常回（协议面不变）。"""
    monkeypatch.setattr(ha_bridge, "build_snapshot", _unavailable_build)
    server = _server()
    ws = _FakeWS([
        _msg(wg.WSMsgType.TEXT, '{"cmd":"get_home"}'),
        _msg(wg.WSMsgType.TEXT, '{"cmd":"ping"}'),
        _msg(wg.WSMsgType.CLOSE, None),
    ])
    _drive_session(server, ws)
    assert len(ws.sent) == 1, ws.sent
    assert '"pong"' in ws.sent[0]
    assert "home_snapshot" not in ws.sent[0] and "error" not in ws.sent[0]


def test_get_home_true_empty_house_still_sends_a_frame(monkeypatch):
    """真·空房子必须照发空目录（否则新装用户永远看不到刷新）。"""
    monkeypatch.setattr(ha_bridge, "build_snapshot",
                        lambda hass, now=None: {"devices": [], "scenes": [], "areas": []})
    server = _server()
    ws = _FakeWS([
        _msg(wg.WSMsgType.TEXT, '{"cmd":"get_home"}'),
        _msg(wg.WSMsgType.CLOSE, None),
    ])
    _drive_session(server, ws)
    assert len(ws.sent) == 1, ws.sent
    assert '"home_snapshot"' in ws.sent[0]
    assert '"devices":[]' in ws.sent[0]


def test_get_home_healthy_still_sends_catalog(monkeypatch):
    monkeypatch.setattr(ha_bridge, "build_snapshot", lambda hass, now=None: dict(CATALOG))
    server = _server()
    ws = _FakeWS([
        _msg(wg.WSMsgType.TEXT, '{"cmd":"get_home"}'),
        _msg(wg.WSMsgType.CLOSE, None),
    ])
    _drive_session(server, ws)
    assert len(ws.sent) == 1, ws.sent
    assert "射灯" in ws.sent[0] and '"home_snapshot"' in ws.sent[0]


# ── 3. 主动推送：不可用同样不出帧 ───────────────────────────────────────

def test_push_home_snapshot_skips_broadcast_when_unavailable(monkeypatch):
    monkeypatch.setattr(ha_bridge, "build_snapshot", _unavailable_build)
    served = []

    class _Srv:
        _stopping = False
        _clients = {"c1": object()}
        _bg_tasks = set()
        hass = _hass()

        async def _broadcast(self, payload):
            served.append(payload)

    srv = _Srv()
    srv._home_snapshot_payload = lambda: WsGatewayServer._home_snapshot_payload(srv)
    WsGatewayServer._push_home_snapshot(srv)
    assert served == [], "不可用仍广播了帧（客户端会清空全屋面板）"


def test_push_home_snapshot_none_payload_does_not_crash(monkeypatch):
    """回归：payload 为 None 时旧代码 `payload.get(...)` 会 AttributeError。"""
    class _Srv:
        _stopping = False
        _clients = {"c1": object()}
        _bg_tasks = set()
        hass = _hass()

        async def _broadcast(self, payload):  # pragma: no cover - 不应被调用
            raise AssertionError("不可用时不该广播")

    srv = _Srv()
    srv._home_snapshot_payload = lambda: None
    WsGatewayServer._push_home_snapshot(srv)  # 不抛即通过


# ── 4. 日志限频：心跳重试不得刷屏 ───────────────────────────────────────

def test_unavailable_warning_is_throttled(monkeypatch, caplog):
    monkeypatch.setattr(ha_bridge, "build_snapshot", _unavailable_build)
    server = _server()
    with caplog.at_level(logging.WARNING, logger=wg.__name__):
        for _ in range(5):
            assert server._home_snapshot_payload() is None
    records = [r for r in caplog.records if "全屋目录不可用" in r.getMessage()]
    assert len(records) == 1, (
        f"60s 心跳会反复触发，warning 必须节流（实际 {len(records)} 条）")
