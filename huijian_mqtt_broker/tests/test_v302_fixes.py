# -*- coding: utf-8 -*-
"""v3.0.2 复核驱动根因修复回归钉桩（2026-12-31）。

锁定本轮全部修复，防回退：
  B-1 浅色信号色：views 层 primary/danger/tilt 只写深色档，浅色交回 starsea.css；
  B-2 复制绑定码：文案 span 化，禁止对整钮赋 textContent（Q-04 同族）；
  B-3 版本转义/校验：更新卡三处 escapeHtml + /api/version 数字段闸 + 空调温度转义；
  B-4 死代码：sea-bg.js 与孤儿 .sea-* CSS 不得复活；
  B-5 qr 代理对：不成对代理输出 U+FFFD 且不吞字符（node 功能对账 Python qrcode）；
  P-1 对比度层级变量 / P-2 命中区 / P-3 读数收拢 / P-4 场景四等分 / P-6 光晕背景化。
"""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import qrcode
from qrcode.constants import ERROR_CORRECT_M
from qrcode.util import MODE_8BIT_BYTE, QRData

ROOT = Path(__file__).resolve().parents[1]
WWW = ROOT / "www"
INDEX = (WWW / "index.html").read_text(encoding="utf-8")
JS = (WWW / "js" / "huijian.js").read_text(encoding="utf-8")
QR = (WWW / "js" / "qr.js").read_text(encoding="utf-8")
VIEWS = (WWW / "css" / "starsea-views.css").read_text(encoding="utf-8")
STARSEA = (WWW / "css" / "starsea.css").read_text(encoding="utf-8")
HUIJIAN_CSS = (WWW / "css" / "huijian.css").read_text(encoding="utf-8")
NODE = shutil.which("node")

CARD = "#homePanel .room-grid .device-item:not(.ha-device)"


def test_b1_signal_colors_are_dark_only_in_views_layer():
    for kind in ("primary", "danger", "tilt"):
        sel = f'html[data-theme] {CARD} .ctrl-btn.{kind}'
        assert sel + " {" not in VIEWS, "views 层信号色不得再写主题无关选择器（B-1 根因）"
        assert f'html[data-theme="dark"] {CARD} .ctrl-btn.{kind} {{' in VIEWS
    # 浅色档必须仍由 starsea.css 提供（暖珊瑚 / 冰蓝）
    assert 'html[data-theme="light"] ' + CARD + ' .ctrl-btn.danger {' in STARSEA
    assert 'html[data-theme="light"] ' + CARD + ' .ctrl-btn.tilt {' in STARSEA


def test_b2_copy_button_label_is_span_and_js_never_wipes_button():
    assert 'id="copyCodeBtn"' in INDEX
    m = re.search(r'id="copyCodeBtn"[^>]*>(.*?)</button>', INDEX, re.S)
    assert m and '<span class="btn-label">复制</span>' in m.group(1), "复制按钮文案必须包 span"
    assert "<svg" in m.group(1), "SVG 图标必须保留在按钮内"
    assert "btn.querySelector('.btn-label')" in JS
    assert "btn.textContent = done" not in JS, "禁止对整钮赋 textContent（抹 SVG）"


def test_b3_version_escaped_and_adopted_only_when_numeric():
    assert JS.count("escapeHtml(CURRENT_VERSION)") >= 3, "更新卡三处版本插值必须转义"
    assert "const adoptedVer = String(verData.addon_version || '');" in JS
    assert r"if (/^\d+(\.\d+)+$/.test(adoptedVer)) CURRENT_VERSION = adoptedVer;" in JS
    assert "escapeHtml(haNumberText(d.target))" in JS, "空调目标温度同批转义"


def test_b4_sea_dead_code_stays_deleted():
    assert not (WWW / "js" / "sea-bg.js").exists()
    assert "sea-bg.js" not in INDEX
    for sel in (".sea-bg {", ".sea-canvas {", ".sea-horizon {", ".sea-moonpath {"):
        assert sel not in HUIJIAN_CSS, "孤儿海面 CSS 不得复活"


