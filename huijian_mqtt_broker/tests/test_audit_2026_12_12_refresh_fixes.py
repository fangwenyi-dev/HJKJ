"""2026-12-12 复审确认批：面板刷新纪律（P2 新鲜度 / P3 落定期三修）。

这些钉针对的是**行为承诺**，不是实现细节：
  · 新鲜度时间戳只能在前端真拿到 /devices 与 /states 之后推进；
  · 落定期与 30s 静默刷新共用一条串行队列，同 entry 在飞时不重复发请求；
  · PENDING_REBUILD 的整建重试有节流，不许 2s 一次 innerHTML；
  · 落定期截止/去重用 performance.now()（墙钟回拨不延长窗口）。
"""
import re
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
JS = (ROOT / "www" / "js" / "huijian.js").read_text(encoding="utf-8")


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
        p = Path(d) / "panel.js"
        p.write_text(script, encoding="utf-8")
        r = subprocess.run([node, str(p)], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=60)
    assert r.returncode == 0, "node 真跑失败：\n%s\n%s" % (r.stdout, r.stderr)
    assert "OK" in r.stdout, "node 没走到通过标记：\n%s%s" % (r.stdout, r.stderr)


# ══════════ P3-10：落定期用单调钟 ══════════
def test_settle_window_uses_monotonic_clock():
    for name in ("armSettleWindow", "settleTick", "kickOnReturn"):
        body = _body(name)
        assert "performance.now()" in body, "%s 仍用墙钟——NTP 回拨会延长/压制窗口" % name
        assert "Date.now()" not in body, "%s 还残留 Date.now()" % name


# ══════════ P2 新鲜度：只在真成功时推进 ══════════
def test_update_gateway_devices_reports_failure():
    body = _body("_updateGatewayDevicesNow")
    assert "if (!resp.ok) return false;" in body, \
        "/devices 非 2xx 没被当成失败——时间戳会继续前进"
    assert "if (!stateResp.ok) return false;" in body, \
        "/states 非 2xx 没被当成失败——时间戳会继续前进"
    assert re.search(r"return true;\s*\n\s*\} catch", body), \
        "成功路径没有 return true，调用方无法区分成功/失败"
    assert "return false;" in body.split("} catch (e)")[-1], \
        "外层 catch 没返回 false——静默失败会被当成功"


def test_silent_refresh_only_marks_when_all_ok():
    body = _body("silentRefresh")
    assert "let allOk = true;" in body
    assert "if (!ok) allOk = false;" in body
    assert "if (allOk) markPanelSynced();" in body, \
        "逐台刷新失败后仍推进时间戳"
    assert "if (ok) markPanelSynced();" in body, \
        "整建分支没按 loadGateways 的成败决定是否推进"


def test_manual_refresh_marks_on_success():
    body = _body("refreshAll")
    assert "Promise.all([" in body, \
        "手动刷新没有并行化（v2.0.4 C）——状态/hub/网关三个探针串行等待"
    assert "loadGateways()" in body
    assert "if (loaded) markPanelSynced();" in body, \
        "手动刷新成功后新鲜度不推进——刚刷完仍显示「已过期」"


# ══════════ P3-8：串行队列 + 在飞去重（node 真跑） ══════════
def test_device_refresh_queue_dedupes_in_flight():
    _run_node("""
let _deviceRefreshQueue = Promise.resolve();
const _deviceRefreshInFlight = {};
let calls = 0;
function _updateGatewayDevicesNow(entryId, sn) {
    calls++;
    return new Promise(resolve => setTimeout(() => resolve(true), 10));
}
""" + _body("updateGatewayDevices") + """
let bad = [];
function want(cond, msg) { if (!cond) bad.push(msg); }
(async () => {
    const p1 = updateGatewayDevices('e1', 'SN');
    const p2 = updateGatewayDevices('e1', 'SN');
    want(p1 === p2, '同一 entry 在飞时没有被复用——会并发两轮请求');
    await p1;
    want(calls === 1, '在飞期重复入队：calls=' + calls);
    await updateGatewayDevices('e1', 'SN');
    want(calls === 2, '上一轮完成后没有接新一轮：calls=' + calls);
    if (bad.length) { console.log('刷新队列不符: ' + bad.join(' / ')); process.exit(1); }
    console.log('OK');
})();
""")


# ══════════ P3-9：整建节流 ══════════
def test_rebuild_is_throttled_in_settle_window():
    body = _body("_updateGatewayDevicesNow")
    assert "REBUILD_MIN_INTERVAL" in body, "整建没有节流常量——落定期会每 2s 重建一次"
    assert "REBUILD_LAST[entryId]" in body, "没有记录上次整建时刻"
    seg = body.split("if (PENDING_REBUILD[entryId]) {")[-1].split("// fall through")[0]
    assert "REBUILD_MIN_INTERVAL" in seg, "节流判据不在 PENDING 分支里"
    assert "return await loadGatewayDevices" in seg, "首次/过期后没有整建"
    assert "return false" not in seg, \
        "节流窗内直接 return false 会把状态更新也一起冻住——修闪屏不能拿数据新鲜度换"