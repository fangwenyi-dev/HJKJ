# -*- coding: utf-8 -*-
"""v2.8.4：vivo智慧生活前端真实 Node VM 行为测试。

tests/vivo_ui_probe.js 读取真实 www/js/vivo-life.js，只在导出锚点后注入 __test
句柄，用最小 DOM/fetch/定时器替身驱动真实 Promise 状态机（不再只断言字符串存在）：

- init 单例、根/弹窗/键盘监听、status 首次加载（X-Huijian-UI: 1）
- 风险开关 POST enabled → refresh；开启前只读、没有写入口
- QR 绑定 options/start + 每 2s poll；状态/二维码不变不重建 modal（防闪烁）
- QR → select 转换；搜索只隐藏行、全选当前筛选、清空、单个 checkbox 只改计数/按钮
- 保存 POST options/save {flow_id, entry_id, entity_ids} 成功关闭+toast+refresh；
  普通失败保留弹窗/flow/选择；flow_expired 清 flow 并给「重新获取二维码」
- 取消/关闭 await options/cancel，失败保留弹窗并恢复轮询；busy 时 Esc/遮罩无效
- 安装/同步/添加确认（未勾选不发请求）、失败保留弹窗、旧刷新竞态由 refreshAfterWrite 兜住
- 轮询代际 token：关闭重开后旧 poll 响应不得覆盖新 flow/新弹窗
- 服务端 title/label/name/error/版本/二维码 URL 的 DOM XSS 转义
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
JS_PATH = ROOT / "www" / "js" / "vivo-life.js"
PROBE_PATH = Path(__file__).resolve().parent / "vivo_ui_probe.js"


def _node() -> str:
    node = os.environ.get("NODE_BIN") or shutil.which("node") or shutil.which("node.exe")
    assert node, "node 不可用"
    return node


def _vm_script() -> str:
    probe = PROBE_PATH.read_text(encoding="utf-8")
    assert "__JS_PATH__" in probe, "probe 缺少 JS 路径占位符"
    # json.dumps 负责 Windows 反斜杠转义，避免把路径拼坏成非法字符串
    return probe.replace("__JS_PATH__", json.dumps(str(JS_PATH)))


def _run_node(script: str, label: str) -> str:
    with tempfile.TemporaryDirectory() as tmp:
        target = Path(tmp) / (label + ".js")
        target.write_text(script, encoding="utf-8")
        result = subprocess.run(
            [_node(), str(target)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
        )
    assert result.returncode == 0 and (result.stdout or "").strip().endswith("OK"), (
        f"Node 行为测试失败\nSTDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
    )
    return result.stdout


def test_vivo_ui_state_machine_runs_in_real_node_vm():
    stdout = _run_node(_vm_script(), "vivo-ui-probe")
    assert stdout.strip().endswith("OK")


def test_vivo_probe_targets_real_script_without_leaking_test_hooks():
    probe = PROBE_PATH.read_text(encoding="utf-8")
    js = JS_PATH.read_text(encoding="utf-8")
    # 探针只能在真实导出锚点上注入 __test；锚点变化会先失败而不是假绿
    assert "window.VivoLife = { init: init, refresh: refresh };" in js
    assert "window.VivoLife = { init: init, refresh: refresh, __test: {" in probe
    assert "__test" not in js, "生产脚本不应暴露测试钩子"
    for token in (
        "options/start", "options/poll?flow_id=", "options/save", "options/cancel",
        "integration/add", "restart/ack", "refreshAfterWrite",
    ):
        assert token in probe, f"行为探针未覆盖 {token}"
