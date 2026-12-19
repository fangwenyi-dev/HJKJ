"""REST API bridge exposing the device registry to the add-on Web UI.

Home Assistant Core only exposes the device registry over WebSocket
(``config/device_registry/list``), not REST. The add-on Web UI (ingress) can
only use REST via the Supervisor proxy (``/api/ha/`` -> ``http://supervisor/core/api/``).
This view serializes the device registry from inside HA so the Web UI can list
gateway (parent) and child devices for a given config entry.
"""
from __future__ import annotations

import logging
import math
import re

from homeassistant.components import http
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from .const import DOMAIN, HUB_DATA_KEY
from .utils import get_device_config_entry_ids, iter_devices

_LOGGER = logging.getLogger(__name__)

# 全屋 HA 设备视图（v2.3.0）：
# 只暴露“家庭设备”的归一化字段。系统/集成/更新、区域聚合器、手机定位、桥/协调器
# 不进入面板；同一物理设备的 Music Assistant/Apple TV 重复播放入口在这里合并。
_HA_EXCLUDED_PLATFORMS = frozenset({
    "window_controller_gateway",
    "linus_dashboard",
    "hassio",
    "marketplace",
    "backup",
    "sun",
    "mobile_app",
})
_HA_ENV_SENSOR_CLASSES = frozenset({
    "temperature", "humidity", "illuminance", "co2", "pm25", "pm10",
    "pressure", "volatile_organic_compounds",
})
# v2.3.9：发现层的兜底域。加湿器/扫地机/热水器/阀门/警报器这类设备此前**完全
# 不可见**（不在任何白名单里，_ha_primary_type 直接 None）。用户明确要求"别让我
# 发现一个你补一个"，所以给一个只读兜底卡：看得见、说人话，但不猜控制面。
# v2.4.6：这些域只承载系统/自动化/账号概念，不是"一台家庭设备"——设备若只
# 有它们，不该在设备面板里占一张卡（更新提示、自动化、场景、分组、定位等）。
# 注意 scene/script 有独立的场景横栏，不能再被 other 兜底吞一次。
_HA_IGNORE_ONLY_DOMAINS = frozenset({
    "update", "automation", "scene", "script", "group", "zone", "person",
    "tag", "todo", "tts", "stt", "conversation", "assist_pipeline",
    "persistent_notification", "device_tracker",
})

_HA_OTHER_DOMAINS = (
    "humidifier", "vacuum", "water_heater", "valve", "siren", "select", "number",
    # v2.4.0：input_* 是真域（不是 number/select 的别名），此前漏在兜底之外，
    # 于是"输入数值/下拉/计数器/定时器"这类辅助实体在小程序与 Web 里完全看不见。
    "input_number", "input_select", "input_text", "counter", "timer",
)
# 顺带读数：switch/binary_sensor 在主实体优先里排在 sensor 前面，一台"带计量的
# 插座"因此只剩开关、看不到功率。读数按 device_class 归一后随载荷下发。
_HA_AUX_READINGS = {
    "power": ("功率", "W"),
    "energy": ("电量", "kWh"),
    "voltage": ("电压", "V"),
    "current": ("电流", "A"),
    "battery": ("电量", "%"),
    "temperature": ("温度", "°C"),
    "humidity": ("湿度", "%"),
    "illuminance": ("照度", "lx"),
}
# v2.3.8：二元传感器（门磁/水浸/烟感/人体/门窗）只读，但用户要「看得见」。
# 值固定 on/off，文案按 device_class 归一；不在表里就直出 HA 状态，不猜。
_HA_BINARY_LABELS = {
    "door": ("门磁", "开", "关"),
    "window": ("窗磁", "开", "关"),
    "opening": ("门磁", "开", "关"),
    "garage_door": ("车库门", "开", "关"),
    "motion": ("人体移动", "有人", "无人"),
    "occupancy": ("存在感应", "有人", "无人"),
    "presence": ("存在感应", "有人", "无人"),
    "moisture": ("水浸", "漏水", "正常"),
    "smoke": ("烟雾", "报警", "正常"),
    "gas": ("燃气", "报警", "正常"),
    "carbon_monoxide": ("一氧化碳", "报警", "正常"),
    "vibration": ("震动", "有震动", "静止"),
    "tamper": ("防拆", "被拆动", "正常"),
    "battery": ("电池", "低电量", "正常"),
    "problem": ("异常", "异常", "正常"),
    "connectivity": ("连接", "在线", "离线"),
}
_HA_TYPE_LABELS = {
    "light": "灯光",
    "climate": "空调",
    "cover": "窗帘",
    "switch": "开关",
    "lock": "门锁",
    "fan": "风扇",
    "input_boolean": "快捷开关",
    "button": "按钮",
    "binary_sensor": "感应器",
    "other": "其他设备",
    "alarm": "安防",
    # 兜底域的名字（卡片副行显示"这是台加湿器"，不是笼统的"其他"）
    "humidifier": "加湿器",
    "vacuum": "扫地机",
    "water_heater": "热水器",
    "valve": "阀门",
    "siren": "警报器",
    "select": "选择器",
    "number": "数值",
    "input_number": "数值输入",
    "input_select": "下拉选择",
    "input_text": "文本输入",
    "counter": "计数器",
    "timer": "定时器",
    "media_player": "媒体",
    "sensor": "传感器",
    "keypad": "场景面板",
    "voice": "语音终端",
}
# v2.4.0：安防面板只读展示（不让小程序去 arm/disarm）：HA 的
# alarm_control_panel 多数要求 code，白名单里没有也不该有小程序侧传码的通道；
# 硬发 arm_away 只会得到 "code required" 的失败回执。所以"看得见、看得懂"是
# 这一版的正确边界，控制留给 HA 自己的卡片。
_HA_ALARM_STATES = {
    "disarmed": "已撤防",
    "armed_home": "在家布防",
    "armed_away": "离家布防",
    "armed_night": "夜间布防",
    "armed_vacation": "度假布防",
    "arming": "布防中",
    "pending": "待验证",
    "disarming": "撤防中",
    "triggered": "报警中",
}

_HA_TYPE_ORDER = {
    "climate": 0,
    "light": 1,
    "cover": 2,
    "switch": 3,
    "lock": 4,
    "media_player": 5,
    "fan": 6,
    "sensor": 7,
    "binary_sensor": 8,
    "button": 9,
    "input_boolean": 10,
    "keypad": 11,
    "voice": 12,
    "alarm": 13,
    "other": 14,
}


def async_setup_api(hass: HomeAssistant) -> None:
    """Register the device-list REST view."""
    hass.http.register_view(WindowGatewayDevicesView())
    hass.http.register_view(WindowGatewayHaOverviewView())
    hass.http.register_view(WindowGatewaySecurityView())
    hass.http.register_view(WindowGatewayHubView())
    hass.http.register_view(WindowGatewayHubBindCodeView())
    hass.http.register_view(WindowGatewayHubMembersView())
    hass.http.register_view(WindowGatewayHubMemberRemoveView())
    hass.http.register_view(WindowGatewayHubMemberRenameView())


def _member_op_view(client, **flags) -> dict:
    """成员写操作（踢人/改名）的回包＝完整状态视图 + 操作结果位。

    为什么不给一个窄包（只回 members）：面板唯一的渲染出口 applyHubStatus 吃的是
    完整视图，喂窄包会让它把 `connected`/`bindCode`/`memberCode` 当成缺失——
    用户点完「移除」，面板就在一张刚还在倒计时的有效码旁边显示"未连接 / ------"，
    直到下次手动刷新。
    """
    view = client.status_view()
    view["enabled"] = True
    view.update(flags)
    return view


