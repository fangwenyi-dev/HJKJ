"""共享的“开始配对”状态机（v2.5.5 审计 G-8）。

服务（services.handle_start_pairing）、HA 配对按钮（gateway.GatewayPairingButton）
与局域网 WS（ws_gateway._cmd_pair）三条入口此前各写一份状态设置：服务/按钮会
置 `pairing_active`、通知实体、`update_gateway_status("pairing")` 并挂超时定时器；
WS 只发 `start_pairing` 命令，于是 HA 实体属性仍是 `pairing_active:false /
gateway_status:online`，旧的配对定时器还可能提前把新一轮状态复位。

这里把“取消旧定时器 → 发命令 → 成功后置位/通知/状态/挂超时恢复”收敛成一条
共享路径，失败路径统一经 `abort_pairing_if_active()`（或等价兜底）清理，超时
恢复任务登记进条目 `_bg_tasks`，随卸载统一取消。
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any, Dict, Optional

from .const import DOMAIN, GATEWAY_PAIRING_TIMEOUT
from .utils import track_entry_task

_LOGGER = logging.getLogger(__name__)


def _resolve_entry_data(hass, entry_data, entry_id, mqtt_handler, device_manager):
    """找到该 handler/manager 所属的 entry data（_bg_tasks 容器）。

    服务与 WS 本来就有 entry data；按钮只持有 entry_id，需要回 hass.data 里取。
    测试替身可能没有 data / 条目集合——一律返回 None（不追踪，不抛）。
    """
    if isinstance(entry_data, dict):
        return entry_data
    try:
        domain_data = (getattr(hass, "data", None) or {}).get(DOMAIN)
    except Exception:  # noqa: BLE001 - 宿主数据面形状不定，取不到就不追踪
        return None
    if not isinstance(domain_data, dict):
        return None
    if isinstance(entry_id, str) and entry_id:
        candidate = domain_data.get(entry_id)
        if isinstance(candidate, dict):
            return candidate
    # 按钮早期/测试构造可能没传 entry_id：按 handler/manager 身份反查。
    for candidate in domain_data.values():
        if not isinstance(candidate, dict):
            continue
        if candidate.get("mqtt_handler") is mqtt_handler:
            return candidate
        if device_manager is not None and candidate.get("device_manager") is device_manager:
            return candidate
    return None


def _cancel_pairing_timer(mqtt_handler) -> None:
    handle = getattr(mqtt_handler, "pairing_timeout_handle", None)
    if handle is None:
        return
    try:
        handle.cancel()
    except Exception:  # noqa: BLE001 - 定时器已触发/句柄已失效都按"无旧计时器"
        pass
    try:
        mqtt_handler.pairing_timeout_handle = None
    except Exception:  # noqa: BLE001
        pass


def _notify_status(mqtt_handler) -> None:
    notify = getattr(mqtt_handler, "_notify_status_change", None)
    if callable(notify):
        try:
            notify()
        except Exception as e:  # noqa: BLE001 - 通知失败不阻断状态机
            _LOGGER.debug("配对状态通知失败：%s", type(e).__name__)


def abort_pairing(mqtt_handler) -> None:
    """幂等清理配对残留（优先走 handler 自己的 abort_pairing_if_active）。"""
    abort = getattr(mqtt_handler, "abort_pairing_if_active", None)
    if callable(abort):
        try:
            abort()
            return
        except Exception as e:  # noqa: BLE001 - 落到下面同款兜底
            _LOGGER.debug("abort_pairing_if_active 失败：%s", type(e).__name__)
    _cancel_pairing_timer(mqtt_handler)
    if getattr(mqtt_handler, "pairing_active", False):
        try:
            mqtt_handler.pairing_active = False
        except Exception:  # noqa: BLE001
            pass
        _notify_status(mqtt_handler)


def _spawn_status_update(hass, device_manager, status: str, entry_data) -> None:
    """调度一次 gateway_status 更新；能拿到条目就把任务登记进 _bg_tasks。"""
    if device_manager is None:
        return
    update = getattr(device_manager, "update_gateway_status", None)
    if not callable(update):
        return
    try:
        coro = update(status)
    except Exception as e:  # noqa: BLE001 - 状态显示是增强面，不能反过来打断配对
        _LOGGER.debug("网关状态更新构造失败（%s）：%s", status, type(e).__name__)
        return
    create_task = getattr(hass, "async_create_task", None)
    if not callable(create_task):
        _close_coro(coro)
        return
    try:
        task = create_task(coro)
    except Exception as e:  # noqa: BLE001
        _LOGGER.warning("网关状态更新调度失败（%s）：%s", status, e)
        _close_coro(coro)
        return
    if isinstance(entry_data, dict) and task is not None:
        try:
            track_entry_task(entry_data, task)
        except Exception as e:  # noqa: BLE001 - 追踪失败不影响任务本身
            _LOGGER.debug("配对状态任务登记失败：%s", type(e).__name__)


def _close_coro(coro) -> None:
    close = getattr(coro, "close", None)
    if callable(close):
        try:
            close()
        except Exception:  # noqa: BLE001
            pass


def _pairing_lock(mqtt_handler):
    """每个 handler 一把配对状态机锁；旧替身没有属性槽时静默降级（仍单线程）。"""
    lock = getattr(mqtt_handler, "_pairing_lock", None)
    if lock is None:
        try:
            lock = asyncio.Lock()
            mqtt_handler._pairing_lock = lock
        except Exception:  # noqa: BLE001 - 极端只读替身
            return None
    return lock


async def begin_pairing(
    hass,
    mqtt_handler,
    gateway_sn: Optional[str] = None,
    *,
    device_manager=None,
    entry_data: Optional[Dict[str, Any]] = None,
    entry_id: Optional[str] = None,
    duration: Optional[float] = None,
) -> bool:
    """串行化配对状态机入口（v3.0.6）。

    旧形在 `await send_command()` 前取消旧定时器、返回后才写回新定时器句柄：
    两个并发“开始配对”会同时通过取消检查、各自 call_later，先完成者的定时器
    句柄被后完成者覆盖成为孤儿，之后会提前清掉更新会话的 pairing_active。
    这里用 handler 级锁把“取消旧计时器 → 发送 → 成功置位 → 挂新计时器”
    整段串行，保证任何时刻最多一个有效配对定时器。
    """
    lock = _pairing_lock(mqtt_handler)
    if lock is None:
        return await _begin_pairing_locked(
            hass, mqtt_handler, gateway_sn, device_manager=device_manager,
            entry_data=entry_data, entry_id=entry_id, duration=duration)
    async with lock:
        return await _begin_pairing_locked(
            hass, mqtt_handler, gateway_sn, device_manager=device_manager,
            entry_data=entry_data, entry_id=entry_id, duration=duration)


async def _begin_pairing_locked(
    hass,
    mqtt_handler,
    gateway_sn: Optional[str] = None,
    *,
    device_manager=None,
    entry_data: Optional[Dict[str, Any]] = None,
    entry_id: Optional[str] = None,
    duration: Optional[float] = None,
) -> bool:
    """发送 `start_pairing` 并完整推进 HA 配对状态机。

    返回 True＝命令已送达且状态机已启动；False＝命令未送达（旧定时器/残留已清理）。
    发命令抛出的异常在清理后原样上抛，由各入口按自己的错误类型转换（服务
    ServiceValidationError / 按钮 HomeAssistantError / WS 失败 ack）。
    """
    if duration is None:
        duration = GATEWAY_PAIRING_TIMEOUT
    resolved_entry = _resolve_entry_data(
        hass, entry_data, entry_id, mqtt_handler, device_manager)
    if device_manager is None and isinstance(resolved_entry, dict):
        device_manager = resolved_entry.get("device_manager")
    sn = gateway_sn or getattr(mqtt_handler, "gateway_sn", "") or ""

    # 先接管旧定时器：新命令一旦送达，就由新定时器负责最终复位；若送达失败，
    # 下面的 abort 会把上一次成功留下的 pairing_active 一并复位（防卡死）。
    _cancel_pairing_timer(mqtt_handler)
    try:
        delivered = await mqtt_handler.send_command(sn, "start_pairing")
    except BaseException:
        abort_pairing(mqtt_handler)
        raise
    if not delivered:
        _LOGGER.error("发送配对命令失败")
        abort_pairing(mqtt_handler)
        return False

    try:
        mqtt_handler.pairing_active = True
        _notify_status(mqtt_handler)
        _spawn_status_update(hass, device_manager, "pairing", resolved_entry)

        def pairing_timeout() -> None:
            try:
                mqtt_handler.pairing_timeout_handle = None
                mqtt_handler.pairing_active = False
            except Exception:  # noqa: BLE001
                pass
            _notify_status(mqtt_handler)
            _spawn_status_update(
                hass,
                device_manager,
                "online" if getattr(mqtt_handler, "connected", False) else "offline",
                resolved_entry,
            )
            _LOGGER.info("配对模式已超时，恢复正常状态")

        loop = getattr(hass, "loop", None)
        if loop is None:
            # HA 的 hass.loop 恒存在；仅测试替身可能省略，退回当前运行 loop。
            loop = asyncio.get_running_loop()
        mqtt_handler.pairing_timeout_handle = loop.call_later(duration, pairing_timeout)
    except BaseException:
        abort_pairing(mqtt_handler)
        raise

    _LOGGER.info("已触发网关 %s 的配对模式，持续时间: %s秒", sn, duration)
    return True
