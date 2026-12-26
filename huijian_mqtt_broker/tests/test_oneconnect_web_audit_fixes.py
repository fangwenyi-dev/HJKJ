# -*- coding: utf-8 -*-
"""v2.8.1 华为 Web 修复：删除告警展示、孤儿删除入口、超时预算（真实执行 JS 函数）。"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
WWW = ROOT / "www"
JS = (WWW / "js" / "huawei-life.js").read_text(encoding="utf-8")
RULE_SH = (ROOT / "run.sh").read_text(encoding="utf-8")
INGRESS = (ROOT / "ingress.conf").read_text(encoding="utf-8")


def _node():
    node = os.environ.get("NODE_BIN") or shutil.which("node") or shutil.which("node.exe")
    assert node, "node 不可用"
    return node


def _extract(name: str, src: str = JS) -> str:
    pat = re.compile(r"(?:async\s+)?function\s+" + re.escape(name) + r"\s*\(")
    hits = [m.start() for m in pat.finditer(src)]
    assert len(hits) == 1, f"{name} 出现 {len(hits)} 次"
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
    raise AssertionError(f"{name} 花括号不配平")


def _run_node(script: str):
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "probe.js"
        p.write_text(script, encoding="utf-8")
        r = subprocess.run(
            [_node(), str(p)], capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=60,
        )
    assert r.returncode == 0 and "OK" in (r.stdout or ""), (
        f"node 真跑失败\nSTDOUT:\n{r.stdout}\nSTDERR:\n{r.stderr}"
    )


def test_oneconnect_timeout_budgets_exceed_backend_worst_and_stay_below_nginx():
    block = re.search(r"var TIMEOUTS = \{(.*?)\n    \};", JS, re.S)
    assert block, "TIMEOUTS 块缺失"
    values = {
        key: int(value)
        for key, value in re.findall(r"(\w+):\s*(\d+)", block.group(1))
    }
    # 后端各路径的合法串行最坏耗时（秒→毫秒）；改 agent 的上游 timeout 时同步这里。
    backend_worst_ms = {
        "status": 40_000,       # 15(/states)+10(/config)+15(handlers)
        "openers": 25_000,      # 15(/states)+10(/config)
        "haDevices": 50_000,    # 25(_snapshot)+25(ha_overview)
        "enabled": 10_000,
        "reload": 125_000,      # 10+25+90(button)
        "mapping": 165_000,     # 10+25+90+25(wait)+15(notifications)
        "removeMapping": 165_000,
        "flowStart": 55_000,    # 10+15(handlers)+30(POST)
        "flowComplete": 42_000, # 10+30(POST)+2(persist wait)
        "optionsStart": 40_000, # 10+30
        "optionsSave": 40_000,
        # 初查 1 次 + 重试循环 8 次，每次 WS timeout=8s，且循环间 sleep 0.5s。
        "pairing": 147_200,     # 10+60(reload)+1.2+9×8(WS)+4
        "cancel": 10_000,
    }
    for name, backend in backend_worst_ms.items():
        assert name in values, f"缺 timeout: {name}"
        assert values[name] > backend, f"{name}={values[name]} 未高于后端最坏 {backend}"
        assert values[name] < 180_000, f"{name}={values[name]} 不应超过 nginx 180s"
        # 常量必须真的被该端点使用，不能被声明成死预算。
        assert f"TIMEOUTS.{name}" in JS
    assert "proxy_read_timeout 180s;" in INGRESS
    assert "proxy_read_timeout 180s;" in RULE_SH
    # 安装/同步/重启提示等其余请求也不能超过 nginx。
    for name, value in values.items():
        assert value < 180_000, f"{name}={value}"


def test_delete_outcome_warns_when_ok_has_reload_warning_and_keeps_error_message():
    fn = _extract("deleteOutcome")
    script = fn + r"""
