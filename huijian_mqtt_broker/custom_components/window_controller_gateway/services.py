"""服务处理与注册 - 开窗器网关的服务处理器与服务注册"""
import logging
import voluptuous as vol

from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.helpers import config_validation as cv

# v1.6.3："调用即失败"场景必须让 REST 返回非 2xx，而不是记完日志静默
# return（前端收到 200 弹「已发送」假成功 toast）。
# v1.6.4 纠偏（上游取证）：REST 服务视图仅把 vol.Invalid/ServiceNotFound
# 映射为 400，ServiceValidationError（HomeAssistantError 子类）实测落到
# aiohttp 兜底 500——对前端 "!resp.ok → 错误 toast" 语义等价，且 WS/自动化
# 侧保留 HomeAssistantError 正确语义；代价是 HA 日志会记 traceback。
# ServiceValidationError 自 HA 2024.3 提供；测试假环境缺失时退化为 Exception。
try:
    from homeassistant.exceptions import ServiceValidationError
except ImportError:  # pragma: no cover
    class ServiceValidationError(Exception):  # type: ignore[no-redef]
        def __init__(self, message, **kwargs):
            super().__init__(message)

from .const import (
    DOMAIN,
    SERVICE_START_PAIRING,
    SERVICE_REFRESH_DEVICES,
    SERVICE_RENAME_DEVICE,
    SERVICE_SET_DEVICE_AREA,
    SERVICE_TRANSFER_DEVICE,
    ATTR_NEW_NAME,
    DEVICE_TO_GATEWAY_MAPPING,
    GATEWAY_PAIRING_TIMEOUT,
    POSITION_MIN,
    POSITION_MAX,
    POSITION_CAPABLE_SN_PREFIXES,
    DEVICE_TYPE_WINDOW_OPENER,
    COMMAND_SET_POSITION,
)

# 导入辅助函数
from .utils import (
    call_registry_method,
    find_gateway_by_device_id,
    find_device_by_device_id,
    iter_devices,
)

_LOGGER = logging.getLogger(__name__)


def _reject_bool_position(value):
    """拒绝布尔位置参数

    Python 中 bool 是 int 子类，`vol.Coerce(int)` 会把 True 静默转为 1，
    必须在 Coerce 之前显式拒绝，避免 `position: true` 被当作位置 1 下发。
    """
    if type(value) is bool:
        raise vol.Invalid("position 不能是布尔值")
    return value