def test_p1_contrast_tiers_and_version_opacity():
    assert "--sea-faint: #6b88ad;" in STARSEA, "深夜微标注档需 ≥4.5:1"
    assert "--sea-faint: #4f6e8d;" in STARSEA, "晨海微标注档需 ≥4.5:1"
    assert "--sea-muted: #405c78;" in STARSEA, "晨海次级档下移保层级"
    assert 'html[data-theme="light"] .page > .header .ver { color: var(--sea-accent); opacity: 1; }' in STARSEA


def test_p2_hit_slop_and_slider_hit_height():
    assert CARD + " .device-actions .btn-icon::after {" in VIEWS
    assert 'content: ""; position: absolute; inset: -8px -2px;' in VIEWS
    assert CARD + " .device-hint::after {" in VIEWS
    assert CARD + " .room-chip::after {" in VIEWS
    assert "height: 28px; padding: 10px 0;" in VIEWS, "手机滑杆命中高度 28（轨道视觉不变）"
    assert "height: 26px; padding: 9px 0;" in VIEWS, "≤340 滑杆命中高度 26"


def test_p3_read_row_shrinks_and_caption_follows_unit():
    assert "flex: 0 1 auto; width: auto; min-width: 0; align-self: center;" in VIEWS
    assert "margin: 0 0 0 6px;" in VIEWS


def test_p4_scene_four_columns_only_when_fourth_visible():
    assert "#sceneRow:has(> .scene-card:nth-child(4):not([hidden])) {" in VIEWS
    assert "grid-template-columns: repeat(4, minmax(0, 1fr));" in VIEWS


def test_p6_halo_is_background_layer_not_pseudo():
    assert ".bento-card::after" not in STARSEA, "光晕伪元素撑出不可见滚动区，不得复活"
    assert STARSEA.count("radial-gradient(circle 106px at calc(100% - 39px) 25px") == 2
    assert "background-repeat: no-repeat;" in STARSEA


# ── B-5 功能对账：不成对代理 → U+FFFD，且与独立实现逐格一致 ──────────────
SURROGATE_CASES = ["A\ud800B", "\udc00x", "tail\ud800", "\ud800\ud800z"]


def _reference(payload: str, mask: int = 0) -> list:
    qr = qrcode.QRCode(version=None, error_correction=ERROR_CORRECT_M, box_size=1, border=0,
                       mask_pattern=mask)
    qr.add_data(QRData(payload.encode("utf-8"), mode=MODE_8BIT_BYTE))
    qr.make(fit=True)
    return ["".join("1" if m else "0" for m in row) for row in qr.modules]


def test_b5_qr_unpaired_surrogates_encode_replacement_char():
    if NODE is None:
        pytest.fail("找不到 node——qr 代理对边界算不出来（CI 有 node）")
    script = (
        "const qr = require(process.argv[1]);"
        "let raw='';process.stdin.on('data',d=>raw+=d);"
        "process.stdin.on('end',()=>{"
        "  const cases=JSON.parse(raw);"
        "  const out=cases.map(p=>{const r=qr.matrix(p,{ecc:'M',mask:0});"
        "    return r.modules.map(x=>x.join(''));});"
        "  process.stdout.write(JSON.stringify(out));});"
    )
    proc = subprocess.run([NODE, "-e", script, str(WWW / "js" / "qr.js")],
                          input=json.dumps(SURROGATE_CASES).encode("utf-8"),
                          capture_output=True, timeout=60)
    assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
    got = json.loads(proc.stdout.decode("utf-8"))
    for payload, rows in zip(SURROGATE_CASES, got):
        # WHATWG：不成对代理逐个替换为 U+FFFD；合法载荷不受影响
        expected = re.sub(r"[\ud800-\udfff]", "\ufffd", payload)
        assert rows == _reference(expected), f"代理对边界矩阵与独立实现不一致: {payload!r}"