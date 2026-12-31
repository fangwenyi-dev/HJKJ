"""小程序全屋设备桥（v2.4.0）

背景：小程序要显示 HA 里的灯/空调/媒体/传感器/场景，但它走的是**加载项内置的
局域网 WS 网关**（与固件 app_ws_gateway.c 同构的 JSON-over-WebSocket），那套帧
只认识开窗器：gateway_list / device_list / device_update / control_ack /
pair_ack / unbind_ack / set_token_ack / error / pong。

做法：把 Web 面板已经在用的 `api._build_ha_overview()` 结果**原样搬到 WS 上**，
同一份目录两处消费。Web 与小程序各维护一套设备映射迟早会漂（房间归属、类型
标签、可用性判定都在 api 里），所以这里不复制逻辑，只做缓存与转发。

安全边界（重要，改动本文件前必读）：
  WS 令牌是固件内置的**公开默认值**（const.DEFAULT_WS_GATEWAY_TOKEN），任何
  同网段主机都能握手成功。所以控制面**只允许**操作 overview 里出现过的
  entity，且动作→服务名只从本文件的固定白名单里取——绝不做
  「entity_id + service 原样透传」，否则等于把 HA 全量服务调用面开给了
  一个公开令牌。
"""
from __future__ import annotations

import asyncio
import logging
import math
import time
from typing import Any, Dict, Optional, Tuple

_LOGGER = logging.getLogger(__name__)

# 快照缓存：_build_ha_overview 要遍历设备/实体注册表并取 states，全量一次在
# 大安装上是几十毫秒级；小程序 60s 心跳拉一次，缓存 20s 足够挡掉连点刷新，
# 又不至于让「刚在 HA 里改的房间」等一整分钟。
SNAPSHOT_TTL_SECONDS = 20.0

# hass 身份 → (构建时刻 monotonic, 快照 dict)。用 id(hass) 而不是 hass 本身做键，
# 免得多余强引用拖住 HA 实例，并行/重载的测试树也不会互相污染。
_snapshot_cache: Dict[int, Tuple[float, Dict[str, Any]]] = {}


def empty_snapshot(reason: str = "") -> Dict[str, Any]:
    """降级形状：键齐全但内容为空——小程序据此隐藏分组，而不是报错。"""
    out: Dict[str, Any] = {"devices": [], "scenes": [], "areas": []}
    if reason:
        out["error"] = reason
    return out


def build_snapshot(hass, now: Optional[float] = None,
                   force: bool = False) -> Dict[str, Any]:
    """返回全屋设备目录（带 20s 缓存）；任何异常都降级为上一份缓存或空目录。

    为什么吞异常：全屋卡片是**增强面**。HA 未就绪/注册表缺实现时，不能把
    开窗器那套已经可用的控制链路一起拖垮——与 api.py 的 ha_overview 视图
    同一取舍（那边失败回 503 + 空目录）。

    `force=True`（v2.4.1）：跳过 TTL 直接重建，但**仍然保留上一份缓存兜底**。
    调用方必须是"要推一帧新鲜目录"的场景（home_sync）。历史坑：v2.4.0 的
    home_sync 用 `clear_cache()` + 普通 build 达到同样目的，一旦这次重建抛异常
    就没有 last-good 可退 ⇒ 把 `devices: []` 推给所有客户端，小程序面板瞬间清空。
    """
    key = id(hass)
    moment = time.monotonic() if now is None else now
    cached = _snapshot_cache.get(key)
    if not force and cached is not None and moment - cached[0] < SNAPSHOT_TTL_SECONDS:
        return cached[1]

    data: Optional[Dict[str, Any]] = None
    try:
        # 延迟导入：api 模块体里有一批 HA 组件导入，放到函数内既不拖慢
        # 集成装载，也避免与本模块形成 import 顺序耦合。
        from .ha_overview import _build_ha_overview

        data = _build_ha_overview(hass)
    except Exception:  # noqa: BLE001 - 增强面，不许打穿 WS 会话
        _LOGGER.exception("全屋设备快照构建失败，回退上一份缓存")
        if cached is not None:
            return cached[1]
        return empty_snapshot("unavailable")

    if not isinstance(data, dict):
        return cached[1] if cached is not None else empty_snapshot("unavailable")
    _snapshot_cache[key] = (moment, data)
    return data