async def handle_start_pairing(hass: HomeAssistant, call: ServiceCall) -> None:
    """处理开始配对服务调用"""
    device_id = call.data.get("device_id")
    duration = call.data.get("duration", GATEWAY_PAIRING_TIMEOUT)

    if not device_id:
        # v1.6.4：假成功根治（同 check_gateway_status），REST 非 2xx
        raise ServiceValidationError("开始配对：未指定 device_id")

    _LOGGER.info("收到开始配对请求，设备ID: %s，持续时间: %d秒", device_id, duration)
    
    gateway_data, gateway_sn = find_gateway_by_device_id(hass, device_id)
    if not gateway_data:
        _LOGGER.error("未找到设备ID %s 对应的网关", device_id)
        raise ServiceValidationError(f"未找到设备ID {device_id} 对应的网关")

    mqtt_handler = gateway_data.get("mqtt_handler")
    if not mqtt_handler:
        _LOGGER.error("未找到MQTT处理器")
        raise ServiceValidationError("未找到该网关的 MQTT 处理器")

    try:
        # v2.5.5（审计 G-8）：开始配对的完整状态机（取消旧定时器→发命令→置位/
        # 通知/状态/pairing 超时恢复，_bg_tasks 追踪）已抽到 pairing.begin_pairing，
        # 服务/按钮/WS 三入口共用，避免各自漏掉状态更新。
        from .pairing import begin_pairing

        success = await begin_pairing(
            hass,
            mqtt_handler,
            mqtt_handler.gateway_sn,
            device_manager=gateway_data.get("device_manager"),
            entry_data=gateway_data,
            duration=duration,
        )
        if not success:
            # v1.6.4：网关离线导致命令未送达——以前静默 return，前端 200
            # 弹「配对模式已启动（60秒）」假成功并停留在"配对中"徽标
            _LOGGER.error("发送配对命令失败")
            raise ServiceValidationError("发送配对命令失败：网关可能离线")

        _LOGGER.info("已为网关 %s 发起配对，持续时间: %d秒", gateway_sn, duration)
    except ServiceValidationError:
        # v1.6.9（外部审计确认，高严重度）：:88 的 raise 位于 try 内，此前被
        # 末尾 except Exception 捕获仅记日志 → REST 200 → Web 弹「配对模式已
        # 启动」假成功，而 pairing_active/超时定时器根本没设置。这是 v1.6.4
        # 假成功根治漏掉的一条路径（rename 已有同款保护，此处对齐）
        # v1.6.10（审计 B2）：上抛前先清理上次配对残留——本 try 开头已把旧
        # 超时定时器 cancel，若此时 pairing_active 仍为 True 将无人复位，
        # 网关永久卡「配对中」
        mqtt_handler.abort_pairing_if_active()
        raise
    except (ConnectionError, TimeoutError) as e:
        # v1.6.9：同族收口——send_command 抛连接类异常同样=未送达，如实报错
        mqtt_handler.abort_pairing_if_active()  # v1.6.10（审计 B2）
        _LOGGER.error("网关 %s 连接或超时错误: %s", gateway_sn, e)
        raise ServiceValidationError(f"启动配对失败：网关连接或超时（{e}）") from e
    except (KeyError, AttributeError) as e:
        mqtt_handler.abort_pairing_if_active()  # v1.6.10（审计 B2）
        _LOGGER.error("网关 %s MQTT处理器未找到或配置错误: %s", gateway_sn, e)
        raise ServiceValidationError(f"启动配对失败：处理器配置错误（{e}）") from e
    except Exception as e:
        mqtt_handler.abort_pairing_if_active()  # v1.6.10（审计 B2）
        _LOGGER.error("网关 %s 执行配对命令失败: %s", gateway_sn, e)
        raise ServiceValidationError(f"启动配对失败：{e}") from e

async def handle_rename_device(hass: HomeAssistant, call: ServiceCall) -> None:
    """处理重命名设备服务调用"""
    device_id = call.data.get("device_id")
    new_name = call.data.get(ATTR_NEW_NAME)

    if not device_id or not new_name:
        # v1.6.4：假成功根治——参数不完整/设备不存在/重命名返回 False
        # 都必须让调用方（Web UI/自动化）收到非 2xx，
        # 以前静默 return 时前端弹「重命名成功」假成功
        _LOGGER.error("重命名设备服务调用失败：参数不完整")
        raise ServiceValidationError("重命名：device_id 与新名称均不可为空")

    # P0 修复：使用 find_device_by_device_id 解析出设备 SN，
    # 而非直接把 device_id（可能是 HA 设备 ID）传给 rename_device。
    device, gateway_data, gateway_sn = find_device_by_device_id(hass, device_id)
    if not device or not gateway_data:
        _LOGGER.error("未找到设备ID %s 对应的设备", device_id)
        raise ServiceValidationError(f"未找到设备ID {device_id} 对应的设备")

    device_manager = gateway_data.get("device_manager")
    if not device_manager:
        _LOGGER.error("未找到设备管理器")
        raise ServiceValidationError("未找到该网关的设备管理器")

    try:
        device_sn = device["sn"]
        success = await device_manager.rename_device(device_sn, new_name)
        if success:
            _LOGGER.info("设备 %s 已重命名为 %s", device_sn, new_name)
        else:
            # rename_device 返回 False（名称超 50 字符/设备不存在等于线等）
            raise ServiceValidationError(f"重命名设备 {device_sn} 失败（名称过长或设备不存在）")
    except ServiceValidationError:
        raise
    except Exception as e:
        _LOGGER.error("设备 %s 重命名失败: %s", device_id, e)
        raise ServiceValidationError(f"重命名失败: {e}") from e