const target = { name: '窗', key: 'orphan' };
const warned = deleteOutcome(
  { ok: true, reload: { warning: 'SMB 探活失败，无法确认删除' } }, target
);
if (warned.type !== 'warn' || warned.message !== 'SMB 探活失败，无法确认删除') {
  throw new Error('ok+warning 仍被当成成功: ' + JSON.stringify(warned));
}
const failedWithWarning = deleteOutcome(
  { ok: false, reload: { warning: 'SMB 探活失败，无法确认删除' },
    error: '映射已删除，可重试' }, target
);
if (failedWithWarning.type !== 'warn'
    || failedWithWarning.message !== 'SMB 探活失败，无法确认删除') {
  throw new Error('失败响应丢了 warning: ' + JSON.stringify(failedWithWarning));
}
const failed = deleteOutcome(
  { ok: false, error: '云端删除未确认，可点「重载子设备配置」重试' }, target
);
if (failed.type !== 'warn'
    || failed.message !== '云端删除未确认，可点「重载子设备配置」重试') {
  throw new Error('失败提示被改写: ' + JSON.stringify(failed));
}
const ok = deleteOutcome({ ok: true, reload: {} }, target);
if (ok.type !== 'ok' || ok.message !== '已删除映射：窗') {
  throw new Error('正常成功提示错误: ' + JSON.stringify(ok));
}
console.log('OK');
"""
    _run_node(script)
    # 结果卡/confirmDelete 必须走上述逻辑，而不是继续看 ok 直接报成功。
    assert "deleteOutcome(result, target)" in JS


def test_result_card_renders_reload_warning_and_error_state():
    script = (
        _extract("esc")
        + "\n"
        + _extract("reloadWarningHtml")
        + "\n"
        + _extract("resultCardHtml")
        + r"""
let S = {
  lastResult: {
    ok: false,
    removed: 'orphan_key',
    backup: 'mapping.yaml.bak',
    reload: {
      warning: 'SMB 二次探活失败 <无法确认>',
      error: 'x'
    },
    error: '映射已删除，但云端删除未确认'
  },
  busy: false
};
function selectedGateway() { return { entry_id: 'entry-one' }; }
const html = resultCardHtml();
if (!html.includes('is-warn') || html.includes('is-ok')) {
  throw new Error('删除失败仍渲染成成功: ' + html);
}
if (!html.includes('映射已删除，重载待确认')) throw new Error('标题仍声称已删除');
if (!html.includes('SMB 二次探活失败 &lt;无法确认&gt;')) {
  throw new Error('reload.warning 未转义展示: ' + html);
}
if (!html.includes('映射已删除，但云端删除未确认')) throw new Error('error 未展示');
console.log('OK');
"""
    )
    _run_node(script)


def test_gateway_card_exposes_delete_for_every_child_key():
    script = (
        _extract("esc")
        + "\n"
        + _extract("mappingDeleteButtonsHtml")
        + "\n"
        + _extract("gatewayCardHtml")
        + r"""
function retiredModelsWarningHtml() { return ''; }
let S = {
  status: {
    pairing_error: null,
    bridge: {
      entries: [{
        entry_id: 'entry-one',
        serial: 'A5D81406995F4C5F',
        online: null,
        ha_child_count: 1,
        children: [{
          key: 'orphan_child_key',
          product_id: '9MY5',
          friendly_name: '被禁用/改名的开窗器',
          managed: true
        }],
        mapping_path: '.storage/oneconnect_bridge/gateways/A5/mapping.yaml',
        interface_ip: '192.168.1.91',
        mapping_error: null,
        reload_entity_id: 'button.reload'
      }]
    }
  },
  busy: false
};
function selectedGateway() { return S.status.bridge.entries[0]; }
const html = gatewayCardHtml();
if (!html.includes('data-oc-action="remove-mapping"')) {
  throw new Error('父网关卡没有删除入口: ' + html);
}
if (!html.includes('data-child-key="orphan_child_key"')) throw new Error('缺 child_key');
if (!html.includes('data-entry-id="entry-one"')) throw new Error('缺 entry_id');
if (!html.includes('被禁用/改名的开窗器')) throw new Error('缺设备名');
console.log('OK');
"""
    )
    _run_node(script)
