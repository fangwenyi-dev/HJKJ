"""REST API bridge exposing the device registry to the add-on Web UI.

Home Assistant Core only exposes the device registry over WebSocket
(``config/device_registry/list``), not REST. The add-on Web UI (ingress) can
only use REST via the Supervisor proxy (``/api/ha/`` -> ``http://supervisor/core/api/``).
This view serializes the device registry from inside HA so the Web UI can list
gateway (parent) and child devices for a given config entry.
"""
from __future__ import annotations

import logging

from homeassistant.components import http
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from .const import DOMAIN, HUB_DATA_KEY
# v2.5.3（审计 C）：全屋目录纯映射已搬到 ha_overview.py；星号 re-export 保持
# `api._build_ha_overview` / `api._ha_*` 旧调用面（测试与历史消费方）可用。
from .ha_overview import *  # noqa: F401,F403
from .ha_overview import (  # noqa: F401 - 显式导入供本文件视图使用，消除 F405
    _build_ha_overview, _ha_area_options, _room_name_from_registry, _room_registry)
from .utils import get_device_config_entry_ids, iter_devices

_LOGGER = logging.getLogger(__name__)


def _is_admin_request(request) -> bool:
    """INT-1（2026-12-29 深审复核）：hub 绑定/成员管理面要求 HA 管理员。

    `requires_auth = True` 只证明「已认证」——任意普通 HA 家庭成员账号都能建
    长期访问令牌，直连 REST 即可读 owner 绑定码、轮换码、踢成员。绑定码是
    「HA 实例 ↔ 微信账号」的绑定凭据，成员管理是主人侧操作，与语音加载项
    M12 同口径：配置级写/敏感读要求管理员，设备控制读面保持登录可用。
    生产路径（aiohttp Request，必有 `.get`）缺 hass_user 时按非管理员
    fail-closed；没有映射接口的极简测试桩维持旧行为（放行），认证闸仍由
    requires_auth 承担。hass_user 既支持 HA User 对象也支持测试里的 dict。
    """
    getter = getattr(request, "get", None)
    if not callable(getter):
        return True  # 极简测试桩：无 hass_user 可判
    try:
        user = getter("hass_user")
    except Exception:  # noqa: BLE001 —— 映射读取异常按非管理员处理
        return False
    if user is None:
        user = getattr(request, "hass_user", None)
    if user is None:
        return False
    if isinstance(user, dict):
        return bool(user.get("is_admin"))
    return bool(getattr(user, "is_admin", False))


_ADMIN_REQUIRED_HUB = {"enabled": False, "adminRequired": True,
                       "error": "admin_required"}


def async_setup_api(hass: HomeAssistant) -> None:
    """Register the device-list REST view."""
    hass.http.register_view(WindowGatewayDevicesView())
    hass.http.register_view(WindowGatewayHaOverviewView())
    hass.http.register_view(WindowGatewayAreasView())
    hass.http.register_view(WindowGatewaySecurityView())
    hass.http.register_view(WindowGatewayHubView())
    hass.http.register_view(WindowGatewayHubBindCodeView())
    hass.http.register_view(WindowGatewayHubMembersView())
    hass.http.register_view(WindowGatewayHubMemberRemoveView())
    hass.http.register_view(WindowGatewayHubMemberRenameView())