async def handle_refresh_devices(hass: HomeAssistant, call: ServiceCall) -> None:
    """处理刷新设备服务调用

    协议说明：002 是网关主动发起的上报，HA 无法主动触发设备发现。
    设备列表更新完全依赖网关主动发送 002 消息，HA 被动接收。
    """
    device_id = call.data.get("device_id")

    if not device_id:
        _LOGGER.error("刷新设备服务调用失败：未指定设备ID")
        raise ServiceValidationError("刷新设备：未指定 device_id")

    gateway_data, gateway_sn = find_gateway_by_device_id(hass, device_id)
    if not gateway_data:
        _LOGGER.error("未找到设备ID %s 对应的网关", device_id)
        raise ServiceValidationError(f"未找到设备ID {device_id} 对应的网关")

    # 协议说明：002 是网关主动发起，HA 无法主动触发设备发现
    # 设备列表更新依赖网关定期主动上报 002 消息
    _LOGGER.info(
        "网关 %s 的设备列表更新依赖网关主动上报（002），HA 无法主动触发。"
        "请等待网关下一次自动上报，或重启网关触发上报。",
        gateway_sn
    )


def _iter_child_devices(device_registry) -> list:
    """HA 2026.12 的子设备容器；旧 HA/测试替身没有该属性 → 空列表。"""
    children = getattr(device_registry, "child_devices", None)
    if children is None:
        return []
    try:
        values = getattr(children, "values", None)
        if callable(values):
            return list(values())
        return list(children)
    except Exception:  # noqa: BLE001 - 形态不认识就当没有子设备
        return []


def _is_child_device(device, child_ids) -> bool:
    """设备是否为 HA 2026.12 子设备（写 area_id 必须走子设备 API）。

    真实 ``ChildDeviceEntry`` 带 ``parent_device_id``；同时用注册表的
    ``child_devices`` 容器兜底，兼容 async_get 只查主设备的旧替身。
    """
    parent_id = getattr(device, "parent_device_id", None)
    if isinstance(parent_id, str) and parent_id:
        return True
    return getattr(device, "id", None) in child_ids


