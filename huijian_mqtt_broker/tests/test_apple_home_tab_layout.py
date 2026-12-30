# -*- coding: utf-8 -*-
"""v2.7.3：新增「Apple Home」页签（Web + HomeKit Bridge 助手）的静态契约。"""

from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
INDEX = (ROOT / "www" / "index.html").read_text(encoding="utf-8")
CSS = (ROOT / "www" / "css" / "apple-home.css").read_text(encoding="utf-8")
JS = (ROOT / "www" / "js" / "apple-home.js").read_text(encoding="utf-8")
HUAWEI_JS = (ROOT / "www" / "js" / "huawei-life.js").read_text(encoding="utf-8")
HUAWEI_CSS = (ROOT / "www" / "css" / "huawei-life.css").read_text(encoding="utf-8")
RULE_SH = (ROOT / "run.sh").read_text(encoding="utf-8")
INGRESS = (ROOT / "ingress.conf").read_text(encoding="utf-8")
DOCKERFILE = (ROOT / "Dockerfile").read_text(encoding="utf-8")


def test_apple_home_tab_and_panel_are_in_index():
    assert 'id="tabApple"' in INDEX
    assert 'data-top-tab="apple"' in INDEX
    assert 'aria-controls="applePanel"' in INDEX
    assert "Apple Home" in INDEX
    assert 'id="applePanel"' in INDEX
    assert 'aria-labelledby="tabApple"' in INDEX
    # 旧四张主平台页签都还在
    for tab in ("tabHome", "tabHuawei", "tabTuya", "tabWeapp"):
        assert f'id="{tab}"' in INDEX
    assert 'css/apple-home.css?v=2.11.0"' in INDEX
    assert 'js/apple-home.js?v=2.11.0"' in INDEX


def test_apple_home_tab_is_wired_into_shared_switch_tab():
    assert "tab === 'apple'" in HUAWEI_JS
    assert "classList.toggle('tab-apple', isApple)" in HUAWEI_JS
    assert "getElementById('applePanel')" in HUAWEI_JS
    assert "tabApple" in HUAWEI_JS
    assert "window.AppleHome" in HUAWEI_JS
    assert "window.AppleHome.refresh" in HUAWEI_JS
    assert "switchTab('apple')" in HUAWEI_JS
    assert "body.tab-apple #statusCard" in CSS
    assert "body.tab-apple .layout" in CSS
    assert ".apple-wrap[hidden]" in CSS
    # v2.7.3：值不再右对齐到卡片外，改用标签 + 左对齐值网格并允许长文本换行
    assert ".apple-root .oc-kv-row" in CSS
    assert "grid-template-columns: max-content minmax(0, 1fr)" in CSS
    assert "overflow-wrap: anywhere" in CSS
    assert "min-width: 0" in CSS
    for cls in ("oc-hero", "oc-card", "oc-loading", "oc-modal-root"):
        assert f".{cls}" in HUAWEI_CSS, f"缺少通用样式 .{cls}"
        assert cls in JS, f"apple-home.js 未使用 .{cls}"


def test_apple_home_calls_own_agent_and_never_persists_secret():
    assert "api/apple-home/" in JS
    assert "api/tuya/" not in JS and "api/oneconnect/" not in JS
    assert "X-Huijian-UI" in JS
    assert "localStorage" not in JS and "sessionStorage" not in JS
    assert "document.cookie" not in JS
    assert "integration/flow/start" in JS
    assert "integration/create" in JS
    assert "integration/pairing/refresh" in JS
    for token in (
        "options/flow/start", "options/flow/advance", "options/flow/cancel",
        "integration/rename", "integration/unpair", "integration/delete",
        "submit-options", "confirm-rename", "confirm-danger",
    ):
        assert token in JS
    assert "HomeKit Bridge" in JS
    assert "二维码" in JS


def test_apple_management_buttons_use_complete_labels_without_ellipsis():
    # 用户反馈红框按钮像被截断：按钮文案不得用字面省略号，改为完整动作名
    for label in ("编辑过滤与模式", "修改桥名称", "解除 Apple 家庭配对", "删除 HomeKit Bridge"):
        assert label in JS
    for old in ("编辑过滤 / 模式…", ">改名…<", ">解除配对…<", ">删除桥…<"):
        assert old not in JS
    assert "高级管理" in JS and ".apple-manage-label" in CSS


def test_apple_home_agent_route_and_startup_are_wired():
    assert "location /api/apple-home/" in INGRESS
    assert "proxy_pass http://127.0.0.1:11001/;" in INGRESS
    # run.sh heredoc 一份 + ingress.conf 模板一份，必须同值
    assert RULE_SH.count("location /api/apple-home/") == 1
    assert RULE_SH.count("proxy_pass http://127.0.0.1:11001/;") == 1
    assert "apple_home_agent.py" in RULE_SH
    assert "[Apple Home]" in RULE_SH
    assert "COPY apple_home_agent.py /usr/bin/apple_home_agent.py" in DOCKERFILE