def _hub_view(hass, client, **flags) -> dict:
    """GET /hub 与三个 POST 的统一回包＝完整状态视图 + 巡查面 + 操作结果位。

    为什么不给一个窄包（只回 members）：面板唯一的渲染出口 applyHubStatus 吃的是
    完整视图，喂窄包会让它把 `connected`/`bindCode`/`memberCode` 当成缺失——
    用户点完「移除」，面板就在一张刚还在倒计时的有效码旁边显示"未连接 / ------"，
    直到下次手动刷新。

    channelVerify 也必须与状态同一个包：三个 POST 成功后前端会用回包重画整张
    hub 卡；旧实现只有 GET 带这个键，短包一到就把正常的巡查行改写成"未巡查"
    （缺字段被当成 ran=False），直到下一轮 30s 轮询才恢复。
    """
    view = client.status_view()
    view["enabled"] = True
    view["channelVerify"] = _channel_verify_view(hass)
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

        # INT-1 同批收窄（L-11 的带参旁路）：缺参已在 v1.7.12 收紧为本集成
        # 设备，但带**他集成**的 config_entry_id 仍会把别家设备/实体明细整体
        # 泄出。本视图语义是「本集成的设备」，外来条目一律回空（结构不变）。
        # 极简测试桩无 config_entries 时维持旧行为。
        if config_entry_id:
            ce = getattr(hass, "config_entries", None)
            if ce is not None:
                entry = ce.async_get_entry(config_entry_id)
                if entry is None or getattr(entry, "domain", None) != DOMAIN:
                    return self.json([])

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
                "area_id": str(getattr(device, "area_id", None) or ""),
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
        if not _is_admin_request(request):
            return self.json(dict(_ADMIN_REQUIRED_HUB), 403)
        hass = request.app["hass"]
        client = _hub_client(hass)
        if client is None:
            # 无长连也要回巡查面：healer 活在条目 setup 上，与云绑定无关
            return self.json({"enabled": False,
                              "channelVerify": _channel_verify_view(hass)})
        await client.maybe_refresh_members()
        return self.json(_hub_view(hass, client))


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
        if not _is_admin_request(request):
            return self.json(dict(_ADMIN_REQUIRED_HUB, refreshOk=False), 403)
        hass = request.app["hass"]
        client = _hub_client(hass)
        if client is None:
            return self.json({"enabled": False, "refreshOk": False,
                              "channelVerify": _channel_verify_view(hass)})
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
        return self.json(_hub_view(hass, client, refreshOk=bool(ok)))


class WindowGatewayHubMembersView(http.HomeAssistantView):
    """v1.7.47: 家庭成员列表（掩码 openid + mid 句柄）。

    只读，但**每次都经 hub 取**：成员关系的真相在云端，本地不留副本（留了就会与 hub 分叉）。
    老 hub 没有 /agent/members ⇒ 回 membersSupported=False，面板据此**禁用**成员区，
    而不是显示"读取失败"（那会让人以为云通道坏了）。
    """

    url = "/api/window_controller_gateway/hub/members"
    name = "api:window_controller_gateway:hub:members"

    async def get(self, request):
        if not _is_admin_request(request):
            return self.json(dict(_ADMIN_REQUIRED_HUB, ok=False, members=[],
                                  membersSupported=False), 403)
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
        if not _is_admin_request(request):
            return self.json(dict(_ADMIN_REQUIRED_HUB, removedOk=False), 403)
        hass = request.app["hass"]
        client = _hub_client(hass)
        if client is None:
            return self.json({"enabled": False, "removedOk": False,
                              "channelVerify": _channel_verify_view(hass)})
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
        return self.json(_hub_view(hass, client, removedOk=bool(removed)))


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
        if not _is_admin_request(request):
            return self.json(dict(_ADMIN_REQUIRED_HUB, renameOk=False), 403)
        hass = request.app["hass"]
        client = _hub_client(hass)
        if client is None:
            return self.json({"enabled": False, "renameOk": False,
                              "channelVerify": _channel_verify_view(hass)})
        try:
            payload = await request.json()
        except Exception:  # noqa: BLE001
            payload = {}
        # 审计 2026-09-30 A-3 同族：判据与上方移除视图对齐（isinstance，非 `or {}`）
        body = payload if isinstance(payload, dict) else {}
        mid = str(body.get("mid") or "")
        name = body.get("name")
        ok = await client.set_member_alias(mid, name)
        return self.json(_hub_view(hass, client, renameOk=bool(ok)))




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


class WindowGatewayAreasView(http.HomeAssistantView):
    """Web「设置房间」用：HA 区域 ID+名称列表（不依赖全屋设备目录）。"""

    url = "/api/window_controller_gateway/areas"
    name = "api:window_controller_gateway:areas"

    async def get(self, request):
        hass = request.app["hass"]
        return self.json({"areas": _ha_area_options(_room_registry(hass))})