def clear_cache(hass=None) -> None:
    """测试/重载用：清空快照缓存（hass 为 None 时全清）。"""
    if hass is None:
        _snapshot_cache.clear()
    else:
        _snapshot_cache.pop(id(hass), None)


# v2.3.9：控制后的"状态收敛"上限。
#
# 根因（2026-12-17 审计）：async_control 在**下发服务之前**先 build_snapshot 做
# 准入校验，这次构建会把「控制前」的状态写进 20s 缓存；服务调用又是非阻塞的。
# 于是紧接着 get_home（小程序收到回执就回拉）读到的是控制前的快照，界面先翻对
# 又被顶回旧值，得等 60s 心跳才纠正——正是用户报的"开关状态不同步"。
#
# 修法：命令下发后等这个实体真的发出 state_changed（上限 1.5s），再作废缓存。
# 回执因此代表"状态已生效"，客户端随后拉到的一定是新值。
STATE_SETTLE_TIMEOUT = 1.5

# v3.0.4（审计）：HA 服务调用改为 blocking=True 后，服务 handler 的校验失败
# 与执行异常会真实抛回这里；但没有上限的话一个卡死的集成会把单条 WS 命令
# 永远挂住。超时只做"如实回执"，**不自动重试**：toggle/开锁这类非幂等动作
# 重放一次就是反向执行或二次开锁（超时期间 handler 也可能已经落地）。
CONTROL_SERVICE_TIMEOUT = 10.0

# 这几类没有"状态"语义可等（scene/script/button 触发后实体状态不按开关语义走），
# 等 state_changed 只会白等到超时，直接作废缓存即可。
_NO_SETTLE_DOMAINS = frozenset({
    "scene", "script", "button", "input_button",
})


def _subscribe_state_settled(hass, entity_id: str):
    """在服务调用前装好 state_changed 监听，返回 (Event, unsubscribe)。

    必须提前订阅：HA 的 blocking=True 服务调用要等 handler 返回，而常规实体
    服务（light/switch/cover…）在 handler 内部就写状态并同步发出 state_changed。
    若像 v3.0.5 那样等服务返回后才订阅，事件已经过去，只能白等满
    STATE_SETTLE_TIMEOUT（实测每个控制固定多 1.5s）。提前订阅后：
      · 服务 handler 内同步改状态 → Event 已置位，返回后立即结束；
      · 服务异步改状态 → 仍能收到事件，保持“命令提交后缓存已更新”的语义；
      · 没有 bus / 监听注册失败 → 返回 (None, None)，不额外拖延（同旧降级）。
    """
    settled = asyncio.Event()

    def _on_change(event) -> None:
        data = getattr(event, "data", None) or {}
        if data.get("entity_id") == entity_id:
            settled.set()

    try:
        unsubscribe = hass.bus.async_listen("state_changed", _on_change)
    except Exception:  # noqa: BLE001 - 测试/裁剪过的 hass 没有 bus：按未收敛处理
        return None, None
    return settled, unsubscribe


def _release_state_settle(subscription) -> None:
    """释放提前注册的监听（幂等；失败不得影响控制回执）。"""
    if not subscription:
        return
    try:
        subscription()
    except Exception:  # noqa: BLE001
        pass


async def _await_state_settled(hass, entity_id: str, timeout: float,
                               *, settled=None, unsubscribe=None) -> bool:
    """等这个实体发出一次 state_changed；超时返回 False（不抛、不阻塞更久）。

    `settled`/`unsubscribe` 可由调用方提前注册后传入（见
    `_subscribe_state_settled`）；不传时保持旧式“现在订阅再等”的独立用法。
    """
    if settled is None:
        settled, unsubscribe = _subscribe_state_settled(hass, entity_id)
        if settled is None:
            return False
    try:
        await asyncio.wait_for(settled.wait(), timeout)
        return True
    except asyncio.TimeoutError:
        return False
    finally:
        _release_state_settle(unsubscribe)


def allowed_entities(snapshot: Dict[str, Any]) -> set:
    """这轮快照里**出现过的** entity_id 集合——控制面的唯一准入券。"""
    out = set()
    for item in snapshot.get("devices") or []:
        if not isinstance(item, dict):
            continue
        for key in ("entity_id", "id"):
            eid = item.get(key)
            if isinstance(eid, str) and "." in eid:
                out.add(eid)
    for item in snapshot.get("scenes") or []:
        if isinstance(item, dict):
            eid = item.get("id")
            if isinstance(eid, str) and "." in eid:
                out.add(eid)
    return out


