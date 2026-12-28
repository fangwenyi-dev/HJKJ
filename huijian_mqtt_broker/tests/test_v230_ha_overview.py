"""v2.3.0：Web 面板的全屋 HA 设备/场景视图。

这层是设计稿 v3 的落地后端：把 HA 注册表归一成灯/空调/媒体/传感器/四键/
语音，并合并同一只音箱的多个入口。测试守的是“只给用户设备、不把系统件
和区域聚合器泄进来”这条边界，以及 HomePod/小爱音箱不被拆成两张卡。
"""
from types import SimpleNamespace

from custom_components.window_controller_gateway import api as api_mod
from custom_components.window_controller_gateway import ha_overview as ho_mod


class _AreaReg:
    def __init__(self, areas):
        self.areas = dict(areas)

    def async_get_area(self, area_id):
        return self.areas.get(area_id)


class _DeviceReg:
    def __init__(self, devices):
        self.devices = list(devices)


class _EntityReg:
    def __init__(self, entities):
        self.entities = {entity.entity_id: entity for entity in entities}


class _State:
    def __init__(self, entity_id, state, attributes=None):
        self.entity_id = entity_id
        self.state = state
        self.attributes = attributes or {}


class _States:
    def __init__(self, states):
        self._states = {state.entity_id: state for state in states}

    def get(self, entity_id):
        return self._states.get(entity_id)

    def async_all(self):
        return list(self._states.values())


def _device(
    device_id, name, *, area_id=None, manufacturer="", model="",
    entry_type=None, disabled_by=None,
):
    return SimpleNamespace(
        id=device_id, name=name, name_by_user=None, area_id=area_id,
        manufacturer=manufacturer, model=model, entry_type=entry_type,
        disabled_by=disabled_by, via_device_id=None, identifiers=[],
    )


def _entity(entity_id, device_id, platform, *, disabled_by=None,
            entity_category=None):
    return SimpleNamespace(
        entity_id=entity_id, domain=entity_id.split(".", 1)[0],
        device_id=device_id, platform=platform, disabled_by=disabled_by,
        entity_category=entity_category, unique_id=entity_id,
    )