class WindowGatewaySecurityView(http.HomeAssistantView):
    """v1.6.21: 凭据健康只读视图——Web UI 用它提示"仍是默认小程序令牌"。

    默认 WS 令牌与小程序内置值同串（const.DEFAULT_WS_GATEWAY_TOKEN），
    知道 SN + 在内网即可连；提示改密是安全兜底，**绝不自动改**——
    自动轮换会造成小程序侧永久 401（令牌必须两侧同步是既定契约）。
    仅暴露布尔值，不回显任何令牌/密码明文。
    """

    url = "/api/window_controller_gateway/security"
    name = "api:window_controller_gateway:security"

    async def get(self, request):
        """按**运行态生效**的 WS 令牌判是否仍是默认值；无有效条目 → None。

        审计 2026-09-30 E-2：先滤掉禁用条目（被禁用的条目不算有效配置，其令牌
        不在监听面上）。v2.5.2（审计 L-1）：旧实现读各 enabled 条目的 raw option
        做 any()，而真正握手校验用的是 ws_gateway_wanted() 选出的**第一个**已启用
        且开着直连的条目，且它会把非 str / 字符集非法 / 过短 / 过长的存储值
        **回退为默认令牌**（ws_gateway.py:1447-1467）——"存了 abc/123 自定义值"
        时旧接口回 False（看起来安全），运行态其实正在用公开的默认令牌。现在直接
        委托 ws_gateway_wanted，口径单一。全部有效条目都显式关闭了 WS ⇒ 监听面
        不存在、没有生效令牌可判，回 None（不冒充安全结论）。
        """
        hass = request.app["hass"]
        entries = [e for e in hass.config_entries.async_entries(DOMAIN)
                   if not getattr(e, "disabled_by", None)]
        if not entries:
            return self.json({"ws_token_is_default": None, "gateway_entries": 0})
        from .const import DEFAULT_WS_GATEWAY_TOKEN
        from .ws_gateway import ws_gateway_wanted

        wanted = ws_gateway_wanted(hass)
        if wanted is None:
            return self.json({"ws_token_is_default": None,
                              "gateway_entries": len(entries)})
        return self.json({
            "ws_token_is_default": wanted[1] == DEFAULT_WS_GATEWAY_TOKEN,
            "gateway_entries": len(entries),
        })


def _entity_view(hass: HomeAssistant, entity_entry) -> dict:
    """实体注册表条目 + 当前状态快照（v2.0.4）。

    为什么把 state/attributes 并进 `/devices`：Web 面板此前每台网关每轮都要
    再拉一次**全量** `/api/states`（700~数千实体、数百 KB~数 MB JSON），
    落定期 2s 一拍 × N 台网关会把手机主线程反复用于解析全屋状态；而面板真正
    消费的只有本网关这几十个实体。并进来后：
      · 每台网关每轮 1 个请求，不再拉全量 states；
      · 设备列表与状态是**同一次快照**，不会出现跨请求错位；
      · 旧面板忽略新增字段，零破坏；新面板在缺 `state` 键时仍回退 `/states`。

    `state` 键**恒存在**（无状态时为 None）——这是新旧协议的能力标记，
    面板据此决定是否还需要全量 states。attributes 只来自本集成自己的实体
    （cover/number/sensor/button），不含敏感数据。
    """
    state_obj = None
    states = getattr(hass, "states", None)
    if states is not None:
        try:
            state_obj = states.get(entity_entry.entity_id)
        except Exception:  # noqa: BLE001 - 状态面异常不得拖垮设备列表
            state_obj = None
    return {
        "entity_id": entity_entry.entity_id,
        "domain": entity_entry.domain,
        "unique_id": entity_entry.unique_id,
        "state": state_obj.state if state_obj is not None else None,
        "attributes": dict(state_obj.attributes) if state_obj is not None else {},
    }


def _room_registry(hass: HomeAssistant):
    """取 HA 区域注册表；老 HA/测试替身缺失一律按"没有房间数据"处理。

    Web 面板房间栏与小程序同源：设备注册表的 ``area_id`` 是真源，区域名从
    区域注册表读取；任何异常都只让 room 退化为空串，不能拖垮设备列表。
    """
    try:
        from homeassistant.helpers.area_registry import async_get as async_get_areas
        return async_get_areas(hass)
    except Exception:  # noqa: BLE001 - 房间是可选展示字段
        return None


def _room_name_from_registry(area_registry, area_id) -> str:
    """把设备注册表的 area_id 解析成区域名（空串＝未分房/取不到）。"""
    if area_registry is None or not isinstance(area_id, str) or not area_id:
        return ""
    try:
        area = None
        getter = getattr(area_registry, "async_get_area", None)
        if callable(getter):
            try:
                area = getter(area_id)
            except Exception:  # noqa: BLE001 - 换用 .areas 兜底
                area = None
        if area is None:
            areas = getattr(area_registry, "areas", None)
            if isinstance(areas, dict):
                area = areas.get(area_id)
        name = getattr(area, "name", None)
    except Exception:  # noqa: BLE001 - 房间名是可选装饰
        return ""
    return name.strip() if isinstance(name, str) else ""


class WindowGatewayDevicesView(http.HomeAssistantView):
    """Return device registry devices (parent + via children) for a config entry."""

    url = "/api/window_controller_gateway/devices"
    name = "api:window_controller_gateway:devices"

    async def get(self, request):
        """Return devices belonging to the given config_entry_id (parent + via children).

        每个设备附带其下的精确实体列表（entity_id/domain/unique_id），
        供 Web UI 直接定位实体，避免用 SN 字符串模糊匹配 entity_id
        （设备显示名只含 SN 后 4 位，模糊匹配后 6 位永远失败——2026-08-28 实测）。
        """
        hass = request.app["hass"]
        registry = dr.async_get(hass)
        entity_registry = er.async_get(hass)
        config_entry_id = request.query.get("config_entry_id")

        # 网关在线状态：直接读 mqtt_handler.connected —— 它由"收到网关上报"
        # 置 True（handle_gateway_response），网关超时置 False。语义即
        # "网关上报过 = 在线"，不依赖 binary_sensor 实体（实体可能未创建，
        # 且 v1.5.5 前 Web UI 因匹配失败一直显示"未知"——2026-08-28 实测）。
        gateway_online: bool | None = None
        area_registry = _room_registry(hass)
        if config_entry_id and DOMAIN in hass.data:
            entry_data = hass.data[DOMAIN].get(config_entry_id)
            if isinstance(entry_data, dict):
                mqtt_handler = entry_data.get("mqtt_handler")
                if mqtt_handler is not None:
                    gateway_online = bool(getattr(mqtt_handler, "connected", False))

        all_devices = []
        for device in iter_devices(registry):  # v1.7.28：双形态兼容遍历（iter_devices 单一出口）
            # v1.9.2：两代取值收口进 utils 出口。此处原是第三份"两代都读"的抄本，
            # 且把弃用面排在前面——新 HA 上每台设备每次视图都读一遍
            # DeviceEntry.config_entries（现网 Core 日志实锤 WARNING，2027.10.0 停摆）
            entry_ids = get_device_config_entry_ids(device)
            all_devices.append({
                "id": device.id,
                "name": device.name_by_user or device.name or "",
                "name_by_user": device.name_by_user,
                "via_device_id": getattr(device, "via_device_id", None),
                "identifiers": [[i[0], i[1]] for i in (device.identifiers or [])],
                "config_entries": list(entry_ids),
                "entities": [],
                "gateway_online": gateway_online,
                # v2.2.1：Web 房间栏。空串＝未分房；老集成/取不到区域不拖垮视图。
                "room": _room_name_from_registry(
                    area_registry, getattr(device, "area_id", None)),
            })

        # v2.0.10（审计 Q-21）：先收窄目标设备，再只为它们构造实体视图。
        # 旧实现先为**全注册表**每个实体取 hass.states + 深拷贝 attributes，
        # 最后才按条目过滤——大安装（数千实体）下每网关每轮白付一次全表拷贝。
        if not config_entry_id:
            # v1.7.12（第 6 轮审计 L-11）：缺参此前返回全设备注册表——本视图
            # 语义是"本集成的设备"，把他集成的设备/实体明细整体泄给 Web 调用
            # 面毫无必要。收紧为仅带本集成 identifiers 的设备（网关+其子设备），
            # 返回结构不变，对现有消费者零破坏。
            own = [d for d in all_devices
                   if any(i[0] == DOMAIN for i in d["identifiers"])]
            _attach_entity_views(hass, entity_registry, own)
            return self.json(own)

        parent_ids = {
            d["id"] for d in all_devices if config_entry_id in d["config_entries"]
        }
        result = [d for d in all_devices if d["id"] in parent_ids]
        for d in all_devices:
            vid = d.get("via_device_id")
            if vid and vid in parent_ids and d["id"] not in parent_ids:
                result.append(d)
        _attach_entity_views(hass, entity_registry, result)
        return self.json(result)


def _attach_entity_views(hass, entity_registry, devices: list) -> None:
    """只为给定设备补实体视图（v2.0.10 审计 Q-21）。

    旧实现先扫**全实体注册表**构造视图再按条目过滤：大安装下每次
    `/devices`（每网关每轮 + 2s 落定期）都白拷一遍全屋实体属性。
    """
    target_ids = {d["id"] for d in devices}
    if not target_ids:
        return
    entities_by_device: dict = {}
    # EntityRegistry 无 async_entries（E2E 实锤），且 entities 未被弃用
    for entity_entry in entity_registry.entities.values():
        did = entity_entry.device_id
        if did not in target_ids:
            continue
        entities_by_device.setdefault(did, []).append(
            _entity_view(hass, entity_entry))
    for d in devices:
        d["entities"] = entities_by_device.get(d["id"], [])


