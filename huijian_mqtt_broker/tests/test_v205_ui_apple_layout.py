"""v2.0.5 · Web 面板 Apple HIG 校准（Apple 设计技能落地钉）。

从 v2.0.4 的同步优化继续：这次只动视觉与设备卡布局，**不动协议/命令值/
实体 ID**。本文件钉住四件事：
  1. 页头图标按钮、状态摘要、主列 + 检查器栏的结构；
  2. 设备瓦片 2/4 列、44px 主控、位置大读数；
  3. 5005 的「内倒」是**可达的独立动作**（不是藏进设置），非 5005 不渲染；
  4. 手机端不再把所有卡片封顶 360px（旧单列口径），改为全宽 2 列。
"""
import re
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
JS = (ROOT / "www" / "js" / "huijian.js").read_text(encoding="utf-8")
CSS = (ROOT / "www" / "css" / "huijian.css").read_text(encoding="utf-8")
INDEX = (ROOT / "www" / "index.html").read_text(encoding="utf-8")


def _body(name):
    hits = [m.start() for m in re.finditer(
        r"(?:async\s+)?function\s+" + re.escape(name) + r"\s*\(", JS)]
    assert len(hits) == 1, "函数 %s 出现 %d 次（应为 1）" % (name, len(hits))
    i = hits[0]
    j = JS.index("{", i)
    depth = 0
    for k in range(j, len(JS)):
        if JS[k] == "{":
            depth += 1
        elif JS[k] == "}":
            depth -= 1
            if depth == 0:
                return JS[i:k + 1]
    raise AssertionError("函数 %s 花括号不配平" % name)


def _node():
    import os
    import shutil
    for cand in (os.environ.get("NODE_BIN"), shutil.which("node"), shutil.which("node.exe")):
        if cand:
            return cand
    raise AssertionError("node 不可用")


def _run_node(script):
    node = _node()
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "v205_ui.js"
        p.write_text(script, encoding="utf-8")
        r = subprocess.run([node, str(p)], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=60)
    assert r.returncode == 0, "node 真跑失败：\n%s\n%s" % (r.stdout, r.stderr)
    assert "OK" in r.stdout, "node 没走到通过标记：\n%s%s" % (r.stdout, r.stderr)


# ── 1. 页面结构 ──────────────────────────────────────────────
def test_page_has_main_inspector_layout_and_summary():
    assert 'class="layout"' in INDEX, "缺主列 + 检查器栏的 .layout"
    # v2.12.0：首页主列保留；检查器侧栏迁入新版小程序页的 mini-side
    assert 'class="main"' in INDEX and 'class="mini-side"' in INDEX, "缺 main / mini-side"
    assert 'id="statusCard"' in INDEX, "状态卡 id 丢了"
    assert 'id="statusSummary"' in INDEX, "缺「全部正常/需检查」摘要"
    assert 'class="icon-btn"' in INDEX and 'id="checkUpdateBtn"' in INDEX, \
        "页头没有 44px 图标按钮/检查更新入口"


def test_status_summary_is_actually_updated():
    body = _body("checkServiceStatus")
    assert "updateStatusSummary()" in body, "状态摘要没有在四探针结束后刷新"
    summary = _body("updateStatusSummary")
    for word in ("dot-err", "dot-warn", "dot-ok", "全部正常"):
        assert word in summary, "摘要判据缺 %s" % word


# ── 2. CSS 尺寸与响应式 ─────────────────────────────────────
def test_css_enforces_44px_controls_and_two_column_mobile():
    assert ".ctrl-btn" in CSS and "height: 44px" in CSS, "主控没有 44px"
    # v2.0.6：内倒不再是"整行次级动作"，而是第 4 颗同规格圆钮（.ctrl-btn.tilt）
    assert ".ctrl-btn.tilt" in CSS, "5005 内倒圆钮缺样式"
    mobile = CSS[CSS.index("@media (max-width: 640px)"):]
    assert "repeat(2, minmax(0, 1fr))" in mobile, "手机端设备瓦片不是 2 列"
    # v2.0.6：右栏 318 → 340（宽屏内容上限 1800）；旧 318 行仍留在文件里做历史层
    assert "grid-template-columns: minmax(0,1fr) 340px" in CSS, \
        "桌面端右栏不是 340px"

# ── 3. 5005 内倒的渲染分支 ──────────────────────────────────
def test_render_device_has_position_hero_and_actions():
    body = _body("renderDevice")
    assert "dev-position-num" in body, "缺位置大读数"
    assert "position-slider" in body, "位置滑块被删"
    assert "device-hint" in body, "速度/力度只读摘要被删"
    assert "data-device-settings" in body, "设置按钮缺可定位标记"
    i_set = body.index("openDeviceSettings(")
    i_ren = body.index("renameDevice(")
    assert i_set < i_ren, "设置按钮不在改名左侧"


def test_render_device_5005_tilt_is_conditional_and_reachable():
    body = _body("renderDevice")
    assert "supportsWindLock" in body, "5005 能力判据丢失"
    assert "ctrl-btn tilt" in body and "controlDevice(" in body, "内倒动作没有渲染"
    assert "\\'a\\'" in body, "内倒仍要发 command 'a'（w_travel=200）"


def test_render_device_node_5005_has_tilt_and_non5005_does_not():
    script = """
const DEVICE_CTX = {};
function rememberDeviceCtx(entryId, dev, states, name) {
  DEVICE_CTX[dev.id] = { entryId: entryId, dev: dev, states: states, name: name };
}
function deviceSnOf(dev) { return dev.sn; }
function findEntityState(dev, domain, suffix) { return (dev.ents || {})[suffix] || null; }
function batteryTextOf() { return ''; }
function paramTextOf(e) { return e ? '60' : '--'; }
function escapeHtml(s) { return String(s); }
function jsAttr(s) { return String(s); }
""" + _body("renderDevice") + """
let bad = [];
function want(cond, msg) { if (!cond) bad.push(msg); }
const cover = { state: 'open', attributes: { position: 65, position_capable: true } };
function dev(sn) {
  return { id: sn, name: '测试窗', name_by_user: null, sn: sn, identifiers: [[ 'window_controller_gateway', sn ]],
           ents: { cover: cover, battery: { state: '80' }, speed: { state: '60' }, strength: { state: '70' } } };
}
const five = renderDevice(dev('5005ABC'), 'cfg', []);
want(five.indexOf('aria-label="内倒"') >= 0, '5005 卡片没有内倒的无障碍名');
want(five.indexOf('ctrl-btn tilt') >= 0, '5005 卡片没有内倒圆钮');
want(five.indexOf("controlDevice('5005ABC','a','cfg')") >= 0, '内倒没有发 command a/w_travel=200');
want(five.indexOf('dev-position-num') >= 0, '缺位置大读数');
const non = renderDevice(dev('5006ABC'), 'cfg', []);
want(non.indexOf('ctrl-btn tilt') < 0 && non.indexOf('内倒') < 0, '非 5005 出现了内倒');
want(non.indexOf('position-slider') >= 0, '非 5005 位置滑块没了');
if (bad.length) { console.log('v2.0.5 设备卡不符: ' + bad.join(' / ')); process.exit(1); }
console.log('OK');
"""
    _run_node(script)


def test_load_device_state_updates_position_hero():
    body = _body("loadDeviceState")
    assert "dev-pos-" in body and "setTextIfChanged(posNumEl" in body, \
        "位置大读数没有跟无感刷新同步"