def _fixture():
    areas = {
        "area_living": SimpleNamespace(name="客厅"),
        "area_exhibit": SimpleNamespace(name="展厅"),
        "area_meeting": SimpleNamespace(name="会议室"),
        "area_office": SimpleNamespace(name="办公室"),
    }
    devices = [
        _device("d-living", "射灯", area_id="area_living",
                manufacturer="Tuya", model="Light controller"),
        _device("d-homepod-tv", "展厅", area_id="area_exhibit",
                manufacturer="Apple", model="HomePod Mini"),
        _device("d-homepod-ma", "展厅", area_id="area_exhibit",
                manufacturer="Apple", model="HomePod Mini"),
        _device("d-4key", "4键", area_id="area_exhibit",
                manufacturer="_TZ3000", model="TS0044"),
        _device("d-meeting-ac", "会议室空调", area_id="area_meeting",
                manufacturer="xiaomi", model="xiaomi.aircondition.mc9"),
        _device("d-office-ac", "办公室空调", area_id="area_office",
                manufacturer="xiaomi", model="xiaomi.aircondition.mc9"),
        _device("d-office-light", "射灯", area_id="area_office",
                manufacturer="_TZ3210", model="TS0502B"),
        _device("d-office-sensor", "温湿度传感器", area_id="area_office",
                manufacturer="_TZE284", model="TS0601"),
        _device("d-office-speaker", "小米小爱音箱Play 增强版",
                area_id="area_office", manufacturer="xiaomi",
                model="xiaomi.wifispeaker.l05c"),
        _device("d-office-speaker-ma", "小米小爱音箱Play 增强版 播放控制",
                manufacturer="xiaomi", model="xiaomi.wifispeaker.l05c"),
        _device("d-eb60", "HUIJIAN-EB60 媒体播放器",
                manufacturer="huijian", model="satellite"),
        _device("d-voice-new", "新", manufacturer="huijian", model="satellite"),
        _device("d-voice-pcb", "pcb001", manufacturer="huijian", model="satellite"),
        # 以下都是必须在视图外的主机/聚合/桥/手机/系统设备。
        _device("d-linus", "办公室", area_id="area_office",
                manufacturer="Linus Dashboard", model="Area Group"),
        _device("d-gw", "网关 0006", area_id="area_office",
                manufacturer="慧尖", model="慧尖开窗器网关"),
        _device("d-bridge", "Zigbee2MQTT Bridge", area_id="area_living",
                manufacturer="Zigbee2MQTT", model="Bridge"),
        _device("d-phone", "iPhone", manufacturer="Apple", model="iPhone"),
        _device("d-hassio", "Home Assistant Core",
                manufacturer="Home Assistant", model="Home Assistant Core",
                entry_type="service"),
        _device("d-virtual", "Web (Edge on Windows)", manufacturer="Google Inc.",
                model="Web Player"),
    ]
    entities = [
        # 展厅 HomePod：Apple TV 入口无曲目，Music Assistant 入口有曲目（应选它）。
        _entity("media_player.zhan_ting_zhan_ting", "d-homepod-tv", "apple_tv"),
        _entity("media_player.zhan_ting", "d-homepod-ma", "music_assistant"),
        # 小爱音箱：小米实体在办公室，Music Assistant 重复入口未分配（不得重复）。
        _entity("media_player.xiaomi_l05c_2127_play_control", "d-office-speaker",
                "xiaomi_miot"),
        _entity("media_player.xiaomi_l05c_play_control_ma",
                "d-office-speaker-ma", "music_assistant"),
        # 四键
        *[_entity(f"event.zhan_ting_4jian_button_{n}", "d-4key", "zha")
          for n in range(1, 5)],
        # 空调
        _entity("climate.xiaomi_mc9_0be5_air_conditioner", "d-meeting-ac",
                "xiaomi_miot"),
        _entity("climate.xiaomi_mc9_aeaf_air_conditioner", "d-office-ac",
                "xiaomi_miot"),
        # xiaomi_home 会在同一台空调设备下暴露维护/机内按键 event；它们不能
        # 把主控面 climate 抢成 keypad（现场截图：会议室/办公室空调变成 1-6 键）。
        *[_entity(
            f"event.xiaomi_cn_592929514_mc9_maint_{n}", "d-meeting-ac",
            "xiaomi_home")
          for n in range(1, 7)],
        # 灯：办公室主灯 + 客厅不可用灯
        _entity("light.ban_gong_shi_she_deng", "d-office-light", "zha"),
        _entity("light.she_deng", "d-living", "mqtt"),
        # 环境传感器（电池是 diagnostic，不属于主读数）
        _entity("sensor.office_temp", "d-office-sensor", "zha"),
        _entity("sensor.office_humidity", "d-office-sensor", "zha"),
        _entity("sensor.office_battery", "d-office-sensor", "zha",
                entity_category="diagnostic"),
        # 慧尖语音
        _entity("assist_satellite.new", "d-voice-new", "huijian_ai"),
        _entity("assist_satellite.pcb001", "d-voice-pcb", "huijian_ai"),
        # 应排除
        _entity("light.linus_office", "d-linus", "linus_dashboard"),
        _entity("cover.gw_window", "d-gw", "window_controller_gateway"),
        _entity("sensor.bridge_lqi", "d-bridge", "mqtt"),
        _entity("device_tracker.phone", "d-phone", "mobile_app"),
        _entity("update.core", "d-hassio", "hassio"),
        _entity("media_player.web", "d-virtual", "music_assistant"),
        _entity("media_player.huijian_eb60", "d-eb60", "music_assistant"),
    ]
    states = [
        _State("media_player.zhan_ting_zhan_ting", "idle", {
            "friendly_name": "展厅", "supported_features": 448439}),
        _State("media_player.zhan_ting", "idle", {
            "friendly_name": "展厅", "media_title": "真的爱你",
            "media_artist": "BEYOND", "supported_features": 8320575}),
        _State("media_player.xiaomi_l05c_2127_play_control", "idle", {
            "friendly_name": "小米小爱音箱Play 增强版 播放控制"}),
        _State("media_player.xiaomi_l05c_play_control_ma", "idle", {
            "friendly_name": "小米小爱音箱Play 增强版 播放控制"}),
        *[_State(f"event.zhan_ting_4jian_button_{n}", "unavailable", {
            "friendly_name": f"4键 Button {n}"}) for n in range(1, 5)],
        _State("climate.xiaomi_mc9_0be5_air_conditioner", "off", {
            "friendly_name": "会议室空调", "temperature": 24,
            "current_temperature": 7.5, "fan_mode": "level5",
            "fan_modes": ["auto"] + [f"level{i}" for i in range(1, 8)],
            "hvac_modes": ["auto", "heat", "fan_only", "off", "dry", "cool"],
            "min_temp": 16, "max_temp": 31}),
        *[_State(f"event.xiaomi_cn_592929514_mc9_maint_{n}", "unavailable", {
            "friendly_name": f"会议室空调 维护事件 {n}"})
          for n in range(1, 7)],
        _State("climate.xiaomi_mc9_aeaf_air_conditioner", "off", {
            "friendly_name": "办公室空调", "temperature": 26.5,
            "current_temperature": 9.1, "fan_mode": "level2",
            "fan_modes": ["auto"] + [f"level{i}" for i in range(1, 8)],
            "hvac_modes": ["auto", "heat", "fan_only", "off", "dry", "cool"],
            "min_temp": 16, "max_temp": 31}),
        _State("light.ban_gong_shi_she_deng", "off", {
            "friendly_name": "射灯", "supported_features": 40}),
        _State("light.she_deng", "unavailable", {
            "friendly_name": "射灯", "supported_features": 44}),
        _State("sensor.office_temp", "11.5", {
            "friendly_name": "温湿度传感器 温度", "device_class": "temperature",
            "unit_of_measurement": "°C"}),
        _State("sensor.office_humidity", "50.6", {
            "friendly_name": "温湿度传感器 湿度", "device_class": "humidity",
            "unit_of_measurement": "%"}),
        _State("sensor.office_battery", "36", {
            "friendly_name": "电池", "device_class": "battery"}),
        _State("assist_satellite.new", "unavailable", {"friendly_name": "新"}),
        _State("assist_satellite.pcb001", "unavailable", {"friendly_name": "pcb001"}),
        _State("light.linus_office", "on", {"friendly_name": "办公室"}),
        _State("cover.gw_window", "closed", {"friendly_name": "开窗器"}),
        _State("sensor.bridge_lqi", "120", {
            "friendly_name": "Bridge LQI", "device_class": "signal_strength"}),
        _State("device_tracker.phone", "home", {"friendly_name": "iPhone"}),
        _State("update.core", "off", {"friendly_name": "Core"}),
        _State("media_player.web", "idle", {"friendly_name": "Web"}),
        _State("media_player.huijian_eb60", "unavailable", {
            "friendly_name": "HUIJIAN-EB60 媒体播放器"}),
        _State("scene.guan_ying", "2026-10-20T07:03:43+00:00", {
            "friendly_name": "观影", "entity_id": ["light.ban_gong_shi_she_deng"]}),
        _State("input_button.da_kai", "2026-11-18T09:51:15+00:00", {
            "friendly_name": "打开"}),
        _State("input_button.guan_bi", "2026-11-18T06:54:38+00:00", {
            "friendly_name": "关闭"}),
    ]
    return areas, devices, entities, states


