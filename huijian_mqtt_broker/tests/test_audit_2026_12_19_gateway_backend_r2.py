"""2026-12-19 后端第二轮复核（G-1 / G-2 / G-3 / G-8）回归。

本批四组都从**生产真实分支**出发，而不是只 mock 外层函数：

- G-1：`ha_bridge.build_snapshot` 异常且冷缓存时回 `empty_snapshot("unavailable")`
  不抛错；云端 `build_home_payload` 必须丢帧、LAN `get_home` 必须静默不回帧
  （v2.5.7 起；v2.5.5 曾是回 error 帧，但小程序 lanErrorText 无该码 ⇒ 心跳弹 toast）。
- G-2：云端 home 的“选帧”无副作用，只有 `_send_json` 成功才提交已发记账；
  发送失败关闭 ws 触发重连，重连后补发同一份目录。
- G-3：home_sync 的 state/registry 回调在 worker 线程只做 `call_soon_threadsafe`
  转发；快照访问、计数/集合修改与调度只在 loop 线程执行。
- G-8：WS `pair` 与服务/按钮共用开始配对状态机，设置 pairing_active /
  gateway_status，取消旧定时器并在超时后恢复。
"""
from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace

import pytest

from custom_components.window_controller_gateway import (
    ha_bridge,
    ha_overview,
    home_sync,
    hub_client,
)
from custom_components.window_controller_gateway.const import (
    DOMAIN,
    GATEWAY_PAIRING_TIMEOUT,
)
from custom_components.window_controller_gateway.hub_client import HubClient
from custom_components.window_controller_gateway.ws_gateway import WsGatewayServer


CATALOG = {
    "devices": [
        {"device_id": "d1", "name": "射灯", "room": "办公室", "domain": "light",
         "entity_id": "light.she_deng", "id": "light.she_deng", "online": True},
    ],
    "scenes": [
        {"id": "scene.guan_ying", "name": "观影", "kind": "scene", "room": "办公室"},
    ],
    "areas": ["办公室"],
}


@pytest.fixture(autouse=True)
def _clean_ha_bridge_cache():
    ha_bridge.clear_cache()
    yield
    ha_bridge.clear_cache()


class _SnapshotState:
    def __init__(self, state):
        self.state = state
        self.entity_id = "light.a"


def _cloud_client(monkeypatch, catalog=None):
    hass = SimpleNamespace(data={})
    client = HubClient([SimpleNamespace(hass=hass)], config_dir=".", base="https://hub.invalid")
    data = catalog if catalog is not None else CATALOG
    monkeypatch.setattr(ha_bridge, "build_snapshot", lambda _h: data)
    return client, hass