# 媒体动作 → 快照里的能力位字段。
# 为什么还要挡这一层（2026-12-17 用户截图）：集成偶尔把 supported_features
# 报得比实际实现的服务更大（小米 `_play_control` 是典型——位数里有 SHUFFLE_SET，
# 服务却没实现），HA 会直接抛红色报错 "Entity ... does not support action
# media_player.shuffle_set"。这里用我们自己归一过的 can_* 位先挡一层，让用户看到
# 「该动作不支持」而不是一条 HA 异常。字段缺失（老快照/非媒体）一律放行。
_MEDIA_FEATURE_GATES = {
    "prev": "can_prev",
    "next": "can_next",
    "shuffle": "can_shuffle",
    "repeat": "can_repeat",
    "source": "can_source",
    "volume": "can_volume",
    "mute": "can_mute",
}


def media_action_allowed(snapshot: Dict[str, Any], entity_id: str,
                         action: str) -> bool:
    """这个媒体动作值不值得发给 HA（只为挡掉注定被拒的调用，不做别的判断）。"""
    gate = _MEDIA_FEATURE_GATES.get(action)
    if gate is None:
        return True
    for item in snapshot.get("devices") or []:
        if not isinstance(item, dict):
            continue
        if (item.get("entity_id") or item.get("id")) != entity_id:
            continue
        if item.get("domain") != "media_player":
            return True
        flag = item.get(gate)
        if flag is None:
            return True
        return bool(flag)
    return True


# ---------------------------------------------------------------- 动作白名单
#
# 结构：domain → action → 服务名（服务域与实体域一致的占绝大多数）。
# 参数由 _service_payload 单独构造，**不接受客户端传 service/data**。
_ACTIONS: Dict[str, Dict[str, str]] = {
    "light": {
        "on": "turn_on",
        "off": "turn_off",
        "toggle": "toggle",
        "brightness": "turn_on",
        # v2.3.6：色温与效果是灯实体最常见的两个能力（Web 详情面板早就有，
        # 小程序经 ha_bridge 只认亮度，面板自然只能做"亮不亮"）。
        "color_temp": "turn_on",
        "effect": "turn_on",
    },
    "switch": {"on": "turn_on", "off": "turn_off", "toggle": "toggle"},
    # v2.3.8：风扇调速是它最常用的能力（一键开/关之外的那个滑杆）
    "fan": {"on": "turn_on", "off": "turn_off", "toggle": "toggle",
            "percentage": "set_percentage"},
    "input_boolean": {"on": "turn_on", "off": "turn_off", "toggle": "toggle"},
    "climate": {
        "on": "turn_on",
        "off": "turn_off",
        "temperature": "set_temperature",
        "mode": "set_hvac_mode",
        "fan": "set_fan_mode",
        "swing": "set_swing_mode",
        # v2.3.8：左右摆风是**独立属性 + 独立服务**（HA 2023.12+ 的
        # ClimateEntityFeature.SWING_HORIZONTAL_MODE）。把它并进 swing 会覆盖掉
        # 上下摆风的状态，所以单独一个动作名，前端按"有这个能力表才显示"。
        "swing_h": "set_swing_horizontal_mode",
        "preset": "set_preset_mode",
    },
    "media_player": {
        "play": "media_play",
        "pause": "media_pause",
        "toggle": "media_play_pause",
        "next": "media_next_track",
        "prev": "media_previous_track",
        "volume": "volume_set",
        "mute": "volume_mute",
        "source": "select_source",
        "shuffle": "shuffle_set",
        "repeat": "repeat_set",
    },
    "cover": {
        "open": "open_cover",
        "close": "close_cover",
        "stop": "stop_cover",
        "position": "set_cover_position",
        "toggle": "toggle",
    },
    "lock": {"lock": "lock", "unlock": "unlock"},
    "scene": {"press": "turn_on", "on": "turn_on"},
    "script": {"press": "turn_on", "on": "turn_on", "off": "turn_off"},
    "button": {"press": "press"},
    "input_button": {"press": "press"},
}


def _number(value: Any) -> Optional[float]:
    """只接受有限数值；NaN/inf/超大整数一律 None（v2.5.2 审计 M-2）。

    旧实现 int/float 分支的 `float(value)` 不接 OverflowError（JSON 超大整数
    可达 10**400），也不判 isfinite（"nan"/"inf" 字符串直接进 float）。结果是
    NaN 通过 `pct < 0 or pct > 100` 之类的区间判据、再在 `int(round(nan))`
    处抛 ValueError，异常从 resolve_call 逃出 `async_control` 的 try。
    """
    if isinstance(value, bool):
        return None
    try:
        if isinstance(value, (int, float)):
            number = float(value)
        elif isinstance(value, str):
            number = float(value.strip())
        else:
            return None
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _service_payload(entity_id: str, domain: str, action: str,
                     value: Any) -> Optional[Dict[str, Any]]:
    """把 (domain, action, value) 折成服务参数；参数非法一律 None（不猜）。"""
    if domain == "light" and action == "brightness":
        level = _number(value)
        if level is None:
            return None
        level = max(0.0, min(100.0, level))
        # 亮度 0 语义与固件/HA 一致 = 关灯，别把 brightness_pct=0 发下去
        if level <= 0:
            return {"__service__": "turn_off"}
        return {"brightness_pct": int(round(level))}
    if domain == "climate" and action == "temperature":
        temp = _number(value)
        if temp is None:
            return None
        # 16–31 是小米空调的实际区间；越界由设备自己拒，这里只挡明显脏值
        if temp < 5 or temp > 35:
            return None
        return {"temperature": temp}
    if domain == "climate" and action == "mode":
        if not isinstance(value, str) or not value.strip():
            return None
        return {"hvac_mode": value.strip()}
    if domain == "climate" and action == "fan":
        if not isinstance(value, str) or not value.strip():
            return None
        return {"fan_mode": value.strip()}
    if domain == "media_player" and action == "volume":
        level = _number(value)
        if level is None:
            return None
        return {"volume_level": max(0.0, min(1.0, level / 100.0))}
    if domain == "fan" and action == "percentage":
        pct = _number(value)
        if pct is None or pct < 0 or pct > 100:
            return None
        return {"percentage": int(round(pct))}
    if domain == "light" and action == "color_temp":
        kelvin = _number(value)
        if kelvin is None:
            return None
        # HA 的色温是 1000–10000K；越界一律拒（不夹值——夹出来的颜色不是用户要的）
        if kelvin < 1000 or kelvin > 10000:
            return None
        return {"color_temp_kelvin": int(round(kelvin))}
    if domain == "light" and action == "effect":
        if not isinstance(value, str) or not value.strip():
            return None
        return {"effect": value.strip()}
    if domain == "climate" and action == "swing":
        if not isinstance(value, str) or not value.strip():
            return None
        return {"swing_mode": value.strip()}
    if domain == "climate" and action == "swing_h":
        if not isinstance(value, str) or not value.strip():
            return None
        return {"swing_horizontal_mode": value.strip()}
    if domain == "climate" and action == "preset":
        if not isinstance(value, str) or not value.strip():
            return None
        return {"preset_mode": value.strip()}
    if domain == "media_player" and action == "mute":
        if isinstance(value, bool):
            return {"is_volume_muted": value}
        if isinstance(value, (int, float)) and value in (0, 1):
            return {"is_volume_muted": bool(value)}
        if isinstance(value, str) and value.strip().lower() in ("true", "false", "1", "0"):
            return {"is_volume_muted": value.strip().lower() in ("true", "1")}
        return None
    if domain == "media_player" and action == "source":
        if not isinstance(value, str) or not value.strip():
            return None
        return {"source": value.strip()}
    if domain == "media_player" and action == "shuffle":
        if isinstance(value, bool):
            return {"shuffle": value}
        if isinstance(value, (int, float)) and value in (0, 1):
            return {"shuffle": bool(value)}
        if isinstance(value, str) and value.strip().lower() in ("true", "false", "1", "0"):
            return {"shuffle": value.strip().lower() in ("true", "1")}
        return None
    if domain == "media_player" and action == "repeat":
        if not isinstance(value, str) or value.strip() not in ("off", "all", "one"):
            return None
        return {"repeat": value.strip()}
    if domain == "cover" and action == "position":
        pos = _number(value)
        if pos is None:
            return None
        return {"position": int(max(0, min(100, round(pos))))}
    return {}


