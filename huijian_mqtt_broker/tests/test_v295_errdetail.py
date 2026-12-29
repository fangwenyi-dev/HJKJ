# -*- coding: utf-8 -*-
"""WEB-294-1（v2.9.4 复审，Low）：haErrDetail 纯文本错误回退是死路。

旧实现先 `await r.json()`——浏览器对非 JSON 体是先把 body 流读完再 JSON.parse
抛错，流已消费；随后 `r.text()` 必抛「Body is unusable: Body has already been
read」被 catch 吞掉，文档宣称的三级取值「JSON message → 纯文本截 160 → 状态码」
第二级永不生效，detail 死在状态码。

修法：先 `await r.text()` 读一次文本，再对文本 JSON.parse 取 message；失败回退
纯文本截 160，再回退状态码。仅当文本为空/对象无 text() 时才兜底试一次 json()
（兼容既有测试的 json-only 桩；真实 Response 空体的流已被 text() 消费，json()
必抛并被捕获，落回状态码）——body 全程只消费一次。

本文件用 node 真跑生产函数 + 真实 `new Response(...)`（node >= 18 全局可用），
并以静态锚点钉住「先 text 后 json」的读取次序，防止回归到 json 先行。
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
JS = (ROOT / "www" / "js" / "huijian.js").read_text(encoding="utf-8")


def _node():
    node = os.environ.get("NODE_BIN") or shutil.which("node") or shutil.which("node.exe")
    assert node, "node 不可用，无法真跑 Web 函数"
    return node


def _extract(name: str, src: str = JS) -> str:
    pat = re.compile(r"(?:async\s+)?function\s+" + re.escape(name) + r"\s*\(")
    hits = list(pat.finditer(src))
    assert len(hits) == 1, "%s 出现 %d 次" % (name, len(hits))
    i = hits[0].start()
    j = src.index("{", i)
    depth = 0
    for k in range(j, len(src)):
        if src[k] == "{":
            depth += 1
        elif src[k] == "}":
            depth -= 1
            if depth == 0:
                return src[i:k + 1]
    raise AssertionError("函数 %s 花括号不配平" % name)


def _run_node(script: str) -> str:
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "probe.js"
        p.write_text(script, encoding="utf-8")
        r = subprocess.run(
            [_node(), str(p)], capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=60,
        )
    assert r.returncode == 0, (
        "node 真跑失败\nSTDOUT:\n%s\nSTDERR:\n%s" % (r.stdout, r.stderr)
    )
    return r.stdout


def _run_ok(script: str) -> None:
    out = _run_node(script)
    assert "OK" in out, "node 真跑未输出 OK:\n%s" % out


# ════════════════════════════════════════════════════════════════════
# A) 结构锚点：先 text() 后 json()，body 只消费一次
# ════════════════════════════════════════════════════════════════════
def test_haerrdetail_reads_text_before_json_static_anchor():
    body = _extract("haErrDetail")
    i_text = body.find(".text(")
    i_json = body.find(".json(")
    assert i_text >= 0, "haErrDetail 不再读 text()——纯文本级又会成死路"
    assert i_json >= 0 and i_text < i_json, \
        "必须先 text() 后 json()（WEB-294-1：json 先行会消费 body 流，text 回退必抛）"
    assert body.count(".text(") == 1, "text() 只允许读一次（重复读必抛 Body unusable）"
    assert body.count(".json(") == 1, "json() 只允许兜底读一次"
    assert "JSON.parse(text)" in body, "应对 text 结果做 JSON.parse，而非先 r.json()"
    assert "160" in body, "纯文本截 160 口径丢失"


# ════════════════════════════════════════════════════════════════════
# B) 核心回归：非 JSON 体必须回纯文本，不再死在状态码
# ════════════════════════════════════════════════════════════════════
def test_haerrdetail_plain_text_body_returns_text_not_status():
    script = (
        _extract("haErrDetail") + "\n"
        + r"""
let bad = 0;
function want(cond, msg) { if (!cond) { bad++; console.log('FAIL ' + msg); } }
(async function () {
    const r = new Response('plain text error', { status: 400 });
    const detail = await haErrDetail(r);
    want(typeof detail === 'string', '返回不是字符串: ' + typeof detail);
    want(detail.indexOf('plain text error') >= 0,
         '非 JSON 体未回纯文本（第二级死路回归）: ' + detail);
    want(detail.indexOf('HA API 400') < 0, '仍死在状态码: ' + detail);
    want(r.bodyUsed === true, 'body 应已被消费一次');
    // 中文纯文本体同样要原样 surfaced（nginx/HA 代理可能回中文错误页片段）。
    const r2 = new Response('网关拒绝：设备不在线', { status: 502 });
    const d2 = await haErrDetail(r2);
    want(d2 === '网关拒绝：设备不在线', '中文纯文本体丢失: ' + d2);
    if (bad) { console.log('haErrDetail 纯文本回退不符: ' + bad + ' 处'); process.exit(1); }
    console.log('OK');
})();
"""
    )
    _run_ok(script)


# ════════════════════════════════════════════════════════════════════
# C) 三级取值口径：JSON message 优先 → 纯文本 → 空体回状态码
# ════════════════════════════════════════════════════════════════════
def test_haerrdetail_json_message_wins_and_empty_body_falls_to_status():
    script = (
        _extract("haErrDetail") + "\n"
        + r"""