def _build(monkeypatch):
    areas, devices, entities, states = _fixture()
    hass = SimpleNamespace(states=_States(states), data={})
    # v2.5.3（审计 C）：_build_ha_overview 已搬去 ha_overview，patch 目标随之迁移；
    # dr/er 是模块对象，api_mod.dr 与 ho_mod.dr 同一对象，原 patch 照常生效。
    monkeypatch.setattr(ho_mod, "_room_registry", lambda _hass: _AreaReg(areas))
    monkeypatch.setattr(api_mod.dr, "async_get", lambda _hass: _DeviceReg(devices))
    monkeypatch.setattr(
        api_mod.er, "async_get", lambda _hass: _EntityReg(entities))
    return api_mod._build_ha_overview(hass)


def test_ha_overview_selects_home_devices_and_merges_duplicate_media(monkeypatch):
    result = _build(monkeypatch)
    devices = result["devices"]
    by_name = {d["name"]: d for d in devices}

    assert len(devices) == 11
    assert {d["domain"] for d in devices} == {
        "light", "climate", "media_player", "sensor", "keypad", "voice",
    }
    assert "展厅 HomePod" in by_name
    assert by_name["展厅 HomePod"]["entity_id"] == "media_player.zhan_ting"
    assert by_name["展厅 HomePod"]["track"] == "真的爱你"
    # 小爱实体在办公室，Music Assistant 重复入口未分配 → 只保留有房间的实体。
    assert by_name["小米小爱音箱Play 增强版"]["room"] == "办公室"
    assert sum(1 for d in devices if d["domain"] == "media_player") == 3
    assert "HUIJIAN-EB60 媒体播放器" in by_name
    assert "Web (Edge on Windows)" not in by_name
    assert "网关 0006" not in by_name
    assert "Zigbee2MQTT Bridge" not in by_name
    assert "iPhone" not in by_name
    assert "Home Assistant Core" not in by_name


