"""v2.5.0：home_sync 的调度必须线程安全（现场实测 6 小时 14 次丢推送）。

## 为什么有这条钉子

`state_changed` 事件是**同步 fire** 的。当某处（HA 核心的 executor 任务、或
其它集成在 executor 里写状态）改状态时，我们的 `_on_state_changed` 就在那个
worker 线程里跑，于是 `_schedule()` 也在 worker 线程里跑——而
`hass.async_create_task` 只允许在 event loop 线程调用。

HA 2026.12 的实际行为是**报错并丢弃**，不是"悄悄排队"：

    File ".../concurrent/futures/thread.py", line 86, in run
    File ".../home_sync.py", line 196, in _on_state_changed
        self._schedule()
    File ".../home_sync.py", line 204, in _schedule
        self._task = self._hass.async_create_task(self._debounced_push())
    File "/usr/src/homeassistant/homeassistant/core.py", line 870
        frame.report_non_thread_safe_operation("hass.async_create_task")
    → ReportBehavior.ERROR

后果是这次"结构/状态变化推送"静默失效（`_debounced_push` 协程从未 await，
GC 时才补一条 "was never awaited" 警告），用户侧只能等轮询兜底。

现场频次（2026-12-19 抓的 system_log/list）：count=14，
first=2026-12-18T19:29:04Z，last=2026-12-19T01:13:29Z —— 运行期仍在复发，
不是启动期噪音。

## 本条钉子钉什么

1. 在**非 loop 线程**调用 `_schedule()` 时：绝不碰 `async_create_task`，
   而是 `loop.call_soon_threadsafe(self._schedule)` 把自己抛回 loop；
2. 在 **loop 线程**调用时：照旧建任务（合并窗语义不变）；
3. 合并窗已开时：不重复建任务（防抖不能被这次改动破坏）；
4. loop 已关闭（HA 停机）时：丢弃这一帧，不抛异常。
"""
import asyncio
import threading

from custom_components.window_controller_gateway.home_sync import HomeSyncCoordinator


# ── 假件 ────────────────────────────────────────────────────────

class _FakeTask:
    def __init__(self, done=False):
        self._done = done

    def done(self) -> bool:
        return self._done


class _RecordingLoop:
    """假的 loop：只记录 call_soon_threadsafe，不真的跑。"""

    def __init__(self):
        self.scheduled = []

    def call_soon_threadsafe(self, callback, *args):
        self.scheduled.append((callback, args))


class _ClosedLoop:
    def call_soon_threadsafe(self, callback, *args):
        raise RuntimeError("Event loop is closed")


class _FakeHass:
    def __init__(self, loop=None):
        self.loop = loop if loop is not None else _RecordingLoop()
        self.created = []

    def async_create_task(self, coro):
        self.created.append(coro)
        coro.close()  # 别留下 "never awaited" 警告污染测试输出
        return _FakeTask()


def _coordinator(hass):
    """绕过 __init__：_schedule 只依赖 _hass / _stopping / _task 三个字段。"""
    coord = HomeSyncCoordinator.__new__(HomeSyncCoordinator)
    coord._hass = hass
    coord._stopping = False
    coord._task = None
    return coord


# ── 1. 跨线程：不许建任务，必须抛回 loop ────────────────────────
def test_schedule_from_worker_thread_never_creates_task():
    hass = _FakeHass()  # 这个"loop"显然不是当前线程的运行中 loop
    coord = _coordinator(hass)

    errors = []

    def run():
        try:
            coord._schedule()
        except BaseException as exc:  # noqa: BLE001 - 测试要把异常带出来
            errors.append(exc)

    worker = threading.Thread(target=run, name="fake-executor")
    worker.start()
    worker.join(5)

    assert not worker.is_alive(), "worker 线程卡死"
    assert errors == [], "跨线程调度不得抛异常：%r" % (errors,)
    assert hass.created == [], "从 worker 线程直接 async_create_task＝复现 v2.4.9 的缺陷"
    assert len(hass.loop.scheduled) == 1, "必须把自己抛回 loop 一次"
    callback, args = hass.loop.scheduled[0]
    assert callback == coord._schedule, "抛回的必须是 _schedule 本身"
    assert args == ()


# ── 2. loop 线程：照常建任务 ────────────────────────────────────
def test_schedule_inside_event_loop_creates_task():
    async def main():
        hass = _FakeHass(loop=asyncio.get_running_loop())
        coord = _coordinator(hass)
        coord._schedule()
        assert len(hass.created) == 1, "loop 线程里应当建一个推送任务"

    asyncio.run(main())


# ── 3. 合并窗已开：不重复建任务 ─────────────────────────────────
def test_pending_task_absorbs_further_events():
    async def main():
        hass = _FakeHass(loop=asyncio.get_running_loop())
        coord = _coordinator(hass)
        coord._task = _FakeTask(done=False)  # 合并窗已开
        coord._schedule()
        assert hass.created == [], "合并窗内不应再建任务（一次群控只推一帧）"

    asyncio.run(main())


# ── 4. loop 已关闭：丢弃这一帧，不抛 ────────────────────────────
def test_closed_loop_is_dropped_silently():
    hass = _FakeHass()
    hass.loop = _ClosedLoop()
    coord = _coordinator(hass)
    coord._schedule()  # 不抛即通过
    assert hass.created == []


# ── 5. 已经在停：什么都不做 ─────────────────────────────────────
def test_stopping_short_circuits():
    hass = _FakeHass()
    coord = _coordinator(hass)
    coord._stopping = True
    coord._schedule()
    assert hass.created == []
    assert hass.loop.scheduled == []
