# -*- coding: utf-8 -*-
"""v2.6.3：新增「涂鸦 / 智能生活」页签（Web + 助手）的静态契约。"""

from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
INDEX = (ROOT / "www" / "index.html").read_text(encoding="utf-8")
CSS = (ROOT / "www" / "css" / "tuya-life.css").read_text(encoding="utf-8")
JS = (ROOT / "www" / "js" / "tuya-life.js").read_text(encoding="utf-8")
HUAWEI_JS = (ROOT / "www" / "js" / "huawei-life.js").read_text(encoding="utf-8")
HUAWEI_CSS = (ROOT / "www" / "css" / "huawei-life.css").read_text(encoding="utf-8")
RULE_SH = (ROOT / "run.sh").read_text(encoding="utf-8")
INGRESS = (ROOT / "ingress.conf").read_text(encoding="utf-8")
DOCKERFILE = (ROOT / "Dockerfile").read_text(encoding="utf-8")


def test_tuya_tab_and_panel_are_in_index():
    assert 'id="tabTuya"' in INDEX
    assert 'data-top-tab="tuya"' in INDEX
    assert 'aria-controls="tuyaPanel"' in INDEX
    assert "涂鸦/智能生活" in INDEX
    assert 'id="tuyaPanel"' in INDEX
    assert 'aria-labelledby="tabTuya"' in INDEX
    # 四张主平台页签都还在，旧入口不受影响
    for tab in ("tabHome", "tabHuawei", "tabWeapp"):
        assert f'id="{tab}"' in INDEX
    # 新静态资源挂版本 query（cache-bust 门禁）
    assert 'css/tuya-life.css?v=2.12.0"' in INDEX
    assert 'js/tuya-life.js?v=2.12.0"' in INDEX


def test_tuya_tab_is_wired_into_shared_switch_tab():
    assert "tab === 'tuya'" in HUAWEI_JS
    assert "classList.toggle('tab-tuya', isTuya)" in HUAWEI_JS
    assert "getElementById('tuyaPanel')" in HUAWEI_JS
    assert "tabTuya" in HUAWEI_JS
    assert "window.TuyaLife" in HUAWEI_JS
    assert "window.TuyaLife.refresh" in HUAWEI_JS
    assert "switchTab('tuya')" in HUAWEI_JS
    # 涂鸦面板隐藏/显示由自己的 CSS 兜底
    assert "body.tab-tuya #statusCard" in CSS
    assert "body.tab-tuya .layout" in CSS
    assert ".tuya-wrap[hidden]" in CSS
    # 复用的是 huawei-life.css 的 oc-* 通用组件类，不是未定义的新类
    for cls in ("oc-hero", "oc-card", "oc-loading", "oc-device-list", "oc-device", "oc-modal-root"):
        assert f".{cls}" in HUAWEI_CSS, f"缺少通用样式 .{cls}"
        assert cls in JS, f"tuya-life.js 未使用 .{cls}"


def test_tuya_life_calls_own_agent_only_and_never_persists_credentials():
    assert "api/tuya/" in JS
    assert "api/oneconnect/" not in JS
    assert "X-Huijian-UI" in JS
    # 2.7.3 起一键添加向导会在内存接收 API Key 并转发给本地 Tuya 助手；
    # 但不允许在浏览器持久化/写 cookie，也不允许接触虚拟网关 device_secret。
    assert "device_secret" not in JS
    assert "localStorage" not in JS and "sessionStorage" not in JS
    assert "document.cookie" not in JS
    assert "integration/flow/submit-api-key" in JS
    assert 'data-ty-change="integration-api-key"' in JS
    assert "data-ty-action=\"install\"" in JS
    assert "confirm-install" in JS
    assert "Tuya Cloud HA Bridge" in JS


def test_tuya_agent_route_and_startup_are_wired():
    assert "location /api/tuya/" in INGRESS
    assert "proxy_pass http://127.0.0.1:11000/;" in INGRESS
    # run.sh 的 heredoc 有一份，模板 ingress.conf 有一份，必须同值
    assert RULE_SH.count("location /api/tuya/") == 1
    assert RULE_SH.count("proxy_pass http://127.0.0.1:11000/;") == 1
    assert "tuya_cloud_agent.py" in RULE_SH
    assert "[涂鸦/智能生活]" in RULE_SH
    assert "COPY tuya_cloud_agent.py /usr/bin/tuya_cloud_agent.py" in DOCKERFILE
    assert "COPY vendor/tuya_cloud_ha_bridge /usr/share/tuya_cloud_ha_bridge" in DOCKERFILE


def test_vendored_tuya_bridge_snapshot_is_present_and_licensed():
    vendor = ROOT / "vendor" / "tuya_cloud_ha_bridge"
    manifest = (vendor / "manifest.json").read_text(encoding="utf-8")
    assert '"domain": "tuya_cloud_ha_bridge"' in manifest
    assert '"version": "1.1.2"' in manifest
    assert (vendor / "LICENSE").is_file()
    assert (vendor / "UPSTREAM.md").is_file()
    assert (vendor / "__init__.py").is_file()
    assert (vendor / "pidspec").is_dir()