async def handle_set_device_area(hass: HomeAssistant, call: ServiceCall) -> None:
    """把任意 HA 设备分配到区域（房间），或清空分配。

    Web 面板已经有「改名」，这里补同级的「设置房间」。区域是 HA 设备注册表
    的 area_id，区域名只是展示派生值；因此写入必须走 device registry，不能改
    浏览器缓存或某个展示字段。area_id=None/空串=移出房间。
    """
    data = getattr(call, "data", None) or {}
    device_id = data.get("device_id")
    if not isinstance(device_id, str) or not device_id.strip():
        raise ServiceValidationError("设置房间：device_id 不能为空")
    device_id = device_id.strip()
    if "area_id" not in data:
        raise ServiceValidationError("设置房间：缺少 area_id（传 null 表示移出房间）")
    raw_area = data.get("area_id")
    if raw_area is not None and not isinstance(raw_area, str):
        raise ServiceValidationError("设置房间：area_id 必须是字符串或 null")
    area_id = raw_area.strip() if isinstance(raw_area, str) else None
    if not area_id:
        area_id = None

    try:
        from homeassistant.helpers.device_registry import async_get as _get_devices
        device_registry = _get_devices(hass)
    except Exception as exc:  # noqa: BLE001
        raise ServiceValidationError("设置房间：读取设备注册表失败") from exc
    if device_registry is None:
        raise ServiceValidationError("设置房间：读取设备注册表失败")
    getter = getattr(device_registry, "async_get", None)
    device = getter(device_id) if callable(getter) else None
    if device is None:
        # 只有 async_get 缺失的旧替身才走全表；不直接使用已被 HA 弃用的
        # device_registry.devices 映射查找法（2027.9 停摆，v1.7.28 守卫）。
        try:
            for candidate in iter_devices(device_registry):
                if getattr(candidate, "id", None) == device_id:
                    device = candidate
                    break
        except Exception:  # noqa: BLE001
            device = None
    if device is None:
        # 替身的 async_get 可能只认主设备；HA 2026.12 的子设备在独立容器里，
        # 按 id 兜底查找，避免把存在但查不到的异常形态误报成"设备不存在"。
        for candidate in _iter_child_devices(device_registry):
            if getattr(candidate, "id", None) == device_id:
                device = candidate
                break
    if device is None:
        raise ServiceValidationError(f"设置房间：未找到设备 {device_id}")

    area_name = "未分配"
    if area_id is not None:
        try:
            from homeassistant.helpers.area_registry import async_get as _get_areas
            area_registry = _get_areas(hass)
        except Exception as exc:  # noqa: BLE001
            raise ServiceValidationError("设置房间：读取房间注册表失败") from exc
        area = None
        if area_registry is not None:
            area_getter = getattr(area_registry, "async_get_area", None)
            if callable(area_getter):
                area = area_getter(area_id)
            if area is None and isinstance(getattr(area_registry, "areas", None), dict):
                area = area_registry.areas.get(area_id)
        if area is None:
            raise ServiceValidationError(f"设置房间：房间不存在（{area_id}）")
        name = getattr(area, "name", None)
        if isinstance(name, str) and name.strip():
            area_name = name.strip()

    child_ids = {
        getattr(child, "id", None)
        for child in _iter_child_devices(device_registry)
    }
    is_child = _is_child_device(device, child_ids)
    if is_child:
        # HA 2026.12 的 async_update_device 对子设备明确抛错
        # （"is a child device; use async_update_child_device"）。旧 HA 不存在
        # 子设备，因此只有新版设备才会进入这个分支；若注册表缺少子设备写接口，
        # 必须明确失败，不能用主设备 API 兜底或假装成功。
        updater = getattr(device_registry, "async_update_child_device", None)
        if not callable(updater):
            raise ServiceValidationError(
                "设置房间失败：当前 Home Assistant 版本不支持修改子设备房间"
                "（缺少 async_update_child_device）"
            )
    else:
        updater = getattr(device_registry, "async_update_device", None)
        if not callable(updater):
            raise ServiceValidationError(
                "设置房间失败：设备注册表不支持 async_update_device"
            )
    try:
        await call_registry_method(updater, device_id, area_id=area_id)
    except Exception as exc:  # noqa: BLE001
        _LOGGER.error("设置设备 %s 房间失败: %s", device_id, exc)
        raise ServiceValidationError(f"设置房间失败: {exc}") from exc
    _LOGGER.info("设备 %s 的房间已设置为 %s", device_id, area_name)


