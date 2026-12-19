"""2026-12-19 第二轮复核 X-1：重连首帧必带当前权威全屋目录。

hub 的 home 只在内存，重启/重部署后会丢；本机的 `_home_rev_sent/_home_sent_at`
跨 WS 重连保留，若内容没变且还在 60s 合并窗内，重连首帧不会带 home，新客户端
的 snapshot.home 为 null，最长要等 600s 整发窗口才能恢复。

修复：每次 `_session_once` 真正建起 WS 会话后清空“已发”选帧记账，让该连接第一帧
按 first 判据必带 home；提交仍然只在 `_send_json` 成功之后发生。这组测试全部走
真实 `_session_once` + `_flush_loop` 路径（假 WS/假 session），不mock 掉首帧逻辑。
"""
from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

from custom_components.window_controller_gateway import ha_bridge, home_sync, hub_client
from custom_components.window_controller_gateway.const import DOMAIN
from custom_components.window_controller_gateway.hub_client import HubClient


CATALOG = {
    "devices": [
        {"device_id": "d1", "name": "射灯", "room": "办公室", "domain": "light",
         "entity_id": "light.she_deng", "id": "light.she_deng", "online": True,
         "on": False, "level": 0},
    ],
    "scenes": [{"id": "scene.guan_ying", "name": "观影", "kind": "scene", "room": "办公室"}],
    "areas": ["办公室"],
}

UNAVAILABLE = {"devices": [], "scenes": [], "areas": [], "error": "unavailable"}


class _FakeWS:
    """记录出站帧；close() 结束接收循环（相当于对端断线/发送失败后关连接）。"""

    def __init__(self, *, fail_state_send=False):
        self.sent = []
        self.fail_state_send = fail_state_send
        self.closed = asyncio.Event()

    async def send_json(self, payload):
        if self.fail_state_send and payload.get("t") == "state":
            raise ConnectionError("socket gone")
        self.sent.append(payload)

    async def close(self):
        self.closed.set()

    def __aiter__(self):
        async def gen():
            await self.closed.wait()
            if False:  # pragma: no cover - 让 gen 成为异步生成器
                yield None
        return gen()


class _FakeCM:
    def __init__(self, ws):
        self.ws = ws

    def __await__(self):
        async def _get():
            return self

        return _get().__await__()

    async def __aenter__(self):
        return self.ws

    async def __aexit__(self, *exc):
        return False


class _FakeSession:
    def __init__(self, wss):
        self._wss = list(wss)
        self.closed = False

    def ws_connect(self, url, headers=None, heartbeat=None):  # noqa: ARG002
        assert self._wss, "测试没有为这次连接准备 WS 替身"
        return _FakeCM(self._wss.pop(0))

    async def close(self):
        self.closed = True


async def _wait_until(predicate, *, what="条件", timeout=2.0):
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() >= deadline:
            raise AssertionError("等待超时：" + what)
        await asyncio.sleep(0.002)


def _state_frames(ws):
    return [p for p in ws.sent if p.get("t") == "state"]


def _make_client(monkeypatch, tmp_path, wss):
    hass = SimpleNamespace(data={})
    manager = SimpleNamespace(hass=hass, gateway_sn="GW1")
    client = HubClient(
        [manager], config_dir=str(tmp_path), base="https://hub.invalid",
        session=_FakeSession(wss))
    # 用现成身份直连；绑定码未过期，免得 keepalive 的换码 HTTP 干扰本组测试。
    client.instance_id = "inst-1"
    client._secret = "s" * 32
    client.bind_code = "123456"
    client._bind_code_at = time.time()
    client._bind_code_ttl_s = 3600
    monkeypatch.setattr(hub_client, "HUB_STATE_DEBOUNCE_S", 0)
    monkeypatch.setattr(hub_client, "HUB_KEEPALIVE_S", 3600)
    monkeypatch.setattr(ha_bridge, "build_snapshot", lambda _h: CATALOG)
    client.build_state_snapshot = lambda: ([{"sn": "5005A", "gwSn": "GW1"}], True)
    return client, hass