# ==================== G-1：unavailable 空目录不得覆盖面板 ====================
class TestUnavailableSnapshotNotBroadcast:
    def test_cloud_home_payload_is_none_on_real_build_snapshot_exception(self, monkeypatch):
        """真走生产 ha_bridge.build_snapshot 的异常分支（不是 mock 它抛错）。"""
        def boom(_hass):
            raise RuntimeError("registry exploded")

        monkeypatch.setattr(ha_overview, "_build_ha_overview", boom)
        hass = SimpleNamespace()
        ha_bridge.clear_cache()
        # 证明我们确实从生产异常分支拿到了 unavailable 空快照
        snap = ha_bridge.build_snapshot(hass, now=1.0)
        assert snap == {"devices": [], "scenes": [], "areas": [], "error": "unavailable"}

        client = HubClient([SimpleNamespace(hass=hass)],
                           config_dir=".", base="https://hub.invalid")
        assert client.build_home_payload() is None, (
            "unavailable 空目录被当正常目录装进 home，云端会清空用户全屋面板")
        assert client._home_for_push() is None

    def test_lan_get_home_returns_none_on_real_build_snapshot_exception(self, monkeypatch):
        def boom(_hass):
            raise RuntimeError("registry exploded")

        monkeypatch.setattr(ha_overview, "_build_ha_overview", boom)
        hass = SimpleNamespace(
            data={DOMAIN: {}},
            config_entries=SimpleNamespace(async_entries=lambda domain: []),
            async_create_task=lambda coro: asyncio.ensure_future(coro),
        )
        ha_bridge.clear_cache()
        assert ha_bridge.build_snapshot(hass, now=1.0).get("error") == "unavailable"
        server = WsGatewayServer(hass, host="127.0.0.1", port=9999, token="tok")

        async def run():
            return await server.handle_json_message('{"cmd":"get_home"}')

        out = asyncio.run(run())
        assert out is None, (
            "unavailable 必须静默不回帧（v2.5.7）：error 帧会被 60s 心跳反复弹 toast")
        assert "devices" not in (out or {}), (
            "unavailable 不得包装成空 home_snapshot 清空客户端")

    def test_cached_last_good_still_served(self, monkeypatch):
        """有 last-good 时，真实构建失败应继续回上一份完整目录（既有降级语义）。"""
        state = {"boom": False}

        def build(_hass):
            if state["boom"]:
                raise RuntimeError("later failure")
            return dict(CATALOG)

        monkeypatch.setattr(ha_overview, "_build_ha_overview", build)
        hass = SimpleNamespace(data={DOMAIN: {}},
                               config_entries=SimpleNamespace(async_entries=lambda d: []))
        ha_bridge.clear_cache()
        assert ha_bridge.build_snapshot(hass, now=1.0)["devices"] == CATALOG["devices"]
        state["boom"] = True
        out = ha_bridge.build_snapshot(
            hass, now=1.0 + ha_bridge.SNAPSHOT_TTL_SECONDS + 1, force=True)
        assert out["devices"] == CATALOG["devices"]

        server = WsGatewayServer(hass, host="127.0.0.1", port=9999, token="tok")

        async def run():
            return await server.handle_json_message('{"cmd":"get_home"}')

        payload = asyncio.run(run())
        assert payload["type"] == "home_snapshot"
        assert payload["devices"] == CATALOG["devices"]
        assert "error" not in payload


# ==================== G-2：选帧无副作用 / 发送成功才记账 ====================
class TestHomePushCommitAfterSend:
    def test_selection_has_no_side_effects_and_commit_records(self, monkeypatch):
        client, hass = _cloud_client(monkeypatch)
        client._home_force = True

        payload = client._home_for_push()
        assert payload is not None
        assert client._home_rev_sent == ""
        assert client._home_sent_at is None
        assert client._home_force is True, "选帧不得清 force"
        assert home_sync.HOME_PUSH_AT_KEY not in (hass.data.get(DOMAIN) or {})

        client._commit_home_pushed(payload)
        assert client._home_rev_sent == payload["rev"]
        assert client._home_sent_at is not None
        assert client._home_force is False
        assert home_sync.HOME_PUSH_AT_KEY in hass.data[DOMAIN]
        assert client._home_for_push() is None

    def test_send_failure_keeps_bookkeeping_and_reconnect_resends(self, monkeypatch):
        client, hass = _cloud_client(monkeypatch)
        monkeypatch.setattr(hub_client, "HUB_STATE_DEBOUNCE_S", 0)
        client._home_force = True
        client.build_state_snapshot = lambda: ([{"sn": "5005A", "gwSn": "GW1"}], True)

        class _WS:
            def __init__(self, fail):
                self.fail = fail
                self.sent = []
                self.closed = 0

            async def send_json(self, payload):
                if self.fail:
                    raise ConnectionError("socket gone")
                self.sent.append(payload)

            async def close(self):
                self.closed += 1

        async def first_round():
            bad = _WS(fail=True)
            client._state_dirty.set()
            task = asyncio.ensure_future(client._flush_loop(bad))
            await asyncio.wait_for(task, 1.0)
            return bad

        bad = asyncio.run(first_round())
        assert bad.closed == 1, "发送失败必须关闭 ws 触发外层重连，不能只是静默退出 flush"
        assert client._home_rev_sent == "", "发送失败不得提前记已发 fingerprint"
        assert client._home_sent_at is None
        assert client._home_force is True, "发送失败必须保留 force，重连才能补发"
        assert home_sync.HOME_PUSH_AT_KEY not in (hass.data.get(DOMAIN) or {})

        async def reconnect_round():
            good = _WS(fail=False)
            client._state_dirty.set()          # _session_once 重连成功后会置位
            task = asyncio.ensure_future(client._flush_loop(good))
            for _ in range(200):
                await asyncio.sleep(0.002)
                if good.sent:
                    break
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            return good

        good = asyncio.run(reconnect_round())
        assert good.sent, "重连后没有补发同一份目录"
        home = good.sent[0].get("home")
        assert home is not None and home["devices"] == CATALOG["devices"]
        assert client._home_rev_sent == home["rev"]
        assert client._home_sent_at is not None
        assert client._home_force is False
        assert home_sync.HOME_PUSH_AT_KEY in hass.data[DOMAIN]

    def test_force_requested_during_send_survives_commit(self, monkeypatch):
        """选帧到提交之间又来了强制推送请求：提交不得清掉新的 force。"""
        client, _hass = _cloud_client(monkeypatch)
        seq = client._home_force_seq
        payload = client._home_for_push()
        assert payload is not None
        client.request_home_push()          # 发送期间用户又操作了一台 HA 设备
        client._commit_home_pushed(payload, force_seq=seq)
        assert client._home_force is True, "发送期间到达的新强制推送请求被提交清掉了"