def test_ha_overview_device_details_and_room_order(monkeypatch):
    result = _build(monkeypatch)
    devices = result["devices"]
    by_name = {d["name"]: d for d in devices}
    assert result["areas"] == ["客厅", "展厅", "会议室", "办公室"]

    living_light = [d for d in devices if d["domain"] == "light"
                    and d["room"] == "客厅"][0]
    assert living_light["online"] is False
    assert by_name["办公室空调"]["domain"] == "climate"
    assert by_name["办公室空调"]["target"] == 26.5
    assert by_name["办公室空调"]["area_id"] == "area_office"
    assert by_name["会议室空调"]["fan"] == "level5"
    sensor = by_name["温湿度传感器"]
    assert sensor["value"] == "11.5"
    assert sensor["sub"] == "湿度 50.6%"
    assert "电池" not in by_name
    keypad = by_name["4键"]
    assert keypad["buttons"] == ["1", "2", "3", "4"]
    assert keypad["online"] is False
    assert by_name["新"]["domain"] == "voice"
    assert by_name["新"]["online"] is False
    # 客厅的不可用射灯仍保留（它是一台真实设备，只是离线）。
    assert [d["name"] for d in devices if d["room"] == "客厅"] == ["射灯"]


def test_ha_overview_scenes_and_shortcuts(monkeypatch):
    result = _build(monkeypatch)
    scenes = result["scenes"]
    assert [s["name"] for s in scenes] == ["观影", "打开", "关闭"]
    assert scenes[0] == {
        "id": "scene.guan_ying", "name": "观影", "kind": "scene", "room": "办公室",
    }
    assert scenes[1]["kind"] == "button"
    assert scenes[1]["room"] == ""


def test_xiaomi_home_climate_with_event_entities_stays_climate(monkeypatch):
    """空调设备上附加的维护 event 不得把它改画成 1-6 键的 keypad 卡。"""
    devices = _build(monkeypatch)["devices"]
    by_name = {d["name"]: d for d in devices}
    ac = by_name["会议室空调"]
    assert ac["domain"] == "climate"
    assert ac["entity_id"] == "climate.xiaomi_mc9_0be5_air_conditioner"
    assert "buttons" not in ac
    # 真正的四键面板仍保持 keypad，不受本次优先级修正影响。
    keypad = by_name["4键"]
    assert keypad["domain"] == "keypad"
    assert keypad["buttons"] == ["1", "2", "3", "4"]


