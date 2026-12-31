# -*- coding: utf-8 -*-
"""v1.7.20 语音加载项 Web 前端三处复审确认缺陷的回归钉。

D-1（Medium）「设备与设置」页有卫星台账时移动端横向溢出、整页被缩放：
    #otaDevTable（7 列）与 #fwTable 是带 nowrap 操作按钮的宽表，旧形无横向滚动
    包裹，320–430px 下自然宽（≈572px）撑破 .card/main/.page，文档 scrollWidth=600、
    layout viewport 被迫扩到 innerWidth=600 整页缩小。修法：两表各包一层
    .v2-table-scroll（overflow-x:auto）——表在容器内横滑而不撑破整页；桌面表宽不超
    容器时不出滚动条，布局不变。冒烟另补「devices+有台账数据」的移动端无溢出断言。

D-2（Low）devices 页首开慢 GET 期间音乐/安全/兜底话术未保存编辑被旧快照覆盖：
    bindLegacySettingsGuard 旧形只把 input/change 绑在 #tab-settings，但
    prepareLegacyDom 把「音乐」「安全与省电」两卡搬到 #tab-system，导致这些字段编辑
    不 bump settingsRev，W-2 版本守卫不丢旧快照。修法：守卫扩到 #tab-system（与
    models 页保护一致）；程序化写值不触发 input/change，不会误增版本。

D-3（Low）确认卡提交失败时被标「确认已失效/你发送了新的内容」误导：
    runTurn error 路径旧形 retireConfirmCards(deferred,'superseded')，把「提交失败」
    说成「你发了新内容使确认作废」，与服务端可能仍挂确认环（请求未达/500/超时，TTL 内）
    相反。修法：error 路径保留旧卡可操作并恢复本轮前的待确认态（仅当该卡仍 active），
    失败卡仍给中性「未成功 + 请求失败，请稍后重试」反馈；M13 成功路径收口逻辑不变。

行为测试从真实源码摘出函数在 node 中执行（同 test_v1719_web_fixes 的口径），
其余用源码断言钉住调用链；D-1/D-3 的端到端动态验证在 _voice_admin_ui_smoke.py。
"""
import json
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
WWW = ROOT / "www"
NODE = shutil.which("node")


def _read(*parts: str) -> str:
    return WWW.joinpath(*parts).read_text(encoding="utf-8")


def _assistant_js() -> str:
    return _read("js", "assistant.js")


def _v2_js() -> str:
    return _read("js", "v2.js")


def _html() -> str:
    return _read("index.html")


def _v2_css() -> str:
    return _read("css", "v2.css")


def _js_function(source: str, name: str) -> str:
    """按花括号配对摘出函数整块（跳过字符串/注释，够本仓 IIFE 使用）。"""
    m = re.search(rf"(?:async\s+)?function\s+{re.escape(name)}\s*\([^)]*\)\s*\{{", source)
    assert m, f"找不到 JS 函数 {name}"
    i = m.end() - 1
    depth = 0
    quote = ""
    while i < len(source):
        ch = source[i]
        nxt = source[i + 1] if i + 1 < len(source) else ""
        if quote:
            if ch == "\\":
                i += 2
                continue
            if ch == quote:
                quote = ""
            i += 1
            continue
        if ch in ("'", '"', "`"):
            quote = ch
            i += 1
            continue
        if ch == "/" and nxt == "/":
            end = source.find("\n", i)
            i = len(source) if end < 0 else end + 1
            continue
        if ch == "/" and nxt == "*":
            end = source.find("*/", i + 2)
            i = len(source) if end < 0 else end + 2
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return source[m.start():i + 1]
        i += 1
    raise AssertionError(f"JS 函数 {name} 括号不闭合")


def _run_node(js: str) -> dict:
    if NODE is None:
        pytest.skip("本机无 node，前端行为跑不起来")
    with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False,
                                     encoding="utf-8") as f:
        f.write(js)
        path = f.name
    try:
        r = subprocess.run([NODE, path], capture_output=True, text=True,
                           timeout=60, encoding="utf-8")
    finally:
        Path(path).unlink(missing_ok=True)
    assert r.returncode == 0, f"node 执行失败：{r.stderr[-1000:]}"
    line = [x for x in r.stdout.splitlines() if x.startswith("<<RESULT>>")]
    assert line, f"node 没产出结果：{r.stdout[-500:]}"
    return json.loads(line[-1][len("<<RESULT>>"):])


# ── D-1：宽表横向滚动包裹（静态锚点；动态溢出断言在冒烟） ──────────────────
def test_d1_ota_and_fw_tables_wrapped_in_scroll_container():
    html = _html()
    assert '<div class="v2-table-scroll"><table id="otaDevTable">' in html, \
        "卫星台账表必须包横向滚动容器"
    assert '<div class="v2-table-scroll"><table id="fwTable">' in html, \
        "固件仓表必须包横向滚动容器"
    # 包裹闭合，且渲染选择器仍指向 tbody（包裹不得破坏行渲染）。
    assert html.count("</table></div>") >= 2
    assert '$("#otaDevTable tbody")' in html
    assert '$("#fwTable tbody")' in html


def test_d1_scroll_container_css_clips_horizontal_overflow():
    css = _v2_css()
    m = re.search(r"\.v2-table-scroll\s*\{[^}]*\}", css)
    assert m, "缺少 .v2-table-scroll 规则"
    block = m.group(0)
    assert "overflow-x: auto" in block, "容器必须横向可滚动"
    # 表至少铺满容器（空态 colspan 行不留白），超宽时在容器内横滑。
    assert re.search(r"\.v2-table-scroll\s*>\s*table\s*\{[^}]*min-width:\s*100%", css)


