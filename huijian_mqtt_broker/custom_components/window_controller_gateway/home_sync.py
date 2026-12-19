"""全屋目录的就近推送（v2.4.0）：HA 侧状态变化不用等轮询。

根因（2026-12-17 端到端审计）：两条通道对「不是小程序发起」的变化都只能靠轮询拉——
局域网靠 60s 心跳里的 `get_home`，云通道靠 state 帧搭车（而 state 帧只在 **LoRa 子设备
变化** 或 **5 分钟保活** 时才发），再叠加 `HUB_HOME_MIN_INTERVAL_S=60` 合并窗与 20s
快照缓存。于是在 HA App / 语音 / 自动化里改了灯，小程序最长要等 60s（局域网）到
5 分钟（云）才看见；场景的过渡态更是永远停在中间值。

修法：常驻监听 `state_changed`，只对**状态字符串真的变了**且**域在可展示面内**的事件
触发；防抖 0.6s、最小间隔 2s 后作废快照缓存并：
  · 局域网：给已连客户端广播一帧 `home_snapshot`（本地动作，零成本）；
  · 云：把 `HubClient._home_force` 置位 + 标脏，搭**下一帧既有 state 上行**走掉。

v2.4.7 补上**结构性变化**这一半：新建设备 / 新建区域 / 设备换房间 / 重命名**都不会
发 `state_changed`**，只发注册表事件。此前 home_sync 只订 `state_changed`，且要求
实体已经在这份目录里 ⇒ "刚加的设备"第一条状态被这条筛掉，等于**没有推送路径**，
只能等定时轮询（局域网 60s、云 60s~5 分钟）。现在同时监听设备/区域/实体注册表事件，
命中结构字段就推一帧。

成本纪律（用户 2026-12-17 明确要求，改本文件前必读）：
  **本模块不产生任何新的 hub 调用**。它只做两件事——让已有的 state 帧早一帧发出、
  让局域网多广播一帧。不新增长连、不新增 HTTP、不新增小程序计费次数；
  传感器（sensor）与属性级变化（媒体进度/音量/灯亮度滑杆中间态）一律忽略，
  避免把上行打成刷屏。
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Optional, Set

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

HOME_SYNC_KEY = "_home_sync"
HOME_PUSH_AT_KEY = "_home_push_at"

# 合并窗：一次群控（场景/自动化同时改 8 个灯）只推一帧。
HOME_SYNC_DEBOUNCE_S = 0.6
# 最小推送间隔：防"手动连点/自动化抖动"把上行打成流水。
HOME_SYNC_MIN_INTERVAL_S = 2.0
# 场景过渡态的补推延迟（灯渐亮 1-2s 才到位）。
HOME_SYNC_FOLLOWUP_S = 1.5

# 会触发推送的域 = 面板上"能看出开了/关了/位置变了"的那些。
# 刻意**不含** sensor：读数（功率/温度）每几秒一跳，推它只会把上行口打满，
# 而卡片上的读数本来也不是决策依据（下一轮心跳自然带上）。
PUSH_DOMAINS: frozenset = frozenset({
    "light", "switch", "cover", "lock", "fan", "climate", "media_player",
    "input_boolean", "button", "input_button", "scene", "script",
    "alarm_control_panel", "valve", "humidifier", "vacuum", "water_heater",
    "siren", "select", "number", "input_number", "input_select", "input_text",
    "counter", "timer", "binary_sensor",
})

# 云侧额外收紧：只让"能控制的东西"触发 hub 那一帧。
# 感应器（尤其人体移动）可能几秒一跳，推它等于拿云通道的带宽换一个不决策的读数；
# 局域网广播是本地动作，不受这条限制（人体/门磁在手机上照样即时刷新）。
CLOUD_PUSH_SKIP_DOMAINS: frozenset = frozenset({"binary_sensor"})

# v2.4.7：结构性变化走注册表事件（这些变化**不发 state_changed**）。
REGISTRY_EVENTS: tuple = (
    "device_registry_updated",
    "area_registry_updated",
    "entity_registry_updated",
)
# 注册表 update 里会改变"目录内容"的字段；其余（sw_version / 图标 / 配置项）
# 不值得刷一帧，否则集成升级一次就把上行打满。
STRUCTURAL_CHANGES: frozenset = frozenset({
    "area_id", "areas", "name", "name_by_user", "disabled_by",
    "entity_category", "device_id", "entities",
})


def note_home_pushed(hass) -> None:
    """记下"刚刚推过一帧目录"，供合并窗判定（别的模块推完也调这里）。"""
    try:
        hass.data.setdefault(DOMAIN, {})[HOME_PUSH_AT_KEY] = time.monotonic()
    except Exception:  # noqa: BLE001 - 记账失败不该影响推送本身
        pass


def _last_pushed_at(hass) -> float:
    try:
        return float((hass.data.get(DOMAIN) or {}).get(HOME_PUSH_AT_KEY) or 0.0)
    except Exception:  # noqa: BLE001
        return 0.0


def _snapshot_entities(hass) -> Set[str]:
    """这份目录里"真的会出现"的 entity 集合；构建失败就当没有（不推）。"""
    try:
        from .ha_bridge import allowed_entities, build_snapshot

        return allowed_entities(build_snapshot(hass))
    except Exception:  # noqa: BLE001 - 增强面，不许打穿 HA 事件循环
        return set()


class HomeSyncCoordinator:
    """把 HA 的 state_changed 收敛成"偶尔一帧目录"。"""

    def __init__(self, hass):
        self._hass = hass
        self._unsub = None
        self._registry_unsubs: list = []
        self._task: Optional[asyncio.Task] = None
        self._stopping = False
        self._followup: Optional[asyncio.Task] = None
        self._events = 0
        self._batch_domains: Set[str] = set()
        self._structural_pending = False

    # ── 生命周期 ─────────────────────────────────────────────
    async def async_start(self) -> None:
        if self._unsub is not None:
            return
        self._stopping = False
        self._unsub = self._hass.bus.async_listen(
            "state_changed", self._on_state_changed)
        # v2.4.7：结构性变化只能从注册表事件得知（新建区域甚至连实体都没有）。
        for event_type in REGISTRY_EVENTS:
            try:
                self._registry_unsubs.append(
                    self._hass.bus.async_listen(
                        event_type, self._on_registry_changed))
            except Exception as e:  # noqa: BLE001 - 增强面，缺事件总线也只降级
                _LOGGER.debug("注册表事件订阅失败(%s): %s", event_type, e)

    async def async_stop(self) -> None:
        self._stopping = True
        if self._unsub is not None:
            try:
                self._unsub()
            except Exception:  # noqa: BLE001 - 退订失败不该拦停机
                pass
            self._unsub = None
        for unsub in self._registry_unsubs:
            try:
                unsub()
            except Exception:  # noqa: BLE001
                pass
        self._registry_unsubs = []
        for task in (self._task, self._followup):
            if task is not None and not task.done():
                task.cancel()
        self._task = None
        self._followup = None

    # ── 事件入口 ─────────────────────────────────────────────
    def _on_loop_thread(self) -> bool:
        """当前是否在 HA 的事件循环线程（回调可能由 executor 同步 fire）。"""
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        return running is getattr(self._hass, "loop", None)

    def _forward_to_loop(self, callback, *args) -> None:
        """从 worker 线程把整个回调转发回 loop；loop 已关闭就丢弃这一帧。"""
        try:
            self._hass.loop.call_soon_threadsafe(callback, *args)
        except (RuntimeError, AttributeError):
            pass

    def _on_registry_changed(self, event) -> None:
        """设备/区域/实体注册表变化 → 推一帧（新建与删除没有 state_changed）。"""
        # v2.5.5（审计 G-3）：v2.5.0 只把 _schedule 搬回 loop，前面读 event、
        # 判字段、改 _structural_pending 仍在 worker 线程跑。现在 worker 侧
        # 只做"把回调本身转发回 loop"，所有解析/记账/调度都在 loop 线程执行。
        if not self._on_loop_thread():
            self._forward_to_loop(self._on_registry_changed, event)
            return
        if self._stopping:
            return
        # HA 启动期会连发几百条 create，而首帧本来就是全量构建的；
        # 这里不推，免得开机就把上行打成流水。
        if not getattr(self._hass, "is_running", True):
            return
        data: Any = getattr(event, "data", None) or {}
        action = str(data.get("action") or "")
        if action not in ("create", "remove", "update"):
            return
        if action == "update":
            changes = data.get("changes") or {}
            keys = {str(key) for key in changes} if hasattr(changes, "keys") else set()
            # 只有"会改变目录内容"的字段值得刷帧（改 sw_version/图标不推）
            if not keys & STRUCTURAL_CHANGES:
                return
        self._structural_pending = True
        self._schedule()

    def _on_state_changed(self, event) -> None:
        # v2.5.5（审计 G-3）：同 _on_registry_changed。旧实现在这里（可能在
        # executor 线程）调用 _snapshot_entities→build_snapshot 写 HA 缓存，
        # 并改 _events/_batch_domains，与 loop 线程并发会丢事件/丢计数。
        # worker 侧现在不碰 event 的内容、不访问快照、不改任何集合。
        if not self._on_loop_thread():
            self._forward_to_loop(self._on_state_changed, event)
            return
        if self._stopping:
            return
        data: Any = getattr(event, "data", None) or {}
        old_state = data.get("old_state")
        new_state = data.get("new_state")
        if new_state is None:
            return
        # 只要"状态字符串真的变了"：媒体进度/音量/灯亮度这类属性级刷新一律不推
        if old_state is not None and \
                getattr(old_state, "state", None) == getattr(new_state, "state", None):
            return
        entity_id = data.get("entity_id") or getattr(new_state, "entity_id", "")
        if not isinstance(entity_id, str) or "." not in entity_id:
            return
        if entity_id.split(".", 1)[0] not in PUSH_DOMAINS:
            return
        # 只推"这份目录里真的会出现的实体"：面板不看的东西不值得刷一帧
        if entity_id not in _snapshot_entities(self._hass):
            return
        self._events += 1
        self._batch_domains.add(entity_id.split(".", 1)[0])
        self._schedule()

    # ── 合并窗与推送 ─────────────────────────────────────────
    def _schedule(self) -> None:
        if self._stopping:
            return
        # v2.5.0：本回调可能落在 **executor 线程**——当某处（HA 核心或其它集成）
        # 在 executor 里写状态时，bus 事件是同步 fire 的，`_on_state_changed`
        # 就在那个 worker 线程执行；而 `hass.async_create_task` 只允许在 event
        # loop 线程调用。HA 2026.12 的行为是**直接报错并丢弃任务**（协程从未
        # await），后果是这一次"结构/状态变化推送"静默失效，只剩轮询兜底。
        #
        # 现场证据（2026-12-19 抓的完整 traceback，不是推测）：
        #   concurrent/futures/thread.py:86 run        ← executor 线程池
        #   home_sync.py:196 _on_state_changed
        #   home_sync.py:204 hass.async_create_task
        #   → core.py:870 report_non_thread_safe_operation（ReportBehavior.ERROR）
        #   同一日志源 count=14，19:29Z→01:13Z，运行期仍在复发。
        #
        # 处理：不在 loop 线程就先把"自己"抛回 loop（call_soon_threadsafe），
        # 合并窗逻辑只在 loop 线程里跑，语义与原来完全一致。
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is not self._hass.loop:
            try:
                self._hass.loop.call_soon_threadsafe(self._schedule)
            except RuntimeError:
                # loop 已关闭（HA 正在停止）：丢弃这一帧，别在停机阶段抛异常
                return
            return
        if self._task is not None and not self._task.done():
            return  # 合并窗已开：把这一批事件并进去
        self._task = self._hass.async_create_task(self._debounced_push())

    async def _debounced_push(self) -> None:
        try:
            await asyncio.sleep(HOME_SYNC_DEBOUNCE_S)
            wait = HOME_SYNC_MIN_INTERVAL_S - (time.monotonic() - _last_pushed_at(self._hass))
            if wait > 0:
                await asyncio.sleep(wait)
            await self.async_push()
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 - 推送失败不许打穿 HA 事件循环
            _LOGGER.debug("全屋目录推送失败：%s", type(e).__name__)

    def schedule_followup(self, delay: float = HOME_SYNC_FOLLOWUP_S) -> None:
        """场景/脚本执行后补一帧：过渡态（灯渐亮）到位后卡片才是最终值。"""
        if self._stopping:
            return
        if self._followup is not None and not self._followup.done():
            return
        self._followup = self._hass.async_create_task(self._followup_push(delay))

    async def _followup_push(self, delay: float) -> None:
        try:
            await asyncio.sleep(delay)
            await self.async_push(force=True)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            _LOGGER.debug("补推全屋目录失败：%s", type(e).__name__)

    async def async_push(self, *, force: bool = False) -> bool:
        """重建一份新鲜目录并推一帧。返回是否真的推了。"""
        if self._stopping:
            return False
        now = time.monotonic()
        if not force and now - _last_pushed_at(self._hass) < HOME_SYNC_MIN_INTERVAL_S:
            return False
        # v2.4.1：用 force 重建，**不清缓存**。v2.4.0 是"先清缓存再普通重建"，
        # 一旦这次重建抛异常（HA 重启/reload 窗口里注册表短暂不可用），
        # build_snapshot 就没有 last-good 可退 ⇒ 把 devices: [] 推给所有客户端，
        # 小程序面板瞬间清空到下一轮心跳。宁可这一帧不推，也不推空目录。
        try:
            from .ha_bridge import build_snapshot

            fresh = build_snapshot(self._hass, force=True)
        except Exception:  # noqa: BLE001 - build_snapshot 自己会兜，这层防它本体重写
            fresh = None
        if not isinstance(fresh, dict) or fresh.get("error"):
            _LOGGER.warning("全屋目录重建失败，跳过这一帧推送（保留客户端现有目录）")
            return False
        pushed = False
        domain_data = self._hass.data.get(DOMAIN) or {}
        server = domain_data.get(_ws_key())
        if server is not None:
            try:
                server.push_home_snapshot()
                pushed = True
            except Exception as e:  # noqa: BLE001 - 单通道失败不影响另一条
                _LOGGER.debug("局域网目录推送失败：%s", type(e).__name__)
        hub = domain_data.get(_hub_key())
        # 云侧只在"这批里真有可控制的变化"时才搭车：感应器抖动不烧云带宽
        cloud_worth = (
            force
            or self._structural_pending
            or bool(self._batch_domains - CLOUD_PUSH_SKIP_DOMAINS)
        )
        self._batch_domains.clear()
        self._structural_pending = False
        if hub is not None and cloud_worth:
            try:
                # 只置位 + 标脏：搭下一帧既有 state 上行，不新增任何调用
                hub.request_home_push()
                pushed = True
            except Exception as e:  # noqa: BLE001
                _LOGGER.debug("云端目录推送失败：%s", type(e).__name__)
        if pushed:
            note_home_pushed(self._hass)
        return pushed

    @property
    def event_count(self) -> int:
        return self._events


def _ws_key() -> str:
    from .ws_gateway import WS_GATEWAY_DATA_KEY

    return WS_GATEWAY_DATA_KEY


def _hub_key() -> str:
    from .const import HUB_DATA_KEY

    return HUB_DATA_KEY


HOME_SYNC_ENTRIES_KEY = "_home_sync_entries"


def _entry_ids(hass) -> set:
    domain_data = hass.data.get(DOMAIN) or {}
    value = domain_data.get(HOME_SYNC_ENTRIES_KEY)
    if isinstance(value, set):
        return value
    value = set()
    domain_data[HOME_SYNC_ENTRIES_KEY] = value
    return value


async def async_note_entry_loaded(hass, entry_id: str) -> None:
    """有条目加载就确保监听在跑（幂等；绝不为第二个条目再挂一个监听）。"""
    if not isinstance(entry_id, str) or not entry_id:
        return
    domain_data = hass.data.setdefault(DOMAIN, {})
    _entry_ids(hass).add(entry_id)
    if domain_data.get(HOME_SYNC_KEY) is not None:
        return
    coordinator = HomeSyncCoordinator(hass)
    try:
        await coordinator.async_start()
    except Exception as e:  # noqa: BLE001 - 增强面启动失败只降级
        _LOGGER.warning("全屋目录推送监听启动失败（不影响本地功能）: %s", e)
        return
    domain_data[HOME_SYNC_KEY] = coordinator


async def async_note_entry_unloaded(hass, entry_id: str) -> None:
    """条目离场；最后一个走掉就摘监听（哪怕 HA 还留着 config_entries 记录）。"""
    domain_data = hass.data.get(DOMAIN) or {}
    ids = _entry_ids(hass)
    if isinstance(entry_id, str) and entry_id:
        ids.discard(entry_id)
    if ids:
        return
    coordinator = domain_data.pop(HOME_SYNC_KEY, None)
    domain_data.pop(HOME_SYNC_ENTRIES_KEY, None)
    if coordinator is not None:
        await coordinator.async_stop()


async def async_stop_home_sync(hass) -> None:
    domain_data = hass.data.get(DOMAIN) or {}
    coordinator = domain_data.pop(HOME_SYNC_KEY, None)
    if coordinator is not None:
        await coordinator.async_stop()


def schedule_followup_push(hass, delay: float = HOME_SYNC_FOLLOWUP_S) -> None:
    """对外快捷入口：场景/脚本执行后调一次，过渡态到位再补一帧。"""
    try:
        coordinator = (hass.data.get(DOMAIN) or {}).get(HOME_SYNC_KEY)
        if coordinator is not None:
            coordinator.schedule_followup(delay)
    except Exception:  # noqa: BLE001
        pass