async def handle_set_position(hass: HomeAssistant, call: ServiceCall) -> None:
    """处理设置位置服务调用 - 优化版，减少阻塞"""
    device_id = call.data.get("device_id")
    position = call.data.get("position")

    if not device_id:
        _LOGGER.error("设置位置服务调用失败：未指定设备ID")
        raise ServiceValidationError("设置位置：未指定 device_id")

    if position is None:
        _LOGGER.error("设置位置服务调用失败：未指定位置")
        raise ServiceValidationError("设置位置：未指定 position")

    # 加强位置参数验证（type() is int 排除 bool：Python 中 bool 是 int 子类，
    # isinstance(True, int) 为 True，会导致 position: true 被静默转为位置 1）
    if type(position) is not int or position < 0 or position > 100:
        _LOGGER.error("设置位置服务调用失败：位置必须是0-100之间的整数")
        raise ServiceValidationError("设置位置：position 必须是 0-100 之间的整数")

    _LOGGER.info("收到设置位置请求，设备ID: %s，位置: %d", device_id, position)
    
    device, gateway_data, gateway_sn = find_device_by_device_id(hass, device_id)
    if not device or not gateway_data:
        _LOGGER.error("未找到设备ID %s 对应的设备", device_id)
        raise ServiceValidationError(f"未找到设备ID {device_id} 对应的设备")

    # v1.7.33（全量审计）：机型百分比能力闸 + 设备类型闸——与 cover.py 实体侧
    # 同规则（"绝不把无效的 w_travel 指令打到 LoRa 空口"）。此前 Web 面板滑块/
    # 自动化/REST 直调绕过实体侧校验：无百分比能力机型上滑块可拖、指令照发、
    # HTTP 200 报成功而硬件无动作（假成功）。能力集合单一真源 = const。
    _dev_sn = str(device.get("sn") or "")
    if _dev_sn[:4] not in POSITION_CAPABLE_SN_PREFIXES:
        _LOGGER.error("设置位置失败：机型 %s 不支持百分比定位", _dev_sn[:4] or "未知")
        raise ServiceValidationError(
            f"设置位置失败：机型 {_dev_sn[:4] or '未知'} 不支持百分比定位")
    if device.get("type") and device.get("type") != DEVICE_TYPE_WINDOW_OPENER:
        _LOGGER.error("设置位置失败：目标设备 %s 不是开窗器", _dev_sn)
        raise ServiceValidationError("设置位置失败：目标设备不是开窗器")

    mqtt_handler = gateway_data.get("mqtt_handler")
    if not mqtt_handler:
        _LOGGER.error("未找到MQTT处理器")
        raise ServiceValidationError("未找到该网关的 MQTT 处理器")

    # v1.6.9（外部审计确认，中严重度）：原为 fire-and-forget 且内部把
    # ConnectionError/TimeoutError/Exception 全吞成日志——broker 掉线/设备离线
    # 时前端永远收 200「已提交」假成功。改为同步 await、失败如实抛错
    # （send_command 为 QoS1 发布语义，返回 False 即链路未送达，无 ack 误判）
    try:
        success = await mqtt_handler.send_command(
            device["sn"],
            "set_position",
            {"position": position}
        )
    except (ConnectionError, TimeoutError) as e:
        _LOGGER.error("设备 %s 设置位置连接或超时: %s", device["sn"], e)
        raise ServiceValidationError(f"设置位置失败：网关连接或超时（{e}）") from e
    except Exception as e:
        _LOGGER.error("设置设备位置失败: %s", e)
        raise ServiceValidationError(f"设置位置失败：{e}") from e
    if not success:
        _LOGGER.error("设备 %s 设置位置命令未送达", device["sn"])
        raise ServiceValidationError("设置位置失败：命令未送达（网关或设备离线）")
    _LOGGER.info("已为设备 %s 设置位置: %d", device["sn"], position)

async def handle_check_gateway_status(hass: HomeAssistant, call: ServiceCall) -> None:
    """处理检查网关状态服务调用"""
    device_id = call.data.get("device_id")
    gateway_sn = call.data.get("gateway_sn")

    if not device_id and not gateway_sn:
        _LOGGER.error("检查网关状态服务调用失败：未指定设备ID或网关SN")
        raise ServiceValidationError("检查网关状态：未指定 device_id 或 gateway_sn")

    # 优先使用 device_id 查找，其次使用 gateway_sn
    gateway_data = None
    resolved_sn = None
    if device_id:
        gateway_data, resolved_sn = find_gateway_by_device_id(hass, device_id)
    elif gateway_sn:
        # 通过 gateway_sn 直接查找
        for _entry_id, data in hass.data.get(DOMAIN, {}).items():
            if isinstance(data, dict) and data.get("gateway_sn", "").lower() == gateway_sn.lower():
                gateway_data = data
                resolved_sn = gateway_sn
                break

    if not gateway_data:
        target = device_id or gateway_sn
        _LOGGER.error("未找到对应的网关: %s", target)
        # v1.6.3：抛错使 REST 返回非 2xx（v1.6.4 取证：实际为 500 非 400），
        # 前端如实提示；静默 return 会让 Web UI 弹「状态检查已发送」假成功
        raise ServiceValidationError(f"未找到对应的网关: {target}")

    _LOGGER.info("收到检查网关状态请求，网关SN: %s", resolved_sn)
    
    try:
        is_connected = await gateway_data["mqtt_handler"].check_connection()
        gateway_info = gateway_data["device_manager"].get_gateway_info()
        _LOGGER.info("网关 %s 状态检查结果: 在线=%s, 信息=%s", 
                    gateway_info.get("name"), is_connected, gateway_info)
    except (ConnectionError, TimeoutError) as e:
        # v1.6.10（审计 B3）：执行异常此前仅日志 → 200「已发送」假成功，
        # 与 v1.6.9 契约同族收口（is_connected=False 是合法检查结果，不抛）
        _LOGGER.error("网关 %s 连接或超时错误: %s", resolved_sn, e)
        raise ServiceValidationError(f"状态检查失败：网关连接或超时（{e}）") from e
    except (KeyError, AttributeError) as e:
        _LOGGER.error("网关 %s 配置错误: %s", resolved_sn, e)
        raise ServiceValidationError(f"状态检查失败：配置错误（{e}）") from e
    except Exception as e:
        _LOGGER.error("检查网关状态失败: %s", e)
        raise ServiceValidationError(f"状态检查失败：{e}") from e