def test_media_merge_keeps_same_name_in_different_rooms():
    """同名音箱在两个房间各一个时必须保留两张，只合并同房重复入口。"""
    def payload(room, name, *, online=True, title=False, platform="xiaomi_miot",
                manufacturer="xiaomi"):
        return {
            "name": name, "room": room, "online": online,
            "manufacturer": manufacturer,
            "_has_title": title, "_platforms": {platform},
        }

    merged = api_mod._ha_merge_media([
        payload("客厅", "小爱音箱", platform="xiaomi_miot"),
        payload("客厅", "小爱音箱", platform="music_assistant"),
        payload("办公室", "小爱音箱", platform="xiaomi_miot"),
        payload("", "小爱音箱", platform="music_assistant"),
    ])
    assert len(merged) == 2
    assert {(item["room"], item["name"]) for item in merged} == {
        ("客厅", "小爱音箱"), ("办公室", "小爱音箱"),
    }
    # 完全没有房间时，非慧尖的虚拟播放器不进入面板。
    assert api_mod._ha_merge_media([
        payload("", "Web Player", platform="music_assistant",
                manufacturer="Google Inc."),
    ]) == []
    # 全部未分配时离线的慧尖硬件不能被同名在线非慧尖播放器挤掉。
    huijian = api_mod._ha_merge_media([
        payload("", "EB60", online=False, manufacturer="huijian"),
        payload("", "EB60", online=True, manufacturer="xiaomi"),
    ])
    assert len(huijian) == 1 and huijian[0]["manufacturer"] == "huijian"


def test_unassigned_real_xiaomi_media_is_kept_and_ma_duplicate_dropped():
    """现场根因：xiaomi_home/miot 的实体真实存在但没有归房间，不能被整个丢掉。

    同一台小米音箱的 Music Assistant 播放控制入口是重复/能力子集，未分配
    时仍应隐藏，避免露出两个不可控的重复卡。
    """
    def payload(name, platform, manufacturer="小米", online=False, title=False):
        return {
            "name": name, "room": "", "online": online,
            "manufacturer": manufacturer, "_has_title": title,
            "_platforms": {platform},
        }

    for platform in ("xiaomi_home", "xiaomi_miot"):
        merged = api_mod._ha_merge_media([
            payload("小米小爱音箱Play 增强版  音箱", platform),
            payload("小米小爱音箱Play 增强版 播放控制", "music_assistant"),
            payload("Web (Edge on Windows)", "music_assistant", "Google Inc."),
        ])
        assert len(merged) == 1
        assert merged[0]["name"] == "小米小爱音箱Play 增强版  音箱"
        assert merged[0]["_platforms"] == {platform}


def test_media_online_treats_xiaomi_home_and_miot_standby_unknown_as_controllable():
    """unknown 不等于离线；两套小米集成都兼容，但 Apple TV 等仍不能放宽。"""
    unknown = SimpleNamespace(state="unknown")
    unavailable = SimpleNamespace(state="unavailable")
    idle = SimpleNamespace(state="idle")

    assert ho_mod._ha_media_online(unknown, ["xiaomi_home"]) is True
    assert ho_mod._ha_media_online(unknown, ["xiaomi_miot"]) is True
    assert ho_mod._ha_media_online(unknown, ["apple_tv"]) is False
    assert ho_mod._ha_media_online(unknown, ["music_assistant"]) is False
    assert ho_mod._ha_media_online(unavailable, ["xiaomi_home"]) is False
    assert ho_mod._ha_media_online(unavailable, ["xiaomi_miot"]) is False
    assert ho_mod._ha_media_online(idle, ["apple_tv"]) is True
    assert ho_mod._ha_media_online(None, ["xiaomi_home"]) is False


def test_input_button_room_can_fall_back_to_entity_area():
    """快捷按钮没有目标实体；若实体被显式挂区，房间归属可走实体区域。"""
    entity = SimpleNamespace(area_id="area_office")
    assert api_mod._ha_scene_room(
        {}, {}, {}, _AreaReg({"area_office": SimpleNamespace(name="办公室")}),
        entity,
    ) == "办公室"


