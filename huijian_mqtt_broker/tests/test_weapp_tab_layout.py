# -*- coding: utf-8 -*-
"""v2.6.0：设备总览只留产品；慧尖助手扫码绑定区迁到独立「微信小程序」页签。"""

from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
INDEX = (ROOT / "www" / "index.html").read_text(encoding="utf-8")
CSS = (ROOT / "www" / "css" / "huawei-life.css").read_text(encoding="utf-8")
JS = (ROOT / "www" / "js" / "huawei-life.js").read_text(encoding="utf-8")


def test_top_tabs_have_weapp_tab_linked_to_its_panel():
    assert 'id="tabWeapp"' in INDEX
    assert 'data-top-tab="weapp"' in INDEX
    assert 'aria-controls="weappPanel"' in INDEX
    assert "慧尖助手微信小程序" in INDEX
    assert 'id="weappPanel"' in INDEX
    assert 'aria-labelledby="tabWeapp"' in INDEX
    # 四张主平台页签都还在，旧平台入口不受影响（v2.6.3 新增涂鸦/智能生活）
    assert 'id="tabHome"' in INDEX and 'id="tabHuawei"' in INDEX


def test_device_overview_no_longer_contains_binding_rail():
    layout_start = INDEX.index('<div class="layout">')
    weapp_start = INDEX.index('id="weappPanel"')
    huawei_start = INDEX.index('id="huaweiPanel"', weapp_start)
    layout_block = INDEX[layout_start:weapp_start]
    weapp_block = INDEX[weapp_start:huawei_start]
    assert 'id="remoteCard"' not in layout_block, "设备总览里不应再出现扫码绑定卡"
    assert 'class="rail"' not in layout_block, "设备总览不应再带右栏"
    assert 'id="remoteCard"' in weapp_block
    assert 'class="weapp-root mini-dash"' in weapp_block, "小程序页缺新版仪表容器"
    assert 'class="mini-side"' in weapp_block, "小程序页缺新版侧栏（添加家人/三步绑定）"
    assert 'id="hubCode"' in weapp_block and 'id="hubQr"' in weapp_block
    assert 'id="hubMembers"' in weapp_block


def test_weapp_tab_switching_and_layout_styles():
    assert "tab === 'weapp'" in JS
    assert "classList.toggle('tab-weapp', isWeapp)" in JS
    assert "getElementById('weappPanel')" in JS
    assert "tabWeapp" in JS and "switchTab('weapp')" in JS
    assert "window.loadRemoteControl" in JS
    assert "body.tab-weapp #statusCard" in CSS
    assert "body.tab-weapp .layout" in CSS
    assert ".weapp-wrap[hidden]" in CSS
    assert ".weapp-wrap .rail" in CSS
    assert "grid-template-columns: minmax(0, 390px) minmax(0, 1fr)" in CSS


def test_delete_button_is_not_limited_to_huijian_generated_mappings():
    start = JS.index("function mappingDeleteButtonsHtml")
    snippet = JS[start:start + 900]
    assert "indexOf('huijian_')" not in snippet
    assert "m.key.length > 0" in snippet
    assert "data-oc-action=\"remove-mapping\"" in snippet