async def handle_transfer_device(hass: HomeAssistant, call: ServiceCall) -> None:
    """处理转移设备服务调用"""
    device_id = call.data.get("device_id")
    new_gateway_sn = call.data.get("new_gateway_sn")

    if not device_id or not new_gateway_sn:
        _LOGGER.error("转移设备服务调用失败：参数不完整")
        raise ServiceValidationError("转移设备：device_id 与 new_gateway_sn 均不可为空")

    _LOGGER.info("收到转移设备请求，设备ID: %s，目标网关: %s", device_id, new_gateway_sn)

    # 解析设备SN（支持直接传入设备SN或HA设备ID）
    device_sn = None

    # 方法1：直接检查 device_id 是否是映射表中的设备SN
    if DOMAIN in hass.data and DEVICE_TO_GATEWAY_MAPPING in hass.data[DOMAIN]:
        mapping = hass.data[DOMAIN][DEVICE_TO_GATEWAY_MAPPING]
        if device_id in mapping:
            device_sn = device_id

    # 方法2：通过设备注册表查找（device_id 可能是 HA 设备注册表 ID）
    if not device_sn:
        try:
            from homeassistant.helpers.device_registry import async_get as async_get_device_registry
            dr = async_get_device_registry(hass)
            device_entry = dr.async_get(device_id)
            if device_entry:
                for identifier in device_entry.identifiers:
                    if identifier[0] == DOMAIN:
                        device_sn = identifier[1]
                        break
        except Exception as e:
            # 保持韧性：注册表解析失败不阻断转移，但必须留下可排查日志
            _LOGGER.warning(
                "通过设备注册表解析设备SN失败（将尝试其他方式）: %s", e, exc_info=True
            )

    # 方法3：在所有设备管理器的设备列表中查找
    if not device_sn:
        # v1.7.33：DOMAIN 数据面缺失时不裸 KeyError（同函数上方已有守卫写法）
        for _entry_id, data in (hass.data.get(DOMAIN) or {}).items():
            if isinstance(data, dict):
                dm = data.get("device_manager")
                if dm:
                    for device in dm.get_all_devices():
                        device_sn_candidate = device.get("sn", "")
                        # 使用精确匹配：device_id 等于 SN，或 SN 是 device_id 按 _ 分割后的某一段
                        if device_id == device_sn_candidate or device_sn_candidate in device_id.split("_"):
                            device_sn = device_sn_candidate
                            break
                    if device_sn:
                        break

    if not device_sn:
        _LOGGER.error("未找到设备ID %s 对应的设备SN", device_id)
        raise ServiceValidationError(f"转移设备：未找到设备ID {device_id} 对应的设备SN")

    # 查找任意一个设备管理器实例来执行转移
    device_manager = None
    # v1.7.33：DOMAIN 数据面缺失时不裸 KeyError（同函数上方已有守卫写法）
    for _entry_id, data in (hass.data.get(DOMAIN) or {}).items():
        if isinstance(data, dict) and data.get("device_manager"):
            device_manager = data["device_manager"]
            break

    if not device_manager:
        _LOGGER.error("未找到可用的设备管理器")
        raise ServiceValidationError("转移设备：未找到可用的设备管理器")

    # 执行转移
    try:
        success = await device_manager.transfer_device(device_sn, new_gateway_sn)
        if success:
            _LOGGER.info("设备 %s 已成功转移到网关 %s", device_sn, new_gateway_sn)
        else:
            # v1.6.10（审计 B1，P1 级）：v1.6.9 只把校验/查找路径改成了 raise，
            # 执行块未动——transfer_device 返回 False（映射缺失/目标不可达）时
            # 仅日志 → REST 200 假成功。服务已注册（dev tools/自动化可达），
            # 按项目自身"假成功根治"契约收口
            _LOGGER.error("设备 %s 转移失败", device_sn)
            raise ServiceValidationError(
                f"转移设备失败：{device_sn} 不在映射表或目标网关 {new_gateway_sn} 不可用"
            )
    except ServiceValidationError:
        raise
    except Exception as e:
        _LOGGER.error("转移设备失败: %s", e)
        raise ServiceValidationError(f"转移设备失败：{e}") from e


