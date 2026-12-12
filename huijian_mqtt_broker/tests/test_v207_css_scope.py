# -*- coding: utf-8 -*-
"""v2.0.7 回归钉：2.0.5/2.0.6 两个"全局选择器误伤 / 内容撑破"回归的守门测试。

背景（真机截图 + 本地 DOM 实测）：
1. 2.0.5 覆盖层把 `.slider-row` / `.slider-label` / 滑块拇指写成**全局**选择器，
   本意只给卡片里的位置滑块；结果设置抽屉（`#devSettingsPanel` 里同样是
   `.slider-row`）的「速度」「力度」标签被 `width: 0` 压成一坨残影、右侧数值
   贴边、滑块内边距被改——用户截图里"速度和力度看不到"。
2. 2.0.6 右栏「纳管网关」的值会带全部 SN 列表，`.status-item .value` 是
   `nowrap` + 未设 `min-width: 0`，flex 子项按 min-content 撑宽 ⇒ `.rail`、
   `.page` 一路被顶宽，整页横向溢出（本地 504px 视口实测 scrollWidth 555）。

这两条都是"改一处、坏另一处"的典型，用**选择器作用域**断言钉住。
"""
import re
from pathlib import Path

_WWW = Path(__file__).resolve().parents[1] / "www"
CSS = (_WWW / "css" / "huijian.css").read_text(encoding="utf-8")
LAYER_START = CSS.index(" * v2.0.5 · Apple HIG 校准层")
LAYER = CSS[LAYER_START:]


def _rules(text):
    """(selector, body) 列表——够用即可，不追求 CSS 全语法。"""
    return [(m.group(1).strip(), m.group(2))
            for m in re.finditer(r"(?m)([^{}@\n][^{}\n]*?)\{([^{}]*)\}", text)]


# ── 1. 滑块覆盖必须限定在卡片作用域 ────────────────────────────────
def test_slider_overrides_never_touch_the_settings_drawer():
    """覆盖层里任何改 `.slider-row` / `.slider-label` / 滑块拇指的规则，
    都必须带 `.device-item` 前缀——抽屉里的「速度」「力度」标签靠它活命。"""
    bad = []
    for sel, body in _rules(LAYER):
        for part in [p.strip() for p in sel.split(",")]:
            if not part:
                continue
            hit = (".slider-row" in part or ".slider-label" in part
                   or "::-webkit-slider-thumb" in part)
            if not hit:
                continue
            if ".device-item" in part or ".sheet-panel" in part or "#devSettingsPanel" in part:
                continue
            bad.append("%s { %s }" % (part, body.strip()[:60]))
    assert not bad, "这些滑块规则没限定作用域，会把设置抽屉的「速度/力度」一起改掉：\n  " + "\n  ".join(bad)


def test_drawer_label_width_is_not_zeroed_anywhere():
    """`.slider-label` 的 width:0 只允许出现在 .device-item 作用域里。"""
    for sel, body in _rules(CSS):
        if ".slider-label" in sel and re.search(r"width\s*:\s*0\s*;", body):
            assert ".device-item" in sel, \
                "`.slider-label{width:0}` 没限定作用域，抽屉标签会被压没：" + sel


# ── 2. 右栏长文案不许把整页顶宽 ────────────────────────────────────
def test_status_value_can_shrink():
    """`.status-item .value` 必须能收缩，否则带 SN 列表的长串撑破整页。"""
    rules = re.findall(r"\.status-item \.value \{[^}]*\}", CSS)
    assert rules, "找不到 .status-item .value 规则"
    assert any("min-width: 0" in r for r in rules), \
        "`.status-item .value` 缺 min-width:0 ⇒ flex 子项按 min-content 撑宽，整页横向溢出"
    assert re.search(r"\.hub-stats \.status-item \.value \{[^}]*white-space:\s*normal", CSS), \
        "右栏「纳管网关」的值不允许换行，长 SN 列表仍会把那一格顶成一行"


# ── 3. 手机端面板不依赖 vw/100% ────────────────────────────────────
def test_mobile_sheet_panel_width_is_contained():
    """手机端抽屉用 width:auto + 左右归零，不再依赖 100vw/100%（后者在
    「布局视口 > 视觉视口」时会让面板比屏幕还宽、左侧标题被裁）。"""
    # 取**最后一条**（级联最终生效的那条）——文件里还留着历史层的声明。
    rules = [m.group(0) for m in re.finditer(r"\.sheet-panel \{[^}]*\}", CSS)]
    assert rules, "找不到 .sheet-panel 规则"
    rule = rules[-1]
    assert "width: auto" in rule, "手机端抽屉宽度又改回 100%/100vw 了：" + rule[:80]
    assert "max-width: 100%" in rule, "手机端抽屉缺 max-width:100% 兜底"