async def _open_session(client, ws, *, until):
    """起一条真实 `_session_once`，等它推进到 until 成立的时刻。"""
    task = asyncio.ensure_future(client._session_once())
    await _wait_until(until, what="session 首帧")
    return task


async def _close_session(task, ws):
    ws.closed.set()
    await asyncio.wait_for(task, 1.0)


class TestReconnectFirstFrameCarriesHome:
    def test_same_rev_same_window_first_frame_has_home_then_throttles_again(
            self, monkeypatch, tmp_path):
        async def run():
            ws1, ws2 = _FakeWS(), _FakeWS()
            client, _hass = _make_client(monkeypatch, tmp_path, [ws1, ws2])

            t1 = await _open_session(client, ws1, until=lambda: _state_frames(ws1))
            first1 = _state_frames(ws1)[0]
            assert "home" in first1, "首次连接首帧就应带目录（初始 first 语义）"
            rev = first1["home"]["rev"]
            await _wait_until(lambda: client._home_rev_sent == rev,
                              what="首次连接提交 home 记账")
            committed_at = client._home_sent_at
            assert committed_at is not None
            await _close_session(t1, ws1)

            # 关键前置：内容指纹相同且仍远在 60s 合并窗以内（旧实现在这里丢了 home）。
            assert client._home_rev_sent == rev
            assert time.monotonic() - committed_at < hub_client.HUB_HOME_MIN_INTERVAL_S

            t2 = await _open_session(client, ws2, until=lambda: _state_frames(ws2))
            first2 = _state_frames(ws2)[0]
            assert "home" in first2, "重连后同 rev 首帧必须补带一次全屋目录（X-1）"
            assert first2["home"]["rev"] == rev
            assert first2["home"]["devices"] == CATALOG["devices"]
            await _wait_until(
                lambda: client._home_rev_sent == rev
                and client._home_sent_at != committed_at,
                what="重连首帧提交 home 记账")

            # 同一连接的第二帧（同 rev、同时间窗）必须恢复节流，不能次次都带。
            assert client._home_for_push() is None, (
                "新会话只应放开第一帧，第二帧应按正常节流返回 None")
            client._state_dirty.set()
            await _wait_until(lambda: len(_state_frames(ws2)) >= 2,
                              what="同一连接的第二帧 state")
            assert "home" not in _state_frames(ws2)[1], (
                "同会话首帧之后的同 rev 帧必须继续节流")
            await _close_session(t2, ws2)

        asyncio.run(run())

    def test_every_reconnect_first_frame_carries_home(self, monkeypatch, tmp_path):
        async def run():
            wss = [_FakeWS() for _ in range(4)]
            client, _hass = _make_client(monkeypatch, tmp_path, wss)
            revs = []
            for i, ws in enumerate(wss, start=1):
                task = await _open_session(client, ws, until=lambda ws=ws: _state_frames(ws))
                first = _state_frames(ws)[0]
                assert "home" in first, "第 %d 次连接首帧没带 home（X-1 回潮）" % i
                revs.append(first["home"]["rev"])
                # 等这一条连接自己的提交完成（会话打开时已清空旧记账）。
                await _wait_until(
                    lambda: client._home_sent_at is not None and client._home_rev_sent,
                    what="第 %d 次连接提交 home" % i)
                await _close_session(task, ws)
                # 立刻重连：仍远在 60s 合并窗内，且内容 rev 一直没变。
                assert time.monotonic() - client._home_sent_at < (
                    hub_client.HUB_HOME_MIN_INTERVAL_S)
            assert len(set(revs)) == 1, "内容没变，rev 必须相同（本测试前提）"
            assert client._home_for_push() is None, "连接结束后稳态帧仍须节流"

        asyncio.run(run())

    def test_send_failure_does_not_commit_and_next_reconnect_resends(
            self, monkeypatch, tmp_path):
        async def run():
            ws1, bad, ws3 = _FakeWS(), _FakeWS(fail_state_send=True), _FakeWS()
            client, hass = _make_client(monkeypatch, tmp_path, [ws1, bad, ws3])

            t1 = await _open_session(client, ws1, until=lambda: _state_frames(ws1))
            assert "home" in _state_frames(ws1)[0]
            rev = _state_frames(ws1)[0]["home"]["rev"]
            await _wait_until(lambda: client._home_rev_sent == rev,
                              what="首次连接提交")
            await _close_session(t1, ws1)
            assert home_sync.HOME_PUSH_AT_KEY in hass.data[DOMAIN]

            # 新会话：首帧发送失败 ⇒ 关闭连接、记账不得提交（尽管打开时已清零）。
            t2 = asyncio.ensure_future(client._session_once())
            await asyncio.wait_for(t2, 1.0)
            assert bad.sent == [], "失败帧不得出现在已发送列表"
            assert bad.closed.is_set(), "发送失败必须关闭 ws 触发外层重连"
            assert client._home_sent_at is None, "发送失败不得提交发送时刻"
            assert client._home_rev_sent == "", "发送失败不得提交已发指纹"
            assert client._home_for_push() is not None, (
                "发送失败后下一帧仍应选中同一份目录（未提交）")

            # 再建一条新会话：首帧必须真的带上 home，成功后照常提交。
            t3 = await _open_session(client, ws3, until=lambda: _state_frames(ws3))
            first3 = _state_frames(ws3)[0]
            assert "home" in first3, "发送失败后的重连首帧必须补发 home"
            assert first3["home"]["rev"] == rev
            await _wait_until(lambda: client._home_rev_sent == rev,
                              what="重连首帧成功提交")
            assert client._home_sent_at is not None
            assert home_sync.HOME_PUSH_AT_KEY in hass.data[DOMAIN]
            await _close_session(t3, ws3)

        asyncio.run(run())

    def test_home_unavailable_is_not_sent_on_reconnect_and_later_recovers(
            self, monkeypatch, tmp_path):
        async def run():
            ws1, ws2 = _FakeWS(), _FakeWS()
            client, _hass = _make_client(monkeypatch, tmp_path, [ws1, ws2])

            t1 = await _open_session(client, ws1, until=lambda: _state_frames(ws1))
            assert "home" in _state_frames(ws1)[0]
            await _wait_until(lambda: client._home_sent_at is not None,
                              what="首次连接提交")
            await _close_session(t1, ws1)

            # 重连首帧时 home 构建不可用：必须丢帧而不是带空目录。
            monkeypatch.setattr(ha_bridge, "build_snapshot", lambda _h: UNAVAILABLE)
            t2 = await _open_session(client, ws2, until=lambda: _state_frames(ws2))
            first2 = _state_frames(ws2)[0]
            assert "home" not in first2, "unavailable 不得包装成空 home 清空云端目录"
            assert client._home_for_push() is None
            assert client._home_sent_at is None and client._home_rev_sent == "", (
                "不带 home 的帧不得消耗首帧额度/提交已发记账")

            # 同一会话里目录恢复：因为首帧没提交，下一帧仍应补带权威目录。
            monkeypatch.setattr(ha_bridge, "build_snapshot", lambda _h: CATALOG)
            client._state_dirty.set()
            await _wait_until(lambda: len(_state_frames(ws2)) >= 2,
                              what="目录恢复后的下一帧")
            second2 = _state_frames(ws2)[1]
            assert "home" in second2 and second2["home"]["devices"] == CATALOG["devices"]
            await _wait_until(lambda: client._home_rev_sent == second2["home"]["rev"],
                              what="恢复后的 home 提交")
            await _close_session(t2, ws2)

        asyncio.run(run())
