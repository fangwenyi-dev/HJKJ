# -*- coding: utf-8 -*-
"""v2.7.1：把涂鸦 / 华为 / Apple 的配置入口尽量收进 Web（静态契约）。"""

from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
APPLE = (ROOT / "www" / "js" / "apple-home.js").read_text(encoding="utf-8")
HUAWEI = (ROOT / "www" / "js" / "huawei-life.js").read_text(encoding="utf-8")
TUYA = (ROOT / "www" / "js" / "tuya-life.js").read_text(encoding="utf-8")
APPLE_CSS = (ROOT / "www" / "css" / "apple-home.css").read_text(encoding="utf-8")
HUAWEI_CSS = (ROOT / "www" / "css" / "huawei-life.css").read_text(encoding="utf-8")


def test_oneconnect_pairing_pin_and_interface_edit_are_in_web():
    assert "pairing/refresh" in HUAWEI
    assert "options/start" in HUAWEI
    assert "options/save" in HUAWEI
    assert "options/cancel" in HUAWEI
    assert "无需再添加集成" in HUAWEI
    assert "父网关集成已添加" in HUAWEI
    assert "更改网卡…" in HUAWEI
    assert "重新生成配对 PIN" in HUAWEI
    assert "oc-pairing-pin" in HUAWEI
    assert ".oc-pairing-pin" in HUAWEI_CSS
    # 主按钮区不再让用户去 HA 集成页；只保留状态无关的后备处理函数也可
    assert 'data-oc-action="open-integrations"' not in HUAWEI
    assert "去 HA 添加集成" not in HUAWEI


def test_tuya_sync_patch_in_web_and_hide_first_use_guide_after_configured():
    assert "bridge/sync" in TUYA
    assert "confirmSyncTuya" in TUYA
    assert "同步内置补丁" in TUYA
    assert "data-ty-change=\"sync-confirm\"" in TUYA
    assert "restartNotice" in TUYA
    assert "setupStepsHtml(true)" not in TUYA
    assert "高级 / 故障排查" in TUYA
    assert "打开 HA 集成页面（备用）" in TUYA


def test_tuya_sync_warning_explains_final_confirmation_and_prechecks_it():
    # 现场事故：用户点了「同步内置补丁…」但服务端从未收到 POST，因为该按钮
    # 只打开确认弹窗；页面必须说清楚还需要点「确认同步」，并在打开时预勾选，
    # 把之前隐藏的第二个门槛显性化。最终确认按钮仍然是唯一写入口。
    assert "只会打开确认框" in TUYA
    assert "还需在弹窗里点「确认同步」才会真正写入" in TUYA
    assert "S.syncConfirm = type === 'sync';" in TUYA
    assert 'data-ty-action="confirm-sync"' in TUYA
    assert "confirmSyncTuya()" in TUYA
    assert "request('bridge/sync'" in TUYA


def test_apple_options_flow_exposes_all_steps_and_demotes_ha_links():
    for step in ("cameras", "climate", "bridged_device_triggers"):
        assert step in APPLE
    assert "高级 / 故障排查" in APPLE
    assert "打开 HA 集成页面（备用）" in APPLE
    # 顶部/卡片/配对弹窗的旧“打开 HA 集成页面”主按钮已移除，只剩高级折叠与不可用兜底
    assert APPLE.count("data-apple-action=\"open-integrations\"") <= 2
    assert "可以到 HA 的 HomeKit Bridge 选项" not in APPLE