def _hub_client(hass):
    """取安装级 hub 单例（**不是**"遍历条目取第一个"——那正是只看到一台网关的根因）。"""
    domain_data = hass.data.get(DOMAIN)
    if not isinstance(domain_data, dict):
        return None
    return domain_data.get(HUB_DATA_KEY)


def _channel_verify_view(hass: HomeAssistant) -> dict:
    """MQTT 通道巡查的正面数据面（healer 每圈写；从未巡查显式回 ran=False）。

    为什么不靠日志：现网实测 `/api/hassio/core/logs` 只回 WARNING 以上，v1.8.10 那条
    每圈 INFO 留痕在用户与我都能读的通道里不可见 ⇒ 观测面要落在可查询的数据上。
    缺键会让面板退回兜底、看着像"功能没实现"，所以"没跑过"也要有明确形状。
    """
    from .mqtt_bootstrap import CHANNEL_VERIFY_STATE_KEY
    state = (hass.data.get(DOMAIN) or {}).get(CHANNEL_VERIFY_STATE_KEY)
    return state if isinstance(state, dict) else {"ran": False}


class WindowGatewayHubView(http.HomeAssistantView):
    """v0.1(P0): 慧尖云 hub 绑定状态只读视图——插件页展示"扫码绑定"用。

    只回 instanceId / 绑定码 / 连接状态；**绝不回显 secret**（hub 长连凭据）。
    绑定码本身就是给用户看的（扫一次完成"HA 实例 ↔ 微信账号"绑定），
    但日志侧只记摘要（见 hub_client.cred_brief）。
    """

    url = "/api/window_controller_gateway/hub"
    name = "api:window_controller_gateway:hub"

    async def get(self, request):
        """返回安装级 hub 的状态；没长连（无网关/未起）如实回 enabled=False。

        顺带（服务端节流地）刷一次家庭成员：面板只调本路由与两条 POST，从不调只读的
        /hub/members ⇒ 不刷就永远显示"只有你一人"，看不到也踢不了已有家人。
        """
        hass = request.app["hass"]
        client = _hub_client(hass)
        if client is None:
            # 无长连也要回巡查面：healer 活在条目 setup 上，与云绑定无关
            return self.json({"enabled": False,
                              "channelVerify": _channel_verify_view(hass)})
        await client.maybe_refresh_members()
        view = client.status_view()
        view["enabled"] = True
        view["channelVerify"] = _channel_verify_view(hass)
        return self.json(view)


class WindowGatewayHubBindCodeView(http.HomeAssistantView):
    """v1.7.41: 换一个新绑定码（面板点二维码/刷新走这条）。

    为什么必须是 POST：hub 侧轮换会**当场作废旧码**（一次性语义不变），不能让
    "看一眼状态"这种读操作顺手把用户手抄到一半的码弄失效——只有用户显式点刷新才换。
    """

    url = "/api/window_controller_gateway/hub/bindcode"
    name = "api:window_controller_gateway:hub:bindcode"

    async def post(self, request):
        """换码并回新状态；集成里没有 hub 客户端（或换码失败）时如实回 refreshOk=False。

        v1.7.47：body 可带 `{"kind":"member"}` 换**成员码**（面板「添加家人」）。
        老面板不带 body ⇒ 按 owner 处理（向后兼容）；未知 kind 一律回落 owner，
        不把面板传来的字符串直接透传给 hub。
        """
        hass = request.app["hass"]
        client = _hub_client(hass)
        if client is None:
            return self.json({"enabled": False, "refreshOk": False})
        try:
            payload = await request.json()
        except Exception:  # noqa: BLE001 - 无体/坏体一律按 owner 码处理
            payload = {}
        kind = "member" if isinstance(payload, dict) and payload.get("kind") == "member" else "owner"
        ok = await client.refresh_bind_code(kind)
        # v1.9.3：换码失败就到此为止。旧写法不判 ok 照打 list_members，而操作类错误只有
        # 一个槽（_set_op_error 无条件换族）⇒ 用户点「添加家人」之后看到的最后一句是
        # "家庭成员读取失败（云端暂不可达）"，他刚那一下的真实原因（bindcode_failed、
        # no_owner、members_full…）被后写覆写掉。顺带省下一次注定失败的云端调用。
        if kind == "member" and ok:
            await client.list_members()      # 点「添加家人」后顺手刷新成员列表，省一次往返
        view = client.status_view()
        view["enabled"] = True
        view["refreshOk"] = bool(ok)
        return self.json(view)


class WindowGatewayHubMembersView(http.HomeAssistantView):
    """v1.7.47: 家庭成员列表（掩码 openid + mid 句柄）。

    只读，但**每次都经 hub 取**：成员关系的真相在云端，本地不留副本（留了就会与 hub 分叉）。
    老 hub 没有 /agent/members ⇒ 回 membersSupported=False，面板据此**禁用**成员区，
    而不是显示"读取失败"（那会让人以为云通道坏了）。
    """

    url = "/api/window_controller_gateway/hub/members"
    name = "api:window_controller_gateway:hub:members"

    async def get(self, request):
        hass = request.app["hass"]
        client = _hub_client(hass)
        if client is None:
            return self.json({"enabled": False, "ok": False, "members": [], "membersSupported": False})
        ok = await client.list_members()
        view = client.status_view()
        return self.json({
            "enabled": True,
            "ok": bool(ok),
            "ownerMasked": view.get("ownerMasked"),
            "members": view.get("members") or [],
            "membersCount": view.get("membersCount"),
            "membersMax": view.get("membersMax"),
            "membersSupported": bool(view.get("membersSupported")),
            "lastError": view.get("lastError"),
            "lastOpError": view.get("lastOpError"),
        })


class WindowGatewayHubMemberRemoveView(http.HomeAssistantView):
    """v1.7.47: 移除一个家庭成员（按 mid）。

    必须是 POST：这是有副作用的写操作（被踢的人立刻失去控制权），不能被"看一眼状态"顺带触发。
    没有 mid 就不发请求——空 mid 会被 hub 判 unknown_member，白打一次云端端点。
    """

    url = "/api/window_controller_gateway/hub/members/remove"
    name = "api:window_controller_gateway:hub:members:remove"

    async def post(self, request):
        hass = request.app["hass"]
        client = _hub_client(hass)
        if client is None:
            return self.json({"enabled": False, "removedOk": False})
        try:
            payload = await request.json()
        except Exception:  # noqa: BLE001
            payload = {}
        # 审计 2026-09-30 A-3：`(payload or {}).get(...)` 只挡假值——`request.json()`
        # 会把 body 原样解成任意 JSON 形态，`[1]`/`"abc"`/`5` 这类**真值非 dict**
        # 直接让 .get 抛 AttributeError ⇒ aiohttp 500（无 JSON 体），面板拿不到
        # removedOk 语义。同文件 :219 的换码视图写法是对的（isinstance 判），
        # 本处与下方改名视图是同一函数的判据分叉。
        mid = str(payload.get("mid") or "") if isinstance(payload, dict) else ""
        removed = bool(mid) and await client.remove_member(mid)
        if mid:
            await client.list_members()      # 踢完刷新，否则面板还显示被踢的人
        return self.json(_member_op_view(client, removedOk=bool(removed)))


class WindowGatewayHubMemberRenameView(http.HomeAssistantView):
    """v1.7.54: 给一位家庭成员起本机称呼（面板「改名」）。

    只写本机文件，**不打云端**：hub 的成员记录没有名称字段，所以这条路由不产生
    任何对 hub 的调用（不占限流、不在付费端点上多打一下）。
    名称随 mid 存：人被踢掉再扫回来还是同一个微信账号 ⇒ 称呼对得上人。
    留空＝清掉称呼、恢复显示云端掩码（不是错误，回 renameOk=True）。
    """

    url = "/api/window_controller_gateway/hub/members/rename"
    name = "api:window_controller_gateway:hub:members:rename"

    async def post(self, request):
        hass = request.app["hass"]
        client = _hub_client(hass)
        if client is None:
            return self.json({"enabled": False, "renameOk": False})
        try:
            payload = await request.json()
        except Exception:  # noqa: BLE001
            payload = {}
        # 审计 2026-09-30 A-3 同族：判据与上方移除视图对齐（isinstance，非 `or {}`）
        body = payload if isinstance(payload, dict) else {}
        mid = str(body.get("mid") or "")
        name = body.get("name")
        ok = await client.set_member_alias(mid, name)
        return self.json(_member_op_view(client, renameOk=bool(ok)))


# ============================================================================
# v2.3.0：全屋 HA 设备视图（Web 面板的“其他设备”与“场景/快捷”）
# ============================================================================


