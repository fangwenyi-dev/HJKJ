"""v2.1.1 审计 P2/P3 修复回归钉（2026-12-13）。

覆盖本轮可行为验证的几条：
- P2-1 device_update 必须带 positionCapable/uncalibrated（三通道同契约）；
- P2-2 冷启动残缺且无上一份完整快照时静默不答（不发残缺全量给小程序剪枝）；
- P2-11 升级按钮跳加载项商店总入口（裸 slug 必然不存在）；
- P3 cover 暴露 wind_lock_mode（Web 面板真值优先）；
- P3 005 去重键含 data.sn（补 ACK 后不得把不同设备的帧并成一条）；
- P3 运行期防线（密码不安全时拒绝凭据 / 启动期解析上游 IP / tcp6 逐文件 / 退避封顶）。
"""
import time
from types import SimpleNamespace

from custom_components.window_controller_gateway.cover import WindowControllerCover
from custom_components.window_controller_gateway.ws_gateway import WsGatewayServer

GW = "1001AAAA0001"
DEV = "500500000001"


class _CE:
    def __init__(self, entries):
        self._entries = entries

    def async_entries(self, domain):
        return list(self._entries)


class _Hass:
    def __init__(self, entries):
        self.data = {}
        self.config_entries = _CE(entries)


def _entry(sn=GW):
    return SimpleNamespace(data={"gateway_sn": sn}, disabled_by=None)


def _handler():
    return SimpleNamespace(connected=True,
                           last_gateway_report_time=time.monotonic())


def _manager(attrs=None):
    return SimpleNamespace(devices={DEV: {"attributes": attrs or {"r_travel": 30}}})


# ==================== P2-1：device_update 三通道同契约 ====================


def test_device_update_carries_capability_and_uncalibrated():
    hass = _Hass([_entry()])
    srv = WsGatewayServer(hass, host="127.0.0.1", port=9001, token="tok12345")
    srv._find_entry = lambda _gw: {"device_manager": _manager(
        {"r_travel": 255})}
    payload = srv._device_update_payload(GW, DEV)
    assert payload["position"] == -1
    assert payload["uncalibrated"] is True, (
        "v2.0.11 契约要求 device_update 也带 uncalibrated——旧实现只在 "
        "device_list/云快照带，运行中变未校准要等 60s 心跳才纠正")
    assert payload["positionCapable"] is True

    srv._find_entry = lambda _gw: {"device_manager": _manager(
        {"r_travel": 30})}
    payload = srv._device_update_payload(GW, DEV)
    assert payload["uncalibrated"] is False
    assert payload["positionCapable"] is True


# ==================== P2-2：冷启动残缺静默 ====================


def test_cold_start_incomplete_snapshot_is_silent():
    hass = _Hass([_entry(), _entry("1001BBBB0002")])
    srv = WsGatewayServer(hass, host="127.0.0.1", port=9001, token="tok12345")
    # 只挂上一台（残缺），且从未有过完整快照
    srv._entries_data = lambda: [(GW, {"mqtt_handler": _handler(),
                                       "device_manager": _manager()})]
    assert srv._gateway_list_payload() is None, (
        "冷启动残缺快照不得当真全量下发——小程序会剪掉未 setup 那台的设备")
    assert srv._device_list_payload() is None


def test_cold_start_complete_snapshot_still_served():
    hass = _Hass([_entry()])
    srv = WsGatewayServer(hass, host="127.0.0.1", port=9001, token="tok12345")
    srv._entries_data = lambda: [(GW, {"mqtt_handler": _handler(),
                                       "device_manager": _manager()})]
    payload = srv._device_list_payload()
    assert payload and payload["devices"][0]["sn"] == DEV


# ==================== P2-11：升级按钮不再跳裸 slug ====================


def test_upgrade_button_opens_addon_store_not_bare_slug():
    from pathlib import Path
    js = (Path(__file__).resolve().parents[1] / "www" / "js"
          / "huijian.js").read_text(encoding="utf-8")
    assert "/hassio/dashboard" in js
    assert "/hassio/addon/huijian_mqtt_broker" not in js, (
        "仓库安装的 slug 带 sha1 前缀，裸 slug 详情页必然 "
        "does not exist in the store")


# ==================== P3：cover 暴露 wind_lock_mode ====================


class _CoverManager:
    def __init__(self, attrs):
        self._attrs = attrs

    def get_device(self, _sn):
        return {"sn": DEV, "status": "open", "attributes": self._attrs,
                "last_update": time.time(), "last_update_mono": time.monotonic()}


def _cover(attrs):
    return WindowControllerCover(
        hass=None, device_manager=_CoverManager(attrs), mqtt_handler=None,
        gateway_sn=GW, device_sn=DEV, device_name="窗")


def test_cover_exposes_valid_wind_lock_mode_only():
    assert _cover({"r_travel": 30, "wind_lock_mode": 0}).extra_state_attributes[
        "wind_lock_mode"] == 0
    assert _cover({"r_travel": 30, "wind_lock_mode": 1}).extra_state_attributes[
        "wind_lock_mode"] == 1
    assert "wind_lock_mode" not in _cover(
        {"r_travel": 30, "wind_lock_mode": 9}).extra_state_attributes, (
        "越界/未知不得写键——面板只认 0/1，写垃圾会让高亮错位")
    assert "wind_lock_mode" not in _cover(
        {"r_travel": 30}).extra_state_attributes


# ==================== P3：005 去重键含 data.sn ====================


def test_005_dedupe_key_includes_device_sn():
    from pathlib import Path
    src = (Path(__file__).resolve().parents[1] / "custom_components"
           / "window_controller_gateway" / "mqtt_handler"
           / "_protocol.py").read_text(encoding="utf-8")
    assert 'if ctype == "005" and isinstance(data, dict):' in src
    assert 'msg_key = f"{msg_key}_{_data_sn}"' in src, (
        "Q-05 补 ACK 后，同 id 的不同设备 005 相撞会丢帧且被代答 ACK，"
        "去重键必须并入 data.sn")


# ==================== P3：运行期防线 ====================


def test_runsh_rejects_unsafe_bridge_password_and_resolves_upstreams():
    from pathlib import Path
    runsh = (Path(__file__).resolve().parents[1] / "run.sh").read_text(
        encoding="utf-8")
    assert "coexist_official_password 含空白/#/引号/反斜杠" in runsh, (
        "必须拒绝无法安全写入 mosquitto.conf 的密码，而不是写坏整份 conf")
    assert "resolve_ipv4" in runsh and "GITHUB_ADDR" in runsh, (
        "nginx 启动期不得因 api.github.com/gitee.com 解析失败而 [emerg]")
    assert "GITHUB_ADDR=\"127.0.0.1:9\"" in runsh, "解析失败要降级成 502 而不是整站起不来"
    assert "for _pf in /proc/net/tcp /proc/net/tcp6" in runsh, "tcp6 缺失必须逐文件容错"
    assert 'elif [ "${PROXY_RETRY}" -ge 8 ]' in runsh, "发现代理退避必须先封顶再移位"