let bad = 0;
function want(cond, msg) { if (!cond) { bad++; console.log('FAIL ' + msg); } }
(async function () {
    // 第一级：JSON message。
    let d = await haErrDetail(new Response(JSON.stringify({ message: '真实原因' }), { status: 400 }));
    want(d === '真实原因', 'JSON message 未优先: ' + d);
    // 第一级变体：error.message 嵌套。
    d = await haErrDetail(new Response(JSON.stringify({ error: { message: '嵌套原因' } }), { status: 400 }));
    want(d === '嵌套原因', 'error.message 嵌套取值丢失: ' + d);
    // 第三级：空体回退状态码（真实 Response 空体 json() 必抛并被捕获）。
    d = await haErrDetail(new Response('', { status: 502 }));
    want(d === 'HA API 502', '空体未回退状态码: ' + d);
    // JSON 但无 message：落第二级纯文本（原样文本，截 160 内）。
    d = await haErrDetail(new Response(JSON.stringify({ code: 1 }), { status: 400 }));
    want(d === '{"code":1}', 'JSON 无 message 应落纯文本级: ' + d);
    if (bad) { console.log('haErrDetail 三级取值不符: ' + bad + ' 处'); process.exit(1); }
    console.log('OK');
})();
"""
    )
    _run_ok(script)


# ════════════════════════════════════════════════════════════════════
# D) 纯文本截 160 口径
# ════════════════════════════════════════════════════════════════════
def test_haerrdetail_long_plain_text_truncated_to_160():
    script = (
        _extract("haErrDetail") + "\n"
        + r"""
let bad = 0;
function want(cond, msg) { if (!cond) { bad++; console.log('FAIL ' + msg); } }
(async function () {
    const long = 'x'.repeat(200);
    const d = await haErrDetail(new Response(long, { status: 400 }));
    want(d.length === 160, '超 160 未截断: len=' + d.length);
    want(d === 'x'.repeat(160), '截断内容不对');
    const exact = 'y'.repeat(160);
    const d2 = await haErrDetail(new Response(exact, { status: 400 }));
    want(d2 === exact, '恰 160 字被误截');
    if (bad) { console.log('haErrDetail 截 160 不符: ' + bad + ' 处'); process.exit(1); }
    console.log('OK');
})();
"""
    )
    _run_ok(script)


# ════════════════════════════════════════════════════════════════════
# E) 兜底：null/无方法/读体失败 → 状态码；json-only 旧桩仍可用
# ════════════════════════════════════════════════════════════════════
def test_haerrdetail_null_unreadable_and_legacy_stub_fallbacks():
    script = (
        _extract("haErrDetail") + "\n"
        + r"""
let bad = 0;
function want(cond, msg) { if (!cond) { bad++; console.log('FAIL ' + msg); } }
(async function () {
    // null / 无 status 无方法：口径与旧版一致（'HA API ' + (r && r.status)）。
    let d = await haErrDetail(null);
    want(d === 'HA API null', 'null 兜底口径变了: ' + d);
    d = await haErrDetail({});
    want(d === 'HA API undefined', '无 status 对象口径变了: ' + d);
    // text() 与 json() 都抛（网络中断/流不可读）：回状态码，不得向外抛。
    d = await haErrDetail({
        status: 500,
        text: async () => { throw new Error('net down'); },
        json: async () => { throw new Error('net down'); },
    });
    want(d === 'HA API 500', '读体失败未回状态码: ' + d);
    // 旧桩形态①：只有 json() 没有 text()（test_audit_2026_10_26_sales_face 的桩）。
    d = await haErrDetail({ status: 400, json: async () => ({ message: '旧桩真话' }) });
    want(d === '旧桩真话', '无 text() 的 json-only 对象丢了 message: ' + d);
    // 旧桩形态②：text() 返回空串但 json() 有 message（test_web_fix_20261228_core 改名桩）。
    d = await haErrDetail({
        status: 400,
        text: async () => '',
        json: async () => ({ message: '重命名失败真话' }),
    });
    want(d === '重命名失败真话', '空文本+json 桩丢了 message: ' + d);
    if (bad) { console.log('haErrDetail 兜底不符: ' + bad + ' 处'); process.exit(1); }
    console.log('OK');
})();
"""
    )
    _run_ok(script)