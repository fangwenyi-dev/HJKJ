# -*- coding: utf-8 -*-
"""v1.7.28 语音侧修复回归：WS 空闲回收 / 卫星设备树 / MA 404 脱困。

（前端 v2 设置字段级保留与 MA 表单 404 分支另见 test_v1727_voice_web.py 的
v1.7.28 追加用例。）
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

from aiohttp import ClientSession, web
import aiohttp

from core import session as session_mod
from core import ws_server
from core.ha_client import HAClient
from core.executor import Executor


def test_ws_idle_reclaim_timeout_is_configured():
    """服务端按收发活动回收空闲连接（heartbeat 仍为 None，PING 不计入空闲）。"""
    assert ws_server.WS_IDLE_RECV_TIMEOUT_S > 0
    src = (ws_server.__file__ and open(ws_server.__file__, encoding="utf-8").read()) or ""
    assert "autoping=False" in src
    assert "_ws_idle_reaper" in src
    assert "session.last_activity" in src


def test_ws_idle_connection_is_reclaimed(monkeypatch):
    """真实 aiohttp 服务器：0.2s 无帧的空闲连接被服务端摘除，不留 session。"""

    async def scenario():
        settings = {"security.require_token": False, "security.ws_token": ""}
        ctx = SimpleNamespace(settings=settings, sessions=set(), _ws_pending=set(),
                              tts=None, asr=None, pipeline=None, textcnn=None,
                              scenes=None, store=None, firmware=None)
        app = ws_server.make_ws_app(ctx)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        orig = ws_server.WS_IDLE_RECV_TIMEOUT_S
        ws_server.WS_IDLE_RECV_TIMEOUT_S = 0.2
        try:
            async with ClientSession() as s:
                ws = await s.ws_connect(f"http://127.0.0.1:{port}/xiaozhi/v1/llm")
                for _ in range(50):
                    await asyncio.sleep(0.05)
                    if not ctx.sessions:
                        break
                assert not ctx.sessions, "空闲连接超时后必须从 ctx.sessions 摘除"
                # 服务端 handler 返回后 aiohttp 才完成关闭；客户端读一次收 CLOSE 帧
                # 首帧是 llm welcome(settings)，随后应收到服务端 CLOSE
                last = None
                for _ in range(10):
                    msg = await asyncio.wait_for(ws.receive(), timeout=2)
                    last = msg.type
                    if msg.type in (aiohttp.WSMsgType.CLOSE,
                                    aiohttp.WSMsgType.CLOSING,
                                    aiohttp.WSMsgType.CLOSED):
                        break
                assert last in (aiohttp.WSMsgType.CLOSE,
                                aiohttp.WSMsgType.CLOSING,
                                aiohttp.WSMsgType.CLOSED), last
                await ws.close()
        finally:
            ws_server.WS_IDLE_RECV_TIMEOUT_S = orig
            await runner.cleanup()

    asyncio.run(scenario())


def test_ws_protocol_ping_keeps_connection_alive():
    """v1.7.28 反向钉：aiohttp receive_timeout 会被 55s PING 骗过（只等数据帧），
    所以用 last_activity；客户端 PING 必须续命，空闲回收不得误杀正常长连接。"""

    async def scenario():
        settings = {"security.require_token": False, "security.ws_token": ""}
        ctx = SimpleNamespace(settings=settings, sessions=set(), _ws_pending=set(),
                              tts=None, asr=None, pipeline=None, textcnn=None,
                              scenes=None, store=None, firmware=None)
        app = ws_server.make_ws_app(ctx)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        orig = ws_server.WS_IDLE_RECV_TIMEOUT_S
        ws_server.WS_IDLE_RECV_TIMEOUT_S = 0.25
        try:
            async with ClientSession() as s:
                ws = await s.ws_connect(f"http://127.0.0.1:{port}/xiaozhi/v1/llm")
                for _ in range(7):
                    await asyncio.sleep(0.08)
                    await ws.ping()
                assert ctx.sessions, "有 PING 心跳的连接被空闲回收误杀"
                await ws.close()
        finally:
            ws_server.WS_IDLE_RECV_TIMEOUT_S = orig
            await runner.cleanup()

    asyncio.run(scenario())


def test_send_timeout_schedules_ws_close(monkeypatch):
    """发送超时（对端停读）必须启动关闭任务，不让 handler 永远停在 async for。"""

    async def scenario():
        closed = {"v": False}

        class _WS:
            closed = False

            async def send_str(self, x):
                await asyncio.sleep(30)

            async def close(self):
                closed["v"] = True
                self.closed = True

        sess_mod = session_mod
        orig = sess_mod.BaseSession._SEND_TIMEOUT_S
        sess_mod.BaseSession._SEND_TIMEOUT_S = 0.05
        try:
            s = sess_mod.BaseSession.__new__(sess_mod.TtsSession)
            s.ws = _WS()
            s._send_lock = asyncio.Lock()
            s.channel = "tts"
            r = await s.send_json({"x": 1})
            assert r is False
            for _ in range(20):
                await asyncio.sleep(0.01)
                if closed["v"]:
                    break
            assert closed["v"], "发送超时后必须发起 ws.close，回收该会话"
        finally:
            sess_mod.BaseSession._SEND_TIMEOUT_S = orig

    asyncio.run(scenario())


def test_satellite_device_closure_includes_via_device_tree():
    """assist_satellite 设备 + via_device 连通树（含 MA 播放器子设备）。"""
    ent_rows = [{"entity_id": "assist_satellite.huijian_1f04_sat",
                 "device_id": "dev_sat"}]
    device_rows = [
        {"id": "dev_sat", "via_device_id": None},
        {"id": "dev_ma", "via_device_id": "dev_sat"},
        {"id": "dev_lamp", "via_device_id": None},
    ]
    got = HAClient._satellite_device_closure(ent_rows, device_rows)
    assert got == {"dev_sat", "dev_ma"}, got
    # 无 assist_satellite → 空集（零漂移）
    assert HAClient._satellite_device_closure([], device_rows) == set()


def test_core_bulk_view_excludes_satellite_device_tree():
    """core 播报侧同源排除：卫星设备树里的 MA 播放器不进 bulk 计数。"""
    states = {
        "light.lamp": {"state": "on", "attributes": {"friendly_name": "台灯"}},
        "media_player.ma_dup": {"state": "idle",
                                "attributes": {"friendly_name": "卫星播放器"}},
    }
    ha = SimpleNamespace(
        _entity_platform={"media_player.ma_dup": "music_assistant"},
        _entity_device={"light.lamp": "dev_lamp",
                        "media_player.ma_dup": "dev_ma"},
        _entity_area={"light.lamp": "办公室", "media_player.ma_dup": "办公室"},
        _satellite_device_ids={"dev_sat", "dev_ma"},
    )
    view = Executor(ha)._bulk_area_view(states, "办公室")
    assert "dev_ma" in view["sat_devices"], view
    assert "dev_ma" not in view["groups"], view
    assert "dev_lamp" in view["groups"], view