async def handle_unignore_gateway(hass: HomeAssistant, call: ServiceCall) -> None:
    """取消忽略网关（v1.7.18，第 7 轮审计 BUG-3）。

    发现卡片上误点"忽略"后，v1.7.12 起忽略记录持久化跨重启——该 SN 永不
    再出卡，而 async_unignore_gateway 一直没有任何生产调用方（误操作无
    自救入口）。本服务是它的唯一出口：开发工具/自动化/YAML 均可调用。
    取消后该网关的下一次上报即可重新触发发现卡片。

    v2.5.3（审计 L-8）：这是**幂等**操作——网关本来就不在忽略列表时视为
    “已处于未忽略状态”，调用成功返回并留一条 INFO 明说“幂等成功、无需取消”，
    不抛错（现有 B-5 回归钉也按此语义）。只有 gateway_sn 为空才失败。
    """
    from .discovery import async_unignore_gateway

    gateway_sn = str(call.data.get("gateway_sn", "")).strip()
    if not gateway_sn:
        raise ServiceValidationError("取消忽略：gateway_sn 不可为空")
    # 审计 2026-09-30 B-5：返回值必须接住。旧写法无条件打"已取消忽略"，
    # 而 async_unignore_gateway 在 "discovery" 键缺失时曾是整体 no-op ⇒
    # 唯一自救入口失效却留下成功痕迹（假成功比失败更难归因）。
    unignored = await async_unignore_gateway(hass, gateway_sn)
    if unignored:
        _LOGGER.info("已取消忽略网关 %s（下次上报将重新出发现卡片）", gateway_sn)
    else:
        # v2.5.3（审计 L-8）：明确为幂等成功回执（不再只留一条含糊 WARNING）。
        # 若网关仍不出发现卡片，原因不在忽略名单——查它是否已是集成条目。
        _LOGGER.info(
            "网关 %s 当前不在忽略列表——幂等成功，无需取消（若仍不出发现卡片，"
            "请检查 SN 大小写/拼写或它是否已被添加为集成条目）",
            gateway_sn)