# ==================== G-3：home_sync 回调整个搬回 loop 线程 ====================
class _FakeTask:
    def __init__(self, done=False):
        self._done = done

    def done(self):
        return self._done


class _SyncHass:
    def __init__(self, loop):
        self.loop = loop
        self.data = {DOMAIN: {}}
        self.is_running = True
        self.created = []

    def async_create_task(self, coro):
        self.created.append(coro)
        coro.close()  # 不留下 never awaited 警告；本组只验调度发生的线程
        return _FakeTask()


class TestHomeSyncLoopAffinity:
    def test_state_callback_from_worker_only_forwards_to_loop(self, monkeypatch):
        snapshot_threads = []

        def fake_snapshot(_hass):
            snapshot_threads.append(threading.get_ident())
            return {"light.a"}

        monkeypatch.setattr(home_sync, "_snapshot_entities", fake_snapshot)

        async def main():
            loop = asyncio.get_running_loop()
            loop_thread_id = threading.get_ident()
            hass = _SyncHass(loop)
            coord = home_sync.HomeSyncCoordinator(hass)
            event = SimpleNamespace(data={
                "entity_id": "light.a",
                "old_state": _SnapshotState("off"),
                "new_state": _SnapshotState("on"),
            })

            errors = []

            def worker():
                try:
                    coord._on_state_changed(event)
                except BaseException as exc:  # noqa: BLE001
                    errors.append(exc)

            thread = threading.Thread(target=worker, name="fake-executor")
            thread.start()
            thread.join(5)
            assert not thread.is_alive()
            assert errors == []
            # 关键：worker 线程没有访问快照、没有改事件计数/集合、没有建任务
            assert snapshot_threads == [], "worker 线程调用了 _snapshot_entities/build_snapshot"
            assert coord._events == 0
            assert coord._batch_domains == set()
            assert hass.created == []

            for _ in range(5):
                await asyncio.sleep(0.01)
            assert snapshot_threads and snapshot_threads[0] == loop_thread_id, (
                "转发后的快照访问必须发生在 loop 线程")
            assert coord._events == 1
            assert coord._batch_domains == {"light"}
            assert len(hass.created) == 1, "loop 线程里应照旧为这次事件排一个推送任务"
            coord._stopping = True

        asyncio.run(main())

    def test_registry_callback_from_worker_only_forwards_to_loop(self, monkeypatch):
        async def main():
            loop = asyncio.get_running_loop()
            hass = _SyncHass(loop)
            coord = home_sync.HomeSyncCoordinator(hass)
            event = SimpleNamespace(data={"action": "create"})

            errors = []

            def worker():
                try:
                    coord._on_registry_changed(event)
                except BaseException as exc:  # noqa: BLE001
                    errors.append(exc)

            thread = threading.Thread(target=worker, name="fake-executor")
            thread.start()
            thread.join(5)
            assert not thread.is_alive()
            assert errors == []
            assert coord._structural_pending is False, "worker 线程改了结构性待推标记"
            assert hass.created == []

            for _ in range(5):
                await asyncio.sleep(0.01)
            assert coord._structural_pending is True
            assert len(hass.created) == 1
            coord._stopping = True

        asyncio.run(main())

    def test_irrelevant_registry_update_still_ignored_when_forwarded(self, monkeypatch):
        async def main():
            loop = asyncio.get_running_loop()
            hass = _SyncHass(loop)
            coord = home_sync.HomeSyncCoordinator(hass)
            event = SimpleNamespace(data={"action": "update", "changes": {"sw_version": "1"}})

            thread = threading.Thread(target=coord._on_registry_changed, args=(event,))
            thread.start()
            thread.join(5)
            for _ in range(5):
                await asyncio.sleep(0.01)
            assert coord._structural_pending is False
            assert hass.created == []
            coord._stopping = True

        asyncio.run(main())