def test_scene_room_prefers_target_entity_area_then_device_and_self_device():
    area_reg = _AreaReg({
        "area_office": SimpleNamespace(name="办公室"),
        "area_living": SimpleNamespace(name="客厅"),
        "area_scene": SimpleNamespace(name="测试区"),
    })
    target = SimpleNamespace(area_id="area_office", device_id="d-target")
    assert api_mod._ha_scene_room(
        {"entity_id": ["light.target"]}, {"light.target": target},
        {"d-target": SimpleNamespace(area_id="area_living")}, area_reg,
    ) == "办公室"
    target = SimpleNamespace(area_id=None, device_id="d-target")
    assert api_mod._ha_scene_room(
        {"entity_id": ["light.target"]}, {"light.target": target},
        {"d-target": SimpleNamespace(area_id="area_living")}, area_reg,
    ) == "客厅"
    scene_entity = SimpleNamespace(area_id=None, device_id="d-scene")
    assert api_mod._ha_scene_room(
        {}, {}, {"d-scene": SimpleNamespace(area_id="area_scene")},
        area_reg, scene_entity,
    ) == "测试区"


def test_light_brightness_capability_and_missing_climate_target():
    states = _States([
        _State("light.onoff", "on", {
            "friendly_name": "开关灯", "supported_color_modes": ["onoff"],
            "supported_features": 0,
        }),
        _State("climate.no_target", "cool", {
            "friendly_name": "无目标空调", "supported_features": 937,
        }),
    ])
    hass = SimpleNamespace(states=states, data={})
    area_reg = _AreaReg({"area_office": SimpleNamespace(name="办公室")})
    onoff = api_mod._ha_device_payload(
        hass, _device("d-onoff", "开关灯", area_id="area_office"),
        [_entity("light.onoff", "d-onoff", "zha")], "light", area_reg,
    )
    assert onoff["supports_brightness"] is False
    climate = api_mod._ha_device_payload(
        hass, _device("d-ac", "无目标空调", area_id="area_office"),
        [_entity("climate.no_target", "d-ac", "xiaomi_miot")],
        "climate", area_reg,
    )
    assert climate["target"] is None


def test_ha_overview_view_endpoint_is_registered():
    assert api_mod.WindowGatewayHaOverviewView.url == (
        "/api/window_controller_gateway/ha_overview")


def _addon_version() -> str:
    """读 config.yaml 的 version（版本单一真源），供"带版本号的锚点"复用。

    刻意用正则而不是 yaml：CI 的 lint 步骤只装 pytest/pytest-asyncio/voluptuous/
    aiohttp/qrcode，**没有 PyYAML**——为一条版本锚点引入新依赖会让整步在收集期炸。
    """
    import re
    from pathlib import Path

    cfg = Path(__file__).resolve().parents[1] / "config.yaml"
    m = re.search(r'^version:\s*"?([0-9]+(?:\.[0-9]+)*)"?', cfg.read_text(encoding="utf-8"), re.M)
    assert m, "config.yaml 缺 version"
    return m.group(1)


def test_web_ha_cards_anchors_and_bridge():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    html = (root / "www" / "index.html").read_text(encoding="utf-8")
    js = (root / "www" / "js" / "huijian.js").read_text(encoding="utf-8")
    css = (root / "www" / "css" / "ha-devices.css").read_text(encoding="utf-8")
    for token in (
        'id="sceneBar"', 'id="sceneRow"', 'id="haDeviceGrid"',
        'id="openerGroupLabel"', 'id="haGroupLabel"',
        'id="roomScope"',
        # 版本号从 config.yaml 读而不是写死：写死的锚点每次发版都要手改，
        # 漏改就报"缺少锚点"，把一次机械 bump 变成一条假红（v2.3.3 踩过）。
        'href="css/ha-devices.css?v=' + _addon_version() + '"',
    ):
        assert token in html, "缺少 Web HA 卡片锚点: " + token
    # 设备网格必须仍在房间栏之后；场景栏在房间工具之后、开窗器网格之前。
    assert html.index('id="roomBar"') < html.index('id="sceneBar"')
    assert html.index('id="sceneBar"') < html.index('id="roomDeviceGrid"')
    assert html.index('id="roomDeviceGrid"') < html.index('id="haDeviceGrid"')
    for token in (
        "loadHaDevices", "haDeviceCard", "haSceneCard", "bindHaControls",
        "ha_overview", "data-ha-power", "data-ha-mode", "data-ha-temp-step",
        "media_play_pause", "input_button", "data-ha-light", "data-ha-fan",
        "HA_ROOM_PREFERENCE",
    ):
        assert token in js, "Web HA 卡片接线缺失: " + token
    assert "ha-device" in css and "bento-card" in css and "scene-card" in css
    assert ".bento-light" in css and ".bento-climate" in css
    assert ".bento-sensor" in css and ".bento-media" in css
    assert "#haDeviceGrid { grid-template-columns: repeat(4, minmax(0, 1fr)); }" in css
    assert "supports_brightness" in js, "灯卡需按亮度能力决定是否显示滑杆"
    assert "rawBase" in js and "canStep" in js, "空调无目标温度时禁止 ±0.5 误下发"
    assert "activeAfter" in js and "focusout" in js, "在途响应与失焦刷新保护缺失"