# ── D-2：legacy 守卫扩到 #tab-system（静态锚点 + node 行为） ────────────────
def test_d2_legacy_guard_binds_tab_system():
    js = _v2_js()
    guard = _js_function(js, "bindLegacySettingsGuard")
    # 既有 #tab-settings 绑定保留（test_v1719 也钉这条）。
    assert 'document.getElementById("tab-settings")' in guard
    assert 'settings.addEventListener("input", bump);' in guard
    assert 'settings.addEventListener("change", bump);' in guard
    # D-2：守卫跟着 DOM 归属扩到 #tab-system（音乐/安全卡被 prepareLegacyDom 搬过去）。
    assert 'document.getElementById("tab-system")' in guard
    assert 'if (system && system.dataset.v2LegacyGuard !== "1")' in guard
    assert 'system.addEventListener("input", bump);' in guard
    assert 'system.addEventListener("change", bump);' in guard
    assert 'bumpSettingsRev("legacy");' in guard


def _legacy_guard_scenario(with_system: bool) -> dict:
    els_js = ('{ "tab-settings": mkEl("tab-settings"), "tab-system": mkEl("tab-system") }'
              if with_system else '{ "tab-settings": mkEl("tab-settings") }')
    nums = "".join([
        '"use strict";\n',
        _js_function(_v2_js(), "bindLegacySettingsGuard"), "\n",
        r"""
let rev = 0;
function bumpSettingsRev(){ rev += 1; }
function mkEl(id){ return { id: id, dataset: {}, _h: {},
  addEventListener: function (ev, fn) { (this._h[ev] = this._h[ev] || []).push(fn); },
  dispatch: function (ev) { (this._h[ev] || []).forEach(function (fn) { fn({}); }); } }; }
const els = __ELS__;
const document = { getElementById: function (id) { return els[id] || null; } };
let threw = false;
try { bindLegacySettingsGuard(); } catch (e) { threw = true; }
const out = { threw: threw };
if (els["tab-system"]) {
  els["tab-system"].dispatch("input");
  out.systemInput = rev;
  els["tab-system"].dispatch("change");
  out.systemChange = rev;
}
els["tab-settings"].dispatch("input");
out.settingsInput = rev;
els["tab-settings"].dispatch("change");
out.settingsChange = rev;
// 幂等：二次绑定不得重复注册（否则一次编辑 bump 两下）。
bindLegacySettingsGuard();
const before = rev;
if (els["tab-system"]) {
  els["tab-system"].dispatch("input");
  out.secondBindSystemDelta = rev - before;
  out.systemGuardFlag = els["tab-system"].dataset.v2LegacyGuard;
}
out.settingsGuardFlag = els["tab-settings"].dataset.v2LegacyGuard;
console.log("<<RESULT>>" + JSON.stringify(out));
""".replace("__ELS__", els_js),
    ])
    return _run_node(nums)


def test_d2_system_edit_bumps_same_settings_rev():
    res = _legacy_guard_scenario(with_system=True)
    assert res["threw"] is False, res
    # tab-system 的 input/change 与 tab-settings 一样递增同一版本守卫。
    assert res["systemInput"] == 1, res
    assert res["systemChange"] == 2, res
    assert res["settingsInput"] == 3, res
    assert res["settingsChange"] == 4, res
    assert res["secondBindSystemDelta"] == 1, "二次绑定不得重复注册 handler"
    assert res["systemGuardFlag"] == "1" and res["settingsGuardFlag"] == "1", res


def test_d2_guard_without_system_card_still_binds_settings():
    # 没有音乐/安全卡（#tab-system 不存在）时守卫不得抛错，#tab-settings 仍受保护。
    res = _legacy_guard_scenario(with_system=False)
    assert res["threw"] is False, res
    assert res["settingsInput"] == 1 and res["settingsChange"] == 2, res
    assert res["settingsGuardFlag"] == "1", res


# ── D-3：error 路径保留确认卡可操作，不断言「已失效」（静态锚点；动态在冒烟） ──
def test_d3_error_path_keeps_confirm_operable_not_superseded():
    js = _assistant_js()
    run_turn = _js_function(js, "runTurn")
    # 旧的 error 路径 superseded 收口已移除。
    assert "retireConfirmCards(deferredConfirmCards, 'superseded');" not in run_turn
    # 记住本轮前待确认态，error 时恢复（仅当该卡仍 active）。
    assert "const prevPendingConfirm = state.pendingConfirm;" in run_turn
    assert "const pendingCard = prevPendingConfirm && prevPendingConfirm.task" in run_turn
    assert "state.pendingConfirm = (prevPendingConfirm && pendingCard) ? prevPendingConfirm : null;" in run_turn
    # 失败卡仍给中性反馈。
    assert "renderFailure(task, error.message || '请求失败，请稍后重试。');" in run_turn
    # M13 成功路径收口逻辑不变。
    assert "retireConfirmCards(deferredConfirmCards, confirmRetireModeForReply(reply));" in run_turn


def test_d3_superseded_label_retained_for_success_path_only():
    js = _assistant_js()
    retire = _js_function(js, "retireConfirmCards")
    # 成功路径（无关文本使旧确认作废）的「确认已失效」文案保留。
    assert "确认已失效" in retire and "你发送了新的内容" in retire
    mode = _js_function(js, "confirmRetireModeForReply")
    assert "reply.source === 'confirm_exec'" in mode
    assert "reply.source === 'confirm_cancel'" in mode
    assert "return 'superseded';" in mode
    # 整份脚本里不再有 error 路径的字面 superseded 收口调用。
    assert "retireConfirmCards(deferredConfirmCards, 'superseded')" not in js