def _ha_all_states(hass):
    """取全部状态，供 scene/input_button 与设备状态共用。

    新 HA 的 StateMachine 带 async_all；测试替身可能只实现 get。两条都容错，
    视图失败时退化成空列表，不能让 Web 面板因为挂件注册表缺失而白屏。
    """
    states = getattr(hass, "states", None)
    if states is None:
        return []
    try:
        all_states = getattr(states, "async_all", None)
        if callable(all_states):
            return list(all_states())
    except Exception:  # noqa: BLE001
        pass
    try:
        return list(states)
    except Exception:  # noqa: BLE001
        return []


def _ha_area_names(area_registry) -> list:
    """区域名列表（保持 HA 区域注册表的顺序，供 Web 房间栏排序）。

    v2.4.8（HA 2026.12 实测）：`AreaRegistry.areas` 的类型是 `AreaRegistryItems`
    —— `BaseRegistryItems(UserDict)`，**不是 `dict` 子类**。原来的
    `isinstance(areas, dict)` 因此恒为 False 并直接 `return []`，于是
    `/ha_overview` 的 `areas` **永远是空数组**：
      · 面板拿不到区域名单 → 「有区域、没设备」的区域永不出现（Web 2.4.6 的空区域
        tab 也永远加不上）；
      · 而房间名本身还能解析，是因为 `_room_name_from_registry` 走的是
        `async_get_area()`，与 `.areas` 无关。两条访问路径一死一活，正好对应
        用户看到的"设备有房间、区域列表却是空"。
    现在按 Mapping（UserDict/dict/MappingProxy）与序列两种形态都读。
    """
    if area_registry is None:
        return []
    areas = getattr(area_registry, "areas", None)
    entries = None
    values = getattr(areas, "values", None)
    if callable(values):
        try:
            entries = list(values())
        except Exception:  # noqa: BLE001 - 区域名是可选展示字段
            entries = None
    if entries is None and isinstance(areas, (list, tuple)):
        entries = list(areas)
    if entries is None:
        return []
    names = []
    for area in entries:
        name = getattr(area, "name", None)
        if isinstance(name, str):
            name = name.strip()
        if name and name not in names:
            names.append(name)
    return names


def _ha_state_of(hass, entity_id):
    states = getattr(hass, "states", None)
    if states is None:
        return None
    try:
        return states.get(entity_id)
    except Exception:  # noqa: BLE001
        return None


def _ha_attrs(state) -> dict:
    attrs = getattr(state, "attributes", None)
    return dict(attrs) if attrs else {}


def _ha_online(state) -> bool:
    return state is not None and getattr(state, "state", None) not in (
        "unavailable", "unknown",
    )


def _ha_entity_domain(entity) -> str:
    return getattr(entity, "domain", None) or str(
        getattr(entity, "entity_id", "")
    ).split(".", 1)[0]


def _ha_entity_usable(entity) -> bool:
    if getattr(entity, "disabled_by", None):
        return False
    if getattr(entity, "entity_category", None) in ("config", "diagnostic"):
        return False
    return True


def _ha_entity_platforms(entities) -> set:
    return {
        str(getattr(entity, "platform", "") or "")
        for entity in entities
    }


def _ha_primary_type(hass, entities):
    """把一台 HA 设备归一成设计里的一种卡片类型。

    优先级：语音终端 > 四键事件 > 空调 > 灯 > 媒体 > 环境传感器。
    同一台空调常带 Indicator Light；先认 climate 才不会把指示灯拆成另一张灯卡。
    """
    usable = [entity for entity in entities if _ha_entity_usable(entity)]
    if not usable:
        return None
    platforms = _ha_entity_platforms(usable)
    if platforms and platforms.issubset(_HA_EXCLUDED_PLATFORMS):
        return None
    domains = {_ha_entity_domain(entity) for entity in usable}
    if "assist_satellite" in domains:
        return "voice"
    if "event" in domains:
        return "keypad"
    if "climate" in domains:
        return "climate"
    if "light" in domains:
        return "light"
    # v2.3.8：以下类型此前**只在动作白名单里存在**（ha_bridge 早就能控），但发现层
    # 从不产出 ⇒ 窗帘/开关/门锁/风扇/按钮/门磁在面板上根本不存在。这里按
    # 「主实体优先」补进来：一台设备同时带多类实体时，认最能代表它的那一个
    # （灯带开关 → 认灯；锁带门磁 → 认锁；风扇带灯 → 认灯，与既有行为一致）。
    if "cover" in domains:
        return "cover"
    if "lock" in domains:
        return "lock"
    # v2.4.0：安防面板（alarm_control_panel）此前完全不可见——它既不在十类白名单，
    # 也进不了 other 兜底（兜底只收已知的只读域）。只读展示：HA 的 arm/disarm
    # 多数要 code，小程序没有也不该有传码通道（见 _HA_ALARM_STATES 注释）。
    if "alarm_control_panel" in domains:
        return "alarm"
    if "media_player" in domains:
        return "media_player"
    if "fan" in domains:
        return "fan"
    if "switch" in domains:
        return "switch"
    if "input_boolean" in domains:
        return "input_boolean"
    if "button" in domains:
        return "button"
    if "binary_sensor" in domains:
        return "binary_sensor"
    for entity in usable:
        if _ha_entity_domain(entity) != "sensor":
            continue
        state = _ha_state_of(hass, getattr(entity, "entity_id", ""))
        if _ha_attrs(state).get("device_class") in _HA_ENV_SENSOR_CLASSES:
            return "sensor"
    # v2.3.9 兜底：加湿器/扫地机/热水器/阀门/警报器/选择器/数值这些域没有任何
    # 专属卡片，但"看不见"比"只能看"更糟——统一归成只读的 other 卡。
    for domain in _HA_OTHER_DOMAINS:
        if domain in domains:
            return "other"
    # v2.4.6：**未知域不再整台丢弃**（用户点报「新添加的设备和区域在 web 界面
    # 没有自动同步进来」）。此前只有 _HA_OTHER_DOMAINS 白名单内的域才归 other，
    # 其余一律 return None ⇒ 整台设备从发现层消失；新加的设备只要域不在白名单
    # （新集成的自定义域、text/date/time/image/camera/remote…）就永远不出现，
    # 该设备所在的新区域自然也没有 tab（房间 tab 只列有设备的房间）。
    # 现在：只要还有**业务域**（排除纯系统/自身的忽略集）就归 other 兜底，
    # 以只读卡出现——"看不见"比"只能看"更糟是同一条既有取向（见上条注释）。
    #
    # v2.4.7：但"只有 sensor"的例外要留住——那是**读数**不是设备面（bridge/协调器
    # 的 LQI、RSSI、电量这类诊断值就长这样）。环境类 sensor 上面已按 device_class
    # 认走，剩下的 sensor-only 设备不该在设备栏占一张卡；否则 Zigbee2MQTT Bridge、
    # 各种网关棒会立刻冒出来。判据放在**分类层**，让载荷层不必再有一份独立规则。
    if (domains - _HA_IGNORE_ONLY_DOMAINS) - {"sensor"}:
        return "other"
    return None


def _ha_device_name(device) -> str:
    name = getattr(device, "name_by_user", None) or getattr(device, "name", None)
    if isinstance(name, str):
        name = name.strip()
    return name or "未命名设备"


def _ha_display_name(device, room: str, kind: str) -> str:
    name = _ha_device_name(device)
    model = getattr(device, "model", None)
    model = model.strip() if isinstance(model, str) else ""
    # HA 的 Apple TV / Music Assistant 设备名常直接等于房间名；面板补 HomePod
    # 型号，避免“展厅”这张媒体卡和房间同名而难以辨认。
    if kind == "media_player" and name == room and "homepod" in model.lower():
        return (room + " HomePod").strip()
    return name


def _ha_first(entities, domain: str, *, usable_only: bool = True):
    for entity in entities:
        if usable_only and not _ha_entity_usable(entity):
            continue
        if _ha_entity_domain(entity) == domain:
            return entity
    return None


def _ha_aux_readings(hass, entities, limit: int = 4) -> list:
    """设备"顺带"的传感器读数（插座功率、门磁电量、插座温度…）。

    v2.3.9 根因：switch/binary_sensor 在发现层优先级高于 sensor，一台带计量
    的插座从"能看功率"退化成"只能开关"。读数按 device_class 归一（文案在
    加载项，前端不存第二张表），离线的读数直接跳过，不显示陈旧值。
    """
    out = []
    for entity in entities:
        if len(out) >= limit:
            break
        if not _ha_entity_usable(entity):
            continue
        if _ha_entity_domain(entity) != "sensor":
            continue
        state = _ha_state_of(hass, entity.entity_id)
        if not _ha_online(state):
            continue
        attrs = _ha_attrs(state)
        device_class = str(attrs.get("device_class") or "")
        known = _HA_AUX_READINGS.get(device_class)
        if known is None:
            continue
        label, unit = known
        out.append({
            "key": device_class,
            "label": label,
            "value": str(getattr(state, "state", "") or ""),
            "unit": str(attrs.get("unit_of_measurement") or unit),
        })
    return out


