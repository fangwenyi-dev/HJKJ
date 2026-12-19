"""2026-12-19 Web 面板 P2 死代码清理：删掉的东西不许回潮，仍在用的不许误删。"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
JS = (ROOT / "www" / "js" / "huijian.js").read_text(encoding="utf-8")
CSS_J = (ROOT / "www" / "css" / "huijian.css").read_text(encoding="utf-8")
CSS_H = (ROOT / "www" / "css" / "ha-devices.css").read_text(encoding="utf-8")


def _extract(name: str, src: str = JS) -> str:
    pat = re.compile(r"(?:async\s+)?function\s+" + re.escape(name) + r"\s*\(")
    hits = [m.start() for m in pat.finditer(src)]
    assert len(hits) == 1, "函数 %s 出现 %d 次" % (name, len(hits))
    i = hits[0]
    j = src.index("{", i)
    depth = 0
    for k in range(j, len(src)):
        if src[k] == "{":
            depth += 1
        elif src[k] == "}":
            depth -= 1
            if depth == 0:
                return src[i:k + 1]
    raise AssertionError(name)


def test_dead_js_blocks_removed():
    assert "function haMediaBody" not in JS, "haMediaBody（无调用）死代码回潮"
    assert "haMediaBody(" not in JS
    assert "data-ha-id=" not in JS and "data-ha-id" not in JS, "data-ha-id 只写不读，应删除"
    for token in ("_haSensorOpen", "toggleHaSensorGroup", "data-ha-sensor-toggle"):
        assert token not in JS, "传感器折叠死代码回潮: " + token


def test_ha_device_card_old_unreachable_branches_removed():
    """v2.4.5 以后 light/cover/fan/media/sensor 在上面提前 return，旧 body/action
    分支是死代码。删掉后这些旧标记不应再在 haDeviceCard 里出现。"""
    body = _extract("haDeviceCard")
    # 提前分发仍在（不是把活分支删了）
    for token in ("return haSensorChip(d)", "return haTileCard(d)", "return haMediaRow(d)"):
        assert token in body, "haDeviceCard 的提前分发被误删: " + token
    # 已被删的旧分支特征
    for token in ("data-ha-light", "data-ha-media=", "cover-body", "fanPct",
                  "bento-body light-body", "haMediaBody"):
        assert token not in body, "haDeviceCard 旧不可达分支残留: " + token
    # 还活着的分支仍在（climate / switch / input_boolean / lock / keypad / other / alarm）
    for token in ("haClimateBody(d)", "keypad-key", "domain === 'lock'",
                  "domain === 'other'", "domain === 'alarm'"):
        assert token in body, "haDeviceCard 活分支被误删: " + token


def test_legacy_swing_preset_select_branches_kept():
    """旧 <select data-ha-swing> / <select data-ha-preset> 兼容分支（测试要求）保留。"""
    chg = _extract("haHandleChange")
    assert "select[data-ha-swing]" in chg
    assert "select[data-ha-preset]" in chg


def test_dead_css_classes_removed():
    css = CSS_J + "\n" + CSS_H
    dead = (
        ".bento-grid", ".bento-scene", ".light-icons", ".light-body", ".light-slider",
        ".scene-body", ".scene-icon", ".scene-name", ".scene-hint",
        ".media-body", ".media-copy", ".media-track", ".media-artist", ".media-progress",
        ".media-actions", ".media-ctrl",
        ".cover-body", ".cover-copy", ".cover-actions",
        ".ha-link", ".opener-grid", ".ha-group-toggle", ".ha-group-folded", ".ha-chip-row",
        ".btn-warn", ".btn-tilt", ".control-section", ".section-label",
        ".hub-row", ".hub-main", ".pill.neutral", ".gateway-loading", ".status-card",
        ".bento-select .chev",
    )
    for cls in dead:
        pat = re.compile(r"(?<![\w-])" + re.escape(cls) + r"(?![\w-])")
        assert not pat.search(css), "已确认无引用的死 CSS 回潮: " + cls


def test_dynamic_css_classes_not_removed_blindly():
    """bento-* / toast-* 是 JS 动态拼的类名，这轮只删审计确认无引用的；
    例如 .bento-climate（climate 卡）/ .bento-switch / .toast-* 必须保留。"""
    for cls in (".bento-climate", ".bento-switch", ".bento-keypad", ".bento-voice",
                ".bento-binary_sensor", ".bento-unknown",
                ".toast-ok", ".toast-err", ".toast-warn", ".pill-neutral"):
        assert cls in (CSS_J + CSS_H), "误删了仍在用的动态/活样式: " + cls