def resolve_call(entity_id: str, action: str,
                 value: Any) -> Optional[Tuple[str, str, Dict[str, Any]]]:
    """(实体, 动作) → (服务域, 服务名, 参数)；不支持或参数非法 → None。"""
    if not isinstance(entity_id, str) or "." not in entity_id:
        return None
    if not isinstance(action, str) or not action:
        return None
    domain = entity_id.split(".", 1)[0]
    table = _ACTIONS.get(domain)
    if not table:
        return None
    service = table.get(action)
    if not service:
        return None
    payload = _service_payload(entity_id, domain, action, value)
    if payload is None:
        return None
    # 亮度拖到 0 走 light.turn_off（见 _service_payload）
    override = payload.pop("__service__", None)
    if override:
        service = override
    return domain, service, payload


async def async_control(hass, entity_id: str, action: str,
                        value: Any = None) -> Tuple[bool, str]:
    """执行一个受控动作。返回 (ok, 错误文案)，文案直接回给小程序展示。"""
    snapshot = build_snapshot(hass)
    if entity_id not in allowed_entities(snapshot):
        # 不区分"没这台设备"和"这轮快照没带它"，统一说不可用——
        # 免得变成一个探测 HA 有没有某个实体的接口。
        return False, "device unavailable"
    try:
        resolved = resolve_call(entity_id, action, value)
    except Exception as e:  # noqa: BLE001 - 值形态异常不得逃出控制入口（LAN 会因此无回执）
        _LOGGER.warning("全屋设备控制参数非法 %s %s: %s",
                        entity_id, action, type(e).__name__)
        return False, "unsupported action"
    if resolved is None:
        return False, "unsupported action"
    # 能力位不支持的媒体动作在本地就挡掉：别让它变成一条 HA 红色报错
    if not media_action_allowed(snapshot, entity_id, action):
        return False, "unsupported action"
    service_domain, service, payload = resolved
    # 监听必须在服务调用前注册：blocking=True 的服务 handler 返回时，
    # 常规实体已经把 state_changed 发完了（v3.0.5 的 1.5s 延迟回归根因）。
    domain = entity_id.split(".", 1)[0]
    watch = (_subscribe_state_settled(hass, entity_id)
             if domain not in _NO_SETTLE_DOMAINS else (None, None))
    settled, unsubscribe = watch
    try:
        # v3.0.4（审计）：blocking=False 时 handler 在后台执行，校验失败/抛异常
        # 只会进 HA 日志，本函数仍返回 (True, "")——小程序以为灯已打开。改为
        # blocking=True 把服务侧异常带回调用栈；超时/异常统一如实回 false，
        # 且这里不做任何自动重试（非幂等动作重复下发的风险见常量注释）。
        await asyncio.wait_for(
            hass.services.async_call(
                service_domain, service, dict(payload, entity_id=entity_id),
                blocking=True,
            ),
            timeout=CONTROL_SERVICE_TIMEOUT,
        )
    except asyncio.TimeoutError:
        _release_state_settle(unsubscribe)
        # 复用既有可映射文案 "control failed"，不新造客户端未映射的英文码；
        # 超时细节只进日志。状态可能已在后台落地，故绝不自动重试。
        _LOGGER.warning("全屋设备控制超时 %s.%s(%s): %.1fs 内服务 handler 未返回",
                        service_domain, service, entity_id, CONTROL_SERVICE_TIMEOUT)
        return False, "control failed"
    except Exception as e:  # noqa: BLE001 - HA 服务异常要回给用户，不是崩会话
        _release_state_settle(unsubscribe)
        _LOGGER.warning("全屋设备控制失败 %s.%s(%s): %s",
                        service_domain, service, entity_id, e)
        return False, "control failed"
    except BaseException:
        # CancelledError 等：不得把提前注册的 state_changed 监听留在 bus 上
        _release_state_settle(unsubscribe)
        raise
    # 等状态真的变了再作废缓存：这样 ack 之后的 get_home 拿到的是新状态，
    # 而不是控制前那份（否则界面会被顶回旧值，见 STATE_SETTLE_TIMEOUT 注释）。
    if settled is not None:
        await _await_state_settled(
            hass, entity_id, STATE_SETTLE_TIMEOUT,
            settled=settled, unsubscribe=unsubscribe)
    clear_cache(hass)
    return True, ""