def _ha_media_entity(hass, entities):
    """从一台设备的所有 media_player 实体里挑**能力最全**的那个。

    为什么不能只取第一个（2026-12-17 用户截图根因）：小米/米家这类集成会为一台
    音箱生成多个 media_player（主实体 + `_play_control` + `_play_music`…），而
    实体注册表的遍历顺序不保证主实体在前。一旦挑中 `_play_control` 这种能力子集，
    界面会画出随机/循环/音源按钮，点下去被 HA 直接拒：
      `Entity media_player.xiaomi_..._play_control does not support action
       media_player.shuffle_set`
    这里按 supported_features 的位数排序，平手时优先不带控制后缀的主实体。
    """
    candidates = [
        entity for entity in entities
        if _ha_entity_usable(entity) and _ha_entity_domain(entity) == "media_player"
    ]
    if not candidates:
        return None

    def _score(entity):
        state = _ha_state_of(hass, getattr(entity, "entity_id", ""))
        features = _ha_num(_ha_attrs(state).get("supported_features")) or 0
        bits = bin(int(features)).count("1")
        eid = str(getattr(entity, "entity_id", ""))
        # 带 _play_control/_play_music 这类后缀的是"能力子集入口"，同分时让位给主实体
        suffixed = 1 if re.search(
            r"_(play_control|play_music|play_media|control|media)$", eid) else 0
        return (-bits, suffixed, eid)

    return sorted(candidates, key=_score)[0]


def _ha_media_key(name: str) -> str:
    """合并同一只音箱的两个 HA 入口：音乐助手常追加「播放控制」。"""
    key = re.sub(r"\s+", " ", str(name or "")).strip()
    key = re.sub(r"\s*播放控制\s*$", "", key)
    return key.casefold()