# ==================== G-8：WS pair 走完整配对状态机 ====================
class _DM:
    def __init__(self):
        self.status_calls = []

    async def update_gateway_status(self, status):
        self.status_calls.append(status)


class _GatedDM(_DM):
    def __init__(self):
        super().__init__()
        self.release = asyncio.Event()

    async def update_gateway_status(self, status):
        self.status_calls.append(status)
        await self.release.wait()


class _PairHandler:
    def __init__(self, connected=True, result=True):
        self.gateway_sn = "GW1"
        self.connected = connected
        self.result = result
        self.commands = []
        self.pairing_active = False
        self.pairing_timeout_handle = None
        self.notified = 0
        self.aborted = 0

    async def send_command(self, sn, command, params=None):
        self.commands.append((sn, command))
        return self.result

    def _notify_status_change(self):
        self.notified += 1

    def abort_pairing_if_active(self):
        self.aborted += 1
        if self.pairing_timeout_handle is not None:
            try:
                self.pairing_timeout_handle.cancel()
            except Exception:  # noqa: BLE001
                pass
            self.pairing_timeout_handle = None
        if self.pairing_active:
            self.pairing_active = False
            self._notify_status_change()


class _TimerHandle:
    def __init__(self, delay, callback):
        self.delay = delay
        self.callback = callback
        self.cancelled = False

    def cancel(self):
        self.cancelled = True


class _FakeTimerLoop:
    def __init__(self):
        self.timers = []

    def call_later(self, delay, callback):
        handle = _TimerHandle(delay, callback)
        self.timers.append(handle)
        return handle


class _PairHass:
    def __init__(self, data, timer_loop):
        self.data = {DOMAIN: data}
        self.loop = timer_loop
        self.config_entries = SimpleNamespace(async_entries=lambda domain: [])
        self.tasks = []

    def async_create_task(self, coro):
        task = asyncio.ensure_future(coro)
        self.tasks.append(task)
        return task


def _pair_server(handler, dm, entry_id="e1"):
    entry = {"_setup_complete": True, "gateway_sn": handler.gateway_sn,
             "mqtt_handler": handler, "device_manager": dm, "_bg_tasks": []}
    data = {entry_id: entry}
    timer_loop = _FakeTimerLoop()
    hass = _PairHass(data, timer_loop)
    server = WsGatewayServer(hass, host="127.0.0.1", port=9999, token="tok")
    return server, entry, timer_loop, hass