def test_mobile_scene_filtering_and_apple_collections_css():
    """场景房间过滤与手机横滑集合的锚点。"""
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    js = (root / "www" / "js" / "huijian.js").read_text(encoding="utf-8")
    css = (root / "www" / "css" / "ha-devices.css").read_text(encoding="utf-8")
    # 场景卡带房间，syncRoomUI 按房间隐藏；全局快捷按钮 data-room=""。
    assert '" data-room="' in js
    assert "sceneRoom === ROOM_STATE.current" in js
    assert "sceneCard.hidden = !sceneInRoom" in js
    assert ".scene-card[hidden]" in css
    assert "scene-meta-action" in js and "scene-meta-action" in css
    for token in (
        ".gw-add { display: none !important; }",
        "flex-wrap: nowrap; overflow-x: auto",
        "scroll-snap-type: x mandatory",
        ".room-tabs",
        ".scene-row",
        ".ha-device.bento-wide,",
        "grid-template-columns: 26px minmax(0, 1fr)",
        "grid-template-columns: repeat(auto-fit, minmax(130px, 1fr))",
        "grid-template-columns: repeat(auto-fit, minmax(92px, 1fr))",
    ):
        assert token in css, "手机端 Apple 集合样式缺失: " + token


def test_room_head_title_and_subtitle_share_one_line():
    """房间标题与统计小字必须并排一行；手机端开窗器卡收紧留白。"""
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    css = (root / "www" / "css" / "ha-devices.css").read_text(encoding="utf-8")
    index = (root / "www" / "index.html").read_text(encoding="utf-8")
    # 结构：标题与小字同属 room-head 首列（同一个 div 内），CSS 再横排。
    assert '<h2 id="roomTitle">' in index and '<p id="roomSub">' in index
    head = index[index.index('class="room-head"'):]
    head = head[:head.index("room-tools")]
    assert 'id="roomTitle"' in head and 'id="roomSub"' in head
    assert ".room-head > div:first-child {" in css
    assert "display: flex; align-items: baseline; flex-wrap: wrap;" in css
    rule = css[css.index(".room-head > div:first-child {"):]
    rule = rule[:rule.index("}")]
    assert "align-items: baseline" in rule
    # 手机端开窗器卡压缩：留白/读数/滑块收紧，主控仍是 44px 命中区。
    mobile = css[css.index("/* 开窗器卡：留白、SN、状态行、读数区、滑块与摘要逐项收紧。 */"):]
    for token in (".room-grid .device-item { padding: 9px 10px",
                  ".dev-position-num { font-size: 26px; }",
                  "aspect-ratio: 1; justify-self: center;"):
        assert token in mobile, "手机开窗器卡收紧规则缺失: " + token
    assert "26px" in mobile and "44px" in mobile
    # 圆钮宽度随列宽封顶 44px、高度由比例反推，避免 3 列等分时拉成椭圆。
    assert "width: min(44px, 100%); height: auto; min-width: 0;" in mobile