def _ha_num(value):
    """只接受真实的数值属性；bool 在 Python 里是 int 子类，必须排掉。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if value != value or value in (float("inf"), float("-inf")):
        return None
    return value


def _ha_kelvin_range(attrs):
    """色温区间：新字段优先（K），旧字段 mireds 反算（K = 1e6 / mired）。

    HA 2022.11 起实体报 `color_temp_kelvin` / `min_color_temp_kelvin` /
    `max_color_temp_kelvin`；更早的集成只有 `color_temp` / `min_mireds` /
    `max_mireds`。mireds 与 K 互为倒数，所以 min_mireds 对应 max_kelvin。
    任一侧缺失就不猜：面板宁可不画色温滑杆，也不锁死一个假区间。
    """
    def _k(key, mired_key):
        value = _ha_num(attrs.get(key))
        if value and value > 0:
            return int(round(value))
        mired = _ha_num(attrs.get(mired_key))
        if mired and mired > 0:
            return int(round(1_000_000 / mired))
        return None

    current = _k("color_temp_kelvin", "color_temp")
    low = _k("min_color_temp_kelvin", "max_mireds")
    high = _k("max_color_temp_kelvin", "min_mireds")
    if low is not None and high is not None and low > high:
        low, high = high, low
    return current, low, high


def _ha_device_payload(hass, device, entities, kind, area_registry):
    """生成一间设备的归一化卡片数据；只返回面板需要的字段。"""
    room = _room_name_from_registry(
        area_registry, getattr(device, "area_id", None))
    name = _ha_display_name(device, room, kind)
    model = getattr(device, "model", None)
    manufacturer = getattr(device, "manufacturer", None)
    platforms = sorted(_ha_entity_platforms(entities))
    base = {
        "device_id": getattr(device, "id", ""),
        "name": name,
        "room": room,
        "domain": kind,
        "type_label": _HA_TYPE_LABELS.get(kind, "设备"),
        "model": model if isinstance(model, str) else "",
        "manufacturer": manufacturer if isinstance(manufacturer, str) else "",
        "platforms": platforms,
    }

    if kind == "light":
        entity = _ha_first(entities, "light")
        if entity is None:
            return None
        state = _ha_state_of(hass, entity.entity_id)
        attrs = _ha_attrs(state)
        online = _ha_online(state)
        brightness = attrs.get("brightness")
        modes = attrs.get("supported_color_modes")
        features = attrs.get("supported_features")
        if isinstance(modes, (list, tuple, set)) and modes:
            supports_brightness = any(
                str(mode) != "onoff" for mode in modes
            ) or brightness is not None
        elif isinstance(features, int):
            # 现代 HA 灯多数会报 supported_color_modes；没有该字段的旧集成
            # 用 0 判纯开关，其余保留旧的“有滑杆”行为。
            supports_brightness = bool(features & 1) or features != 0
        else:
            supports_brightness = True
        level = 0
        if online and state.state == "on" and isinstance(brightness, (int, float)):
            level = max(0, min(100, round(float(brightness) / 255.0 * 100)))
        # 详情面板用：色温（K）与效果列表。能力判据仍看 supported_color_modes，
        # 不因为某个灯「碰巧报了 color_temp_kelvin」就认定它支持调色温。
        kelvin, min_kelvin, max_kelvin = _ha_kelvin_range(attrs)
        mode_set = {str(mode) for mode in modes} if isinstance(
            modes, (list, tuple, set)) else set()
        supports_color_temp = (
            "color_temp" in mode_set
            or (kelvin is not None and min_kelvin is not None and max_kelvin is not None)
        )
        effect_list = [
            str(item) for item in (attrs.get("effect_list") or [])
            if isinstance(item, str) and item
        ]
        effect = attrs.get("effect")
        base.update({
            "id": entity.entity_id,
            "entity_id": entity.entity_id,
            "online": online,
            "on": bool(online and state.state == "on"),
            "level": level,
            "supports_brightness": bool(supports_brightness),
            "supports_color_temp": bool(supports_color_temp),
            "kelvin": kelvin if supports_color_temp else None,
            "min_kelvin": min_kelvin if supports_color_temp else None,
            "max_kelvin": max_kelvin if supports_color_temp else None,
            "effect": effect if isinstance(effect, str) else "",
            "effects": effect_list,
        })
        return base

    if kind == "climate":
        entity = _ha_first(entities, "climate")
        if entity is None:
            return None
        state = _ha_state_of(hass, entity.entity_id)
        attrs = _ha_attrs(state)
        online = _ha_online(state)
        mode = state.state if online else "unavailable"
        target = attrs.get("temperature")
        current = attrs.get("current_temperature")
        base.update({
            "id": entity.entity_id,
            "entity_id": entity.entity_id,
            "online": online,
            "on": bool(online and mode not in ("off", "unavailable", "unknown")),
            "mode": mode,
            "target": target if isinstance(target, (int, float)) else None,
            "current": current if isinstance(current, (int, float)) else None,
            "fan": attrs.get("fan_mode") or "",
            "fan_modes": [
                str(item) for item in (attrs.get("fan_modes") or [])
            ],
            "hvac_modes": [
                str(item) for item in (attrs.get("hvac_modes") or [])
            ],
            "min_temp": attrs.get("min_temp") if isinstance(
                attrs.get("min_temp"), (int, float)) else 16,
            "max_temp": attrs.get("max_temp") if isinstance(
                attrs.get("max_temp"), (int, float)) else 30,
            "humidity": attrs.get("current_humidity") if isinstance(
                attrs.get("current_humidity"), (int, float)) else None,
            # 详情面板用：步进、摆风与预设。缺哪个就不画哪个，不编默认值。
            "target_step": _ha_num(attrs.get("target_temp_step")) or 0.5,
            "swing_mode": attrs.get("swing_mode") or "",
            "swing_modes": [
                str(item) for item in (attrs.get("swing_modes") or [])
            ],
            # v2.3.8：HA 2023.12 起气候实体把摆风拆成了**两路独立属性**——
            # swing_mode（上下）与 swing_horizontal_mode（左右），各带自己的
            # *_modes 能力表。此前只透传 swing_mode，支持左右摆风的空调在小程序里
            # 永远只会出现一个摆风控件（用户报「只有上下摆风」）。
            # 缺属性就留空/空表：不编能力，前端按"有表才画"处理。
            "swing_horizontal_mode": attrs.get("swing_horizontal_mode") or "",
            "swing_horizontal_modes": [
                str(item) for item in (attrs.get("swing_horizontal_modes") or [])
            ],
            "preset_mode": attrs.get("preset_mode") or "",
            "preset_modes": [
                str(item) for item in (attrs.get("preset_modes") or [])
            ],
        })
        return base

    if kind == "media_player":
        # 不能取"第一个"：多入口集成里可能是能力子集实体（_play_control），
        # 会让随机/循环/音源按钮点了被 HA 拒（见 _ha_media_entity 注释）
        entity = _ha_media_entity(hass, entities)
        if entity is None:
            return None
        state = _ha_state_of(hass, entity.entity_id)
        attrs = _ha_attrs(state)
        online = _ha_online(state)
        state_raw = str(getattr(state, "state", "") or "")
        playing = bool(online and state_raw == "playing")

        def _text(key: str) -> str:
            value = attrs.get(key)
            return value.strip() if isinstance(value, str) and value.strip() else ""

        def _num(key: str):
            value = attrs.get(key)
            try:
                number = float(value)
            except (TypeError, ValueError, OverflowError):
                # OverflowError：设备属性里塞了 10**400 这种大整数时 float() 会抛，
                # 它不是 ValueError 的子类，漏接就把异常炸进整份设备列表（10-05 审计 #3 的同型坑）。
                return None
            # NaN / inf / 负数一律当"没有"：媒体时长与进度只会是非负数，把脏值
            # 透给前端会变成 NaN% 的进度条。
            return number if math.isfinite(number) and number >= 0 else None

        title = _text("media_title")
        artist = _text("media_artist")
        album = _text("media_album_name")
        # MediaPlayerEntityFeature 位（HA 稳定枚举）：1 PAUSE / 4 VOLUME_SET /
        # 8 VOLUME_MUTE / 16 PREVIOUS / 32 NEXT / 2048 SELECT_SOURCE /
        # 32768 SHUFFLE_SET / 262144 REPEAT_SET。设备报 0（老集成不填）时按
        # HTTP 上通用的"能播就能上下曲"退让，避免全灰——但音量/音源必须有位。
        features = int(_num("supported_features") or 0)
        volume_raw = attrs.get("volume_level")
        try:
            volume_pct = int(round(float(volume_raw) * 100))
            volume_pct = max(0, min(100, volume_pct))
        except (TypeError, ValueError, OverflowError):
            volume_pct = None
        sources = [s for s in (attrs.get("source_list") or [])
                   if isinstance(s, str) and s.strip()][:12]
        picture = _text("entity_picture")
        if picture.startswith("/api/"):
            # HA 的封面是**要鉴权**的代理地址；浏览器这边经 nginx 的 /api/ha/
            # 前缀拿（token 由 nginx 注入，不进浏览器），否则封面恒 401。
            picture = "/api/ha/" + picture[len("/api/"):]
        duration = _num("media_duration")
        position = _num("media_position")
        base.update({
            "id": entity.entity_id,
            "entity_id": entity.entity_id,
            "online": online,
            "playing": playing,
            "media_state": state_raw,
            "track": title or "待机",
            "artist": artist or name,
            "album": album,
            "art": picture,
            "duration": int(duration or 0),
            "position": int(position or 0),
            "volume": volume_pct,
            "muted": bool(attrs.get("is_volume_muted")),
            "source": _text("source"),
            "sources": sources,
            "shuffle": bool(attrs.get("shuffle")),
            "repeat": _text("repeat"),
            "can_prev": bool(features & 16) or not features,
            "can_next": bool(features & 32) or not features,
            # v2.4.3：SEEK 是 supported_features 的第 2 位。详情页的进度条改成可拖
            # 之后必须能隐藏——不支持 seek 的播放器（部分电视/音箱）拖了只会报错。
            "can_seek": bool(features & 2) or not features,
            "can_volume": bool(features & 4) or volume_pct is not None,
            "can_mute": bool(features & 8),
            "can_source": bool(features & 2048) and bool(sources),
            "can_shuffle": bool(features & 32768),
            "can_repeat": bool(features & 262144),
            "_has_title": bool(title),
            "_platforms": set(platforms),
        })
        return base

    if kind == "cover":
        entity = _ha_first(entities, "cover")
        if entity is None:
            return None
        state = _ha_state_of(hass, entity.entity_id)
        attrs = _ha_attrs(state)
        online = _ha_online(state)
        raw = str(getattr(state, "state", "") or "")
        position = _ha_num(attrs.get("current_position"))
        has_position = position is not None and 0 <= position <= 100
        base.update({
            "id": entity.entity_id,
            "entity_id": entity.entity_id,
            "online": online,
            # 开合语义：open/opening 算「开着」；closing/closed 算「关着」
            "on": bool(online and raw in ("open", "opening")),
            # 运动中：给界面一个「正在动」的瞬时态，避免用户以为没响应
            "moving": bool(online and raw in ("opening", "closing")),
            # 没有 current_position 的窗帘（只能开/关的）→ None，界面不画滑杆
            "position": int(round(position)) if has_position else None,
            "supports_position": bool(has_position),
            "device_class": str(attrs.get("device_class") or ""),
        })
        return base

    if kind == "switch":
        entity = _ha_first(entities, "switch")
        if entity is None:
            return None
        state = _ha_state_of(hass, entity.entity_id)
        attrs = _ha_attrs(state)
        online = _ha_online(state)
        base.update({
            "id": entity.entity_id,
            "entity_id": entity.entity_id,
            "online": online,
            "on": bool(online and str(getattr(state, "state", "")) == "on"),
            "device_class": str(attrs.get("device_class") or ""),
            # v2.3.9：插座/开关上挂的功率、电量、温度等读数（没挂就是空表）
            "readings": _ha_aux_readings(hass, entities),
        })
        return base

    if kind == "lock":
        entity = _ha_first(entities, "lock")
        if entity is None:
            return None
        state = _ha_state_of(hass, entity.entity_id)
        attrs = _ha_attrs(state)
        online = _ha_online(state)
        raw = str(getattr(state, "state", "") or "")
        battery = _ha_num(attrs.get("battery_level"))
        base.update({
            "id": entity.entity_id,
            "entity_id": entity.entity_id,
            "online": online,
            # 只有 locked 才是「锁上」；locking/unlocking/jammed/open 都不算，
            # 界面据此显示「未上锁 / 动作中 / 卡住」而不是含糊的一个开关
            "locked": bool(online and raw == "locked"),
            "lock_state": raw,
            "battery": int(round(battery)) if battery is not None else -1,
        })
        return base

    if kind == "fan":
        entity = _ha_first(entities, "fan")
        if entity is None:
            return None
        state = _ha_state_of(hass, entity.entity_id)
        attrs = _ha_attrs(state)
        online = _ha_online(state)
        pct = _ha_num(attrs.get("percentage"))
        base.update({
            "id": entity.entity_id,
            "entity_id": entity.entity_id,
            "online": online,
            "on": bool(online and str(getattr(state, "state", "")) == "on"),
            # 支持调速才给百分比（HA fan 的 percentage 可缺省）
            "percentage": int(round(pct)) if pct is not None and 0 <= pct <= 100 else -1,
            "preset_mode": str(attrs.get("preset_mode") or ""),
        })
        return base

    if kind == "input_boolean":
        entity = _ha_first(entities, "input_boolean")
        if entity is None:
            return None
        state = _ha_state_of(hass, entity.entity_id)
        base.update({
            "id": entity.entity_id,
            "entity_id": entity.entity_id,
            "online": _ha_online(state),
            "on": bool(_ha_online(state)
                       and str(getattr(state, "state", "")) == "on"),
        })
        return base

    if kind == "button":
        entity = _ha_first(entities, "button")
        if entity is None:
            return None
        state = _ha_state_of(hass, entity.entity_id)
        base.update({
            "id": entity.entity_id,
            "entity_id": entity.entity_id,
            "online": _ha_online(state),
            # 按钮没有开合语义，只能按一下；界面渲染成「按下」动作卡
            "on": False,
        })
        return base

    if kind == "binary_sensor":
        entity = _ha_first(entities, "binary_sensor")
        if entity is None:
            return None
        state = _ha_state_of(hass, entity.entity_id)
        attrs = _ha_attrs(state)
        online = _ha_online(state)
        device_class = str(attrs.get("device_class") or "")
        label, on_text, off_text = _HA_BINARY_LABELS.get(
            device_class, ("感应器", "触发", "正常"))
        raw = str(getattr(state, "state", "") or "")
        # v2.3.9：离线/不可用绝不能落到 off_text——水浸/烟感离线显示"正常"
        # 是安全方向上的误报，只读卡片也要说实话。
        if not online:
            value_text = "离线"
        elif raw == "on":
            value_text = on_text
        else:
            value_text = off_text
        base.update({
            "id": entity.entity_id,
            "entity_id": entity.entity_id,
            "online": online,
            "on": bool(online and raw == "on"),
            "device_class": device_class,
            # 文案在加载项归一（设备 class → 人类可读），小程序不再维护第二张表
            "kind_label": label,
            "value": value_text,
            "readings": _ha_aux_readings(hass, entities),
        })
        return base

    if kind == "other":
        entity = None
        for candidate in entities:
            if not _ha_entity_usable(candidate):
                continue
            if _ha_entity_domain(candidate) in _HA_OTHER_DOMAINS:
                entity = candidate
                break
        if entity is None:
            # v2.4.7：**第二道闸**。v2.4.6 只把「未知业务域归 other」改在
            # `_ha_primary_type`，而这里仍按 `_HA_OTHER_DOMAINS` 白名单挑实体，
            # 挑不到就 `return None` ⇒ 整台设备在载荷层被再丢一次，分类层的修改
            # 等于白改——用户实测「新加的设备在 Web 和小程序里都不出现」正是这条。
            # 与分类层同口径：只要还有一个非系统域的可用实体，就用它做只读卡。
            # sensor 排到最后：一台设备同时有读数与设备面实体时，卡片不该顶着
            # "Bridge LQI" 这种诊断读数。
            ranked = sorted(
                entities,
                key=lambda candidate: _ha_entity_domain(candidate) == "sensor",
            )
            for candidate in ranked:
                if not _ha_entity_usable(candidate):
                    continue
                if _ha_entity_domain(candidate) in _HA_IGNORE_ONLY_DOMAINS:
                    continue
                entity = candidate
                break
        if entity is None:
            return None
        state = _ha_state_of(hass, entity.entity_id)
        attrs = _ha_attrs(state)
        online = _ha_online(state)
        raw = str(getattr(state, "state", "") or "")
        base.update({
            "id": entity.entity_id,
            "entity_id": entity.entity_id,
            "online": online,
            # 兜底卡只读：值就是 HA 的状态原样（不做猜测性翻译）
            "value": raw if online else "离线",
            "unit": str(attrs.get("unit_of_measurement") or ""),
            "kind_label": _HA_TYPE_LABELS.get(
                _ha_entity_domain(entity), "其他设备"),
            "readonly": True,
            "readings": _ha_aux_readings(hass, entities),
        })
        return base

    if kind == "alarm":
        entity = _ha_first(entities, "alarm_control_panel")
        if entity is None:
            return None
        state = _ha_state_of(hass, entity.entity_id)
        online = _ha_online(state)
        raw = str(getattr(state, "state", "") or "")
        base.update({
            "id": entity.entity_id,
            "entity_id": entity.entity_id,
            "online": online,
            # 文案在加载项归一（armed_away → 离家布防），前端不维护第二张表
            "value": (_HA_ALARM_STATES.get(raw, raw) if online else "离线"),
            "kind_label": "安防",
            "alarm_state": raw,
            "triggered": bool(online and raw == "triggered"),
            "readonly": True,
        })
        return base

    if kind == "sensor":
        readings = {}
        for entity in entities:
            if not _ha_entity_usable(entity):
                continue
            if _ha_entity_domain(entity) != "sensor":
                continue
            state = _ha_state_of(hass, entity.entity_id)
            attrs = _ha_attrs(state)
            device_class = attrs.get("device_class")
            if device_class in _HA_ENV_SENSOR_CLASSES:
                readings.setdefault(device_class, (entity, state, attrs))
        if not readings:
            return None
        primary = None
        for device_class in ("temperature", "humidity"):
            candidate = readings.get(device_class)
            if candidate is not None and _ha_online(candidate[1]):
                primary = candidate
                break
        primary = primary or (
            readings.get("temperature")
            or readings.get("humidity")
            or next(iter(readings.values()))
        )
        entity, state, attrs = primary
        online = any(_ha_online(item[1]) for item in readings.values())
        value = state.state if state is not None else "—"
        unit = attrs.get("unit_of_measurement") or "°"
        sub_parts = []
        humidity = readings.get("humidity")
        if humidity and primary[0] is not humidity[0] and _ha_online(humidity[1]):
            hum_state = humidity[1]
            if hum_state is not None:
                sub_parts.append("湿度 " + str(hum_state.state) + "%")
        base.update({
            "id": entity.entity_id,
            "entity_id": entity.entity_id,
            "online": online,
            "value": value,
            "unit": unit,
            "sub": " · ".join(sub_parts),
        })
        return base

    if kind == "keypad":
        events = [
            entity for entity in entities
            if _ha_entity_usable(entity) and _ha_entity_domain(entity) == "event"
        ]
        if not events:
            return None
        buttons = []
        for index, entity in enumerate(events, 1):
            match = re.search(r"(\d+)\s*$", entity.entity_id)
            buttons.append(match.group(1) if match else str(index))
        online = any(
            _ha_online(_ha_state_of(hass, entity.entity_id))
            for entity in events
        )
        base.update({
            "id": getattr(device, "id", ""),
            "entity_id": events[0].entity_id,
            "online": online,
            "buttons": buttons,
        })
        return base

    if kind == "voice":
        entity = _ha_first(entities, "assist_satellite")
        if entity is None:
            return None
        state = _ha_state_of(hass, entity.entity_id)
        base.update({
            "id": entity.entity_id,
            "entity_id": entity.entity_id,
            "online": _ha_online(state),
        })
        return base

    return None


def _ha_media_rank(payload):
    """同一房间内重复播放入口排序：可用 > 有曲目 > 实体入口 > 慧尖硬件。"""
    return (
        0 if payload.get("room") else 1,
        0 if payload.get("online") else 1,
        0 if payload.get("_has_title") else 1,
        0 if "music_assistant" not in (payload.get("_platforms") or set()) else 1,
        0 if payload.get("manufacturer") == "huijian" else 1,
    )


def _ha_scene_room(
    attrs, entity_by_id, device_by_id, area_registry, entity=None,
) -> str:
    targets = attrs.get("entity_id")
    if isinstance(targets, str):
        targets = [targets]
    if isinstance(targets, list):
        for target in targets:
            target_entity = entity_by_id.get(target)
            if target_entity is None:
                continue
            room = _room_name_from_registry(
                area_registry, getattr(target_entity, "area_id", None))
            if room:
                return room
            device = device_by_id.get(getattr(target_entity, "device_id", None))
            if device is None:
                continue
            room = _room_name_from_registry(
                area_registry, getattr(device, "area_id", None))
            if room:
                return room
    # 场景本体可能被显式挂到某个区域；快捷按钮没有目标实体，也走这条。
    if entity is not None:
        room = _room_name_from_registry(
            area_registry, getattr(entity, "area_id", None))
        if room:
            return room
        device = device_by_id.get(getattr(entity, "device_id", None))
        if device is not None:
            room = _room_name_from_registry(
                area_registry, getattr(device, "area_id", None))
            if room:
                return room
    return ""


# v2.3.9：一台设备多个独立回路（三键墙面板 / 双路插座 / 双开窗帘）——
# 每路都是用户要单独控制的实体，必须各出一张卡。灯/空调/媒体/传感器仍按
# "一台设备一张卡"，避免灯组被炸成好几张。
_HA_MULTI_ENTITY_KINDS = frozenset({"switch", "cover", "fan", "lock"})


def _ha_entity_label(hass, entity, fallback: str, index: int) -> str:
    """同一台设备拆卡时的命名：优先实体 friendly_name，重名才退化成「名 2」。"""
    state = _ha_state_of(hass, getattr(entity, "entity_id", ""))
    label = str(_ha_attrs(state).get("friendly_name") or "").strip()
    if not label or label == fallback:
        return "{} {}".format(fallback, index)
    return label


def _ha_multi_entity_payloads(hass, device, entities, kind, area_registry,
                              primary) -> list:
    """把同域的第 2..N 个实体拆成独立卡片。

    根因（v2.3.9）：_ha_device_payload 一律 `_ha_first(entities, domain)`，只取
    第一个实体——多回路设备的其余回路在载荷里**根本不存在**，小程序与 Web 既
    看不见也控不了。主卡不可用（None）时不再拆，保持"不可用就不显示"的口径。
    """
    if not isinstance(primary, dict):
        return []
    out = []
    index = 0
    for entity in entities:
        if not _ha_entity_usable(entity):
            continue
        if _ha_entity_domain(entity) != kind:
            continue
        index += 1
        if index == 1:
            continue        # 第一路就是主卡，别重复
        extra = _ha_device_payload(hass, device, [entity], kind, area_registry)
        if extra is None:
            continue
        extra["name"] = _ha_entity_label(
            hass, entity, extra.get("name") or "", index)
        out.append(extra)
    return out


def _ha_merge_media(media):
    """按归一化名称合并重复播放入口，但每间房各保留一张。

    名称相同不代表是同一只音箱：两个房间各有一个「小爱音箱」都应保留。
    同房间的多个入口（Apple TV / Music Assistant / 小米实体）只留最优的一张；
    有房间版本时丢弃未分配房间的重复入口；全部未分配时只保留慧尖硬件。
    """
    media_groups = {}
    for payload in media:
        media_groups.setdefault(_ha_media_key(payload["name"]), []).append(payload)
    chosen_media = []
    for group in media_groups.values():
        by_room = {}
        for payload in group:
            room = str(payload.get("room") or "").strip()
            by_room.setdefault(room, []).append(payload)
        rooms = sorted(room for room in by_room if room)
        if rooms:
            for room in rooms:
                items = sorted(by_room[room], key=_ha_media_rank)
                chosen_media.append(items[0])
        else:
            # 全部未分配时只保留慧尖硬件；不能只看排序第一名，否则同名
            # 非慧尖在线播放器会把离线的 HUIJIAN-EB60 挤掉。
            items = sorted(
                (item for item in by_room.get("", [])
                 if item.get("manufacturer") == "huijian"),
                key=_ha_media_rank,
            )
            if items:
                chosen_media.append(items[0])
    return chosen_media


def _iter_child_devices(device_registry) -> list:
    """HA 2026.12 的子设备容器；旧 HA 没有这个属性 → 空列表（行为不变）。

    背景：2026.12 起设备注册表把"父设备的一个逻辑部分"抽成 `ChildDeviceEntry`，
    单独放在 `device_registry.child_devices` 里，**不再出现在 `.devices` 中**。
    """
    children = getattr(device_registry, "child_devices", None)
    if children is None:
        return []
    try:
        return list(children)
    except TypeError:  # noqa: BLE001 - 形态不认识就当没有子设备
        return []


class _ChildDeviceView:
    """子设备的展示面：自身身份字段 + 从父设备借来的厂商/型号。

    子设备没有 `manufacturer` / `model` / `entry_type`（这些只在 `DeviceEntry` 上），
    直接访问会走 HA 的兼容垫片并打弃用告警；面板要的是"这台设备长什么样"，
    所以展示性字段从父设备借，身份字段（id/name/area/disabled）用自己的。
    """

    __slots__ = (
        "id", "name", "name_by_user", "area_id", "disabled_by", "entry_type",
        "manufacturer", "model", "via_device_id", "identifiers",
        "parent_device_id",
    )

    def __init__(self, device, parent) -> None:
        self.id = getattr(device, "id", None)
        self.name = getattr(device, "name", None)
        self.name_by_user = getattr(device, "name_by_user", None)
        self.area_id = getattr(device, "area_id", None)
        self.disabled_by = getattr(device, "disabled_by", None)
        self.parent_device_id = getattr(device, "parent_device_id", None)
        self.entry_type = None
        self.identifiers = tuple(getattr(device, "identifiers", ()) or ())
        self.manufacturer = getattr(parent, "manufacturer", None) if parent else None
        self.model = getattr(parent, "model", None) if parent else None
        self.via_device_id = (
            getattr(parent, "via_device_id", None) if parent else None)


def _build_ha_overview(hass) -> dict:
    """聚合全屋其他 HA 设备与场景/快捷按钮（不包含本集成开窗器）。"""
    area_registry = _room_registry(hass)
    device_registry = dr.async_get(hass)
    entity_registry = er.async_get(hass)
    devices = list(iter_devices(device_registry))
    entity_by_id = {}
    by_device = {}
    for entity in entity_registry.entities.values():
        entity_by_id[entity.entity_id] = entity
        if getattr(entity, "device_id", None):
            by_device.setdefault(entity.device_id, []).append(entity)
    device_by_id = {getattr(device, "id", None): device for device in devices}
    # v2.4.8（HA 2026.12 设备层级）：子设备**不在** `device_registry.devices` 里，
    # 而在独立的 `child_devices` 容器（`ChildDeviceEntry`）。只读 `.devices` 会让
    # "一个物理设备拆成多个逻辑设备"的子设备整台消失——现场就是 ZHA 两路开关的
    # 两个 Channel（3d 打印区域里唯一能出卡的两台），于是那间区域连一张卡都没有、
    # 房间 tab 也不出现。这里把子设备一起纳入，并把展示用的厂商/型号从父设备借来。
    seen_ids = {getattr(device, "id", None) for device in devices}
    for child in _iter_child_devices(device_registry):
        child_id = getattr(child, "id", None)
        if child_id and child_id not in seen_ids:
            seen_ids.add(child_id)
            parent = device_by_id.get(
                getattr(child, "parent_device_id", None))
            devices.append(_ChildDeviceView(child, parent))
    device_by_id = {getattr(device, "id", None): device for device in devices}
    area_names = _ha_area_names(area_registry)

    payloads = []
    for device in devices:
        if getattr(device, "disabled_by", None):
            continue
        if getattr(device, "entry_type", None) == "service":
            continue
        entities = by_device.get(getattr(device, "id", None), [])
        if not entities:
            continue
        kind = _ha_primary_type(hass, entities)
        if kind is None:
            continue
        payload = _ha_device_payload(hass, device, entities, kind, area_registry)
        if payload is not None:
            payloads.append(payload)
        if kind in _HA_MULTI_ENTITY_KINDS:
            payloads.extend(_ha_multi_entity_payloads(
                hass, device, entities, kind, area_registry, payload))

    # 同一只音箱可能同时有 Apple TV / Music Assistant / Xiaomi 入口；按归一化
    # 名称 + 房间合并，同房只留最优入口。没有房间的 Music Assistant 虚拟播放器
    # （Web / YW-Studio）不进面板，但 HUIJIAN-EB60 这种慧尖语音硬件保留。
    media = [p for p in payloads if p["domain"] == "media_player"]
    others = [p for p in payloads if p["domain"] != "media_player"]
    payloads = others + _ha_merge_media(media)
    for payload in payloads:
        payload.pop("_has_title", None)
        payload.pop("_platforms", None)

    order = {name: index for index, name in enumerate(area_names)}
    payloads.sort(key=lambda p: (
        order.get(p.get("room") or "", len(order) + 1),
        _HA_TYPE_ORDER.get(p.get("domain"), 99),
        p.get("name") or "",
    ))

    scenes = []
    for state in _ha_all_states(hass):
        entity_id = getattr(state, "entity_id", "")
        if entity_id.startswith("scene."):
            attrs = _ha_attrs(state)
            scenes.append({
                "id": entity_id,
                "name": attrs.get("friendly_name") or entity_id,
                "kind": "scene",
                "room": _ha_scene_room(
                    attrs, entity_by_id, device_by_id, area_registry,
                    entity_by_id.get(entity_id)),
            })
        elif entity_id.startswith("input_button."):
            attrs = _ha_attrs(state)
            scenes.append({
                "id": entity_id,
                "name": attrs.get("friendly_name") or entity_id,
                "kind": "button",
                "room": _ha_scene_room(
                    attrs, entity_by_id, device_by_id, area_registry,
                    entity_by_id.get(entity_id)),
            })
        elif entity_id.startswith("script."):
            # v2.4.0：脚本此前**完全不可见**（场景栏只收 scene.* 与 input_button.*），
            # 而 ha_bridge 的白名单早就支持 script.turn_on。归成"可执行卡片"，
            # 与小程序的场景/快捷同栏，执行仍走 scene_exec → press → turn_on。
            attrs = _ha_attrs(state)
            scenes.append({
                "id": entity_id,
                "name": attrs.get("friendly_name") or entity_id,
                "kind": "script",
                "room": _ha_scene_room(
                    attrs, entity_by_id, device_by_id, area_registry,
                    entity_by_id.get(entity_id)),
            })
    # Scenes first (design's 观影), then shortcuts (打开/关闭).
    scenes.sort(key=lambda item: 0 if item.get("kind") == "scene" else 1)

    return {
        "devices": payloads,
        "scenes": scenes,
        "areas": area_names,
    }


class WindowGatewayHaOverviewView(http.HomeAssistantView):
    """v2.3.0：Web 面板用——其它 HA 设备 + 场景/快捷 + 区域顺序。"""

    url = "/api/window_controller_gateway/ha_overview"
    name = "api:window_controller_gateway:ha_overview"

    async def get(self, request):
        hass = request.app["hass"]
        try:
            return self.json(_build_ha_overview(hass))
        except Exception:  # noqa: BLE001 - 全屋卡片是增强面，不能拖垮开窗器面板
            _LOGGER.exception("ha_overview 构建失败，保留上一轮卡片")
            return self.json(
                {"devices": [], "scenes": [], "areas": [], "error": "unavailable"},
                status_code=503,
            )