def register_services(hass: HomeAssistant) -> bool:
    """注册服务"""
    # P0 修复：所有服务处理器均为 async def，必须用 async 包装器传入
    # async_register。lambda call: async_fn(hass, call) 返回协程对象但不
    # await 它 → HA 的 SyncWorker 调度时协程被丢弃，"coroutine was never awaited"。

    async def _start_pairing(call: ServiceCall) -> None:
        await handle_start_pairing(hass, call)

    async def _refresh_devices(call: ServiceCall) -> None:
        await handle_refresh_devices(hass, call)

    async def _set_position(call: ServiceCall) -> None:
        await handle_set_position(hass, call)

    async def _check_gateway_status(call: ServiceCall) -> None:
        await handle_check_gateway_status(hass, call)

    async def _rename_device(call: ServiceCall) -> None:
        await handle_rename_device(hass, call)

    async def _set_device_area(call: ServiceCall) -> None:
        await handle_set_device_area(hass, call)

    async def _transfer_device(call: ServiceCall) -> None:
        await handle_transfer_device(hass, call)

    async def _unignore_gateway(call: ServiceCall) -> None:
        await handle_unignore_gateway(hass, call)

    # 注册服务
    try:
        hass.services.async_register(
            DOMAIN,
            SERVICE_START_PAIRING,
            _start_pairing,
            schema=vol.Schema({
                vol.Required("device_id"): cv.string,
                # v1.6.19（第六轮审计 B-LOW4）：003 配对报文不携带时长，
                # duration 纯本地兜底超时——服务与 UI 行为一致收 10-300s
                # （Web UI 选择器 min/max 同为 10-300；此前 schema 只有
                # positive_int，REST/YAML 传 99999 可造出永不超时的
                # "配对中"态）。
                vol.Optional("duration", default=GATEWAY_PAIRING_TIMEOUT): vol.All(
                    cv.positive_int, vol.Range(min=10, max=300)
                ),
            })
        )

        hass.services.async_register(
            DOMAIN,
            SERVICE_REFRESH_DEVICES,
            _refresh_devices,
            schema=vol.Schema({
                vol.Required("device_id"): cv.string,
            })
        )

        hass.services.async_register(
            DOMAIN,
            COMMAND_SET_POSITION,
            _set_position,
            schema=vol.Schema({
                vol.Required("device_id"): cv.string,
                vol.Required("position"): vol.All(
                    _reject_bool_position,
                    vol.Coerce(int),
                    vol.Range(min=POSITION_MIN, max=POSITION_MAX),
                ),
            })
        )

        hass.services.async_register(
            DOMAIN,
            "check_gateway_status",
            _check_gateway_status,
            schema=vol.Schema({
                vol.Optional("device_id"): cv.string,
                vol.Optional("gateway_sn"): cv.string,
            })
        )

        hass.services.async_register(
            DOMAIN,
            SERVICE_RENAME_DEVICE,
            _rename_device,
            schema=vol.Schema({
                vol.Required("device_id"): cv.string,
                vol.Required(ATTR_NEW_NAME): cv.string,
            })
        )

        hass.services.async_register(
            DOMAIN,
            SERVICE_SET_DEVICE_AREA,
            _set_device_area,
            schema=vol.Schema({
                vol.Required("device_id"): cv.string,
                vol.Required("area_id"): vol.Any(None, cv.string),
            })
        )

        hass.services.async_register(
            DOMAIN,
            SERVICE_TRANSFER_DEVICE,
            _transfer_device,
            schema=vol.Schema({
                vol.Required("device_id"): cv.string,
                vol.Required("new_gateway_sn"): cv.string,
            })
        )

        # v1.7.18（第 7 轮审计 BUG-3）：误点"忽略"后的唯一自救出口
        hass.services.async_register(
            DOMAIN,
            "unignore_gateway",
            _unignore_gateway,
            schema=vol.Schema({
                vol.Required("gateway_sn"): cv.string,
            })
        )

        # v1.7.33（全量审计）：登记本次注册的服务名——最后一个条目被**删除**
        # 时按名注销（v1.7.34 起落点在 async_remove_entry，见该处注释），
        # 防"集成卸载后服务句柄仍在注册表"（调用得到裸 KeyError/500，而非
        # 可读的 ServiceValidationError），也顺带把重复 setup 的覆盖显性化。
        hass.data.setdefault(DOMAIN, {})["_registered_services"] = [
            SERVICE_START_PAIRING, SERVICE_REFRESH_DEVICES, "set_position",
            "check_gateway_status", SERVICE_RENAME_DEVICE, SERVICE_SET_DEVICE_AREA,
            SERVICE_TRANSFER_DEVICE, "unignore_gateway",
        ]
        _LOGGER.info("开窗器网关服务注册成功")
    except vol.Invalid as e:
        _LOGGER.error("服务参数模式无效: %s", e)
        return False
    except Exception as e:
        _LOGGER.error("注册服务时发生意外错误: %s", e)
        return False

    return True