class TestWsPairStateMachine:
    def test_ws_pair_sets_state_cancels_old_timer_and_recovers_on_timeout(self):
        async def main():
            dm = _DM()
            handler = _PairHandler()
            old_cancelled = []
            old_handle = SimpleNamespace(cancel=lambda: old_cancelled.append(True))
            handler.pairing_timeout_handle = old_handle
            handler.pairing_active = True       # 模拟上一轮成功配对仍在进行
            server, entry, timer_loop, hass = _pair_server(handler, dm)

            out = await server.handle_json_message('{"cmd":"pair","gwSn":"GW1"}')
            assert out == {"type": "pair_ack", "ok": True}
            assert handler.commands == [("GW1", "start_pairing")]
            assert old_cancelled == [True], "WS pair 没有取消旧的配对超时定时器"
            assert handler.pairing_active is True
            assert handler.pairing_timeout_handle is not old_handle
            assert handler.pairing_timeout_handle is not None
            assert handler.pairing_timeout_handle.delay == GATEWAY_PAIRING_TIMEOUT
            assert len(timer_loop.timers) == 1
            assert handler.notified >= 1

            for _ in range(5):
                await asyncio.sleep(0)
            assert dm.status_calls == ["pairing"], (
                "WS pair 没有 update_gateway_status('pairing')")

            # 触发超时回调：必须恢复 pairing_active 与网关状态
            handler.pairing_timeout_handle.callback()
            for _ in range(5):
                await asyncio.sleep(0)
            assert handler.pairing_active is False
            assert handler.pairing_timeout_handle is None
            assert dm.status_calls[-1] == "online"
            assert handler.notified >= 2

        asyncio.run(main())

    def test_ws_pair_failure_cancels_old_timer_and_clears_state(self):
        async def main():
            dm = _DM()
            handler = _PairHandler(result=False)
            old_cancelled = []
            old_handle = SimpleNamespace(cancel=lambda: old_cancelled.append(True))
            handler.pairing_timeout_handle = old_handle
            handler.pairing_active = True
            server, entry, timer_loop, hass = _pair_server(handler, dm)

            out = await server.handle_json_message('{"cmd":"pair","gwSn":"GW1"}')
            assert out == {"type": "pair_ack", "ok": False,
                           "msg": "gateway offline or not registered"}
            assert old_cancelled == [True]
            assert handler.pairing_active is False
            assert handler.pairing_timeout_handle is None
            assert handler.aborted >= 1
            assert timer_loop.timers == [], "发送失败不得挂新的超时定时器"

        asyncio.run(main())

    def test_ws_pair_tracks_status_tasks_in_entry_bg_tasks(self):
        async def main():
            dm = _GatedDM()
            handler = _PairHandler()
            server, entry, timer_loop, hass = _pair_server(handler, dm)

            out = await server.handle_json_message('{"cmd":"pair","gwSn":"GW1"}')
            assert out["ok"] is True
            for _ in range(5):
                await asyncio.sleep(0)
            assert dm.status_calls == ["pairing"]
            assert entry["_bg_tasks"] and not entry["_bg_tasks"][0].done(), (
                "配对状态任务未登记进条目 _bg_tasks（卸载无法取消）")
            dm.release.set()
            for _ in range(5):
                await asyncio.sleep(0)
            assert entry["_bg_tasks"] == [], "状态任务完成后应从 _bg_tasks 自摘"

            dm.release.clear()
            handler.pairing_timeout_handle.callback()
            for _ in range(5):
                await asyncio.sleep(0)
            assert dm.status_calls[-1] == "online"
            assert entry["_bg_tasks"], "超时恢复任务未登记进条目 _bg_tasks"
            dm.release.set()
            for _ in range(5):
                await asyncio.sleep(0)
            assert entry["_bg_tasks"] == []

        asyncio.run(main())

    def test_button_path_uses_same_pairing_state_machine(self):
        from custom_components.window_controller_gateway.gateway import GatewayPairingButton

        async def main():
            dm = _DM()
            handler = _PairHandler()
            entry = {"_setup_complete": True, "gateway_sn": "GW1",
                     "mqtt_handler": handler, "device_manager": dm, "_bg_tasks": []}
            timer_loop = _FakeTimerLoop()
            hass = _PairHass({"e1": entry}, timer_loop)
            button = GatewayPairingButton(hass, dm, handler, "GW1", "网关", "e1")

            await button.async_press()
            assert handler.commands == [("GW1", "start_pairing")]
            assert handler.pairing_active is True
            assert handler.pairing_timeout_handle is not None
            for _ in range(5):
                await asyncio.sleep(0)
            assert dm.status_calls == ["pairing"]
            handler.pairing_timeout_handle.callback()
            for _ in range(5):
                await asyncio.sleep(0)
            assert handler.pairing_active is False
            assert dm.status_calls[-1] == "online"

        asyncio.run(main())
