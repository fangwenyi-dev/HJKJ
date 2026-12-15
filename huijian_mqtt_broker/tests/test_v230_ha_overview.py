"""v2.3.0：Web 面板的全屋 HA 设备/场景视图。

这层是设计稿 v3 的落地后端：把 HA 注册表归一成灯/空调/媒体/传感器/四键/
语音，并合并同一只音箱的多个入口。测试守的是“只给用户设备、不把系统件
和区域聚合器泄进来”这条边界，以及 HomePod/小爱音箱不被拆成两张卡。
"""
from types import SimpleNamespace

from custom_components.window_controller_gateway import api as api_mod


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
    monkeypatch.setattr(api_mod, "_room_registry", lambda _hass: _AreaReg(areas))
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


def test_ha_overview_view_endpoint_is_registered():
    assert api_mod.WindowGatewayHaOverviewView.url == (
        "/api/window_controller_gateway/ha_overview")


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
        'href="css/ha-devices.css?v=2.3.0"',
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
