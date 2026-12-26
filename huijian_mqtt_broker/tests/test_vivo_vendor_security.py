# -*- coding: utf-8 -*-
"""vivo 内置快照的日志脱敏守卫。

- AST 静态锁定：vendor 的所有日志调用都不得直接引用敏感变量/属性（除非显式
  经过安全摘要助手）；绑定码/二维码 base64/user_code/entry.data/bridge_device
  repr 任何一项重新进日志都会立刻报红。
- 行为锁定：单独加载不依赖 Home Assistant 的 ``v_utils/redact.py``，对上游真实
  会遇到的几类泄漏样本断言脱敏结果；并检查 VLog 中央防线仍然接线。
"""
from __future__ import annotations

import ast
import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VENDOR = ROOT / "vendor" / "vivohomebridge"

FORBIDDEN_NAMES = {
    "bind_code",
    "bindCode",
    "img_base64",
    "qrcode_str",
    "_qrcode_base64",
    "bcode_dict_result",
    "bcode_dict_data",
    "entry_data",
    "bridge_device",
    "user_code",
    "bind_result_dict",
    "access_host_result",
    "result_str",
    "config_entry",
    "event",
    "data",
    "devices",
    "entities",
    "device_list",
    "msg",
    "entry",
    "body",
    "payload",
    "success_devs",
}
FORBIDDEN_ATTRS = {
    "bind_code",
    "user_code",
    "host_list",
    "mac",
    "data",
    "entry_data",
    "bridge_device",
    "img_base64",
    "qrcode_str",
}
# 这些助手只返回安全摘要/键名/计数，允许在日志表达式内部消费敏感对象。
SAFE_HELPERS = {
    "_log_keys",
    "_log_bcode_summary",
    "_log_bridge_summary",
    "_bcode_log_summary",
    "redact_text",
    "safe_summary",
}


def _load_redact():
    path = VENDOR / "v_utils" / "redact.py"
    spec = importlib.util.spec_from_file_location("vivo_vendor_redact_test", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _iter_log_calls():
    for path in sorted(VENDOR.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if (
                isinstance(func, ast.Attribute)
                and isinstance(func.value, ast.Name)
                and func.value.id in {"VLog", "_LOGGER", "LOGGER"}
            ):
                yield path, node, f"{func.value.id}.{func.attr}"


def _bad_expressions(call: ast.Call) -> list[str]:
    """Return forbidden names/attrs directly used by a logging call."""

    found: list[str] = []
    for arg in call.args:
        stack = [arg]
        while stack:
            node = stack.pop()
            if isinstance(node, ast.Call):
                if isinstance(node.func, ast.Name) and node.func.id in SAFE_HELPERS:
                    continue
                stack.extend(node.args)
                stack.extend(kw.value for kw in node.keywords)
                continue
            if isinstance(node, ast.Name) and node.id in FORBIDDEN_NAMES:
                found.append(node.id)
            if isinstance(node, ast.Attribute) and node.attr in FORBIDDEN_ATTRS:
                found.append(f".{node.attr}")
            stack.extend(ast.iter_child_nodes(node))
    return found


def test_vendor_logging_never_directly_formats_sensitive_values():
    scanned = 0
    offenders: list[str] = []
    for path, call, label in _iter_log_calls():
        scanned += 1
        bad = _bad_expressions(call)
        if bad:
            offenders.append(
                f"{path.relative_to(VENDOR)}:{call.lineno} {label} 引用敏感表达式 {bad}"
            )
    assert scanned >= 100, f"日志调用扫描数量异常（{scanned}），守卫可能失效"
    assert offenders == [], "上游日志重新引入了敏感字段：\n" + "\n".join(offenders)


def test_redaction_module_removes_bind_code_qr_and_device_repr():
    redact = _load_redact()
    bind_code = "SECRET_BIND_CODE_123"
    user_code = "SECRET_USER_CODE_456"
    host = "SECRET_HOST_789"
    mac = "SECRET_MAC_AAA"
    secrets = (bind_code, user_code, host, mac, "SECRET_TOKEN", "SECRET_PW")
    samples = [
        f"{{'bind_code': '{bind_code}', 'expireIn': 300}}",
        (
            '{"user_code": "%s", "mac": "%s", "host_list": ["%s"], '
            '"data": {"ha_bind_code": "%s"}}' % (user_code, mac, host, bind_code)
        ),
        (
            f"VBridgeDevice(name='桥', mac='{mac}', host_list=['{host}'], "
            f"user_code='{user_code}')"
        ),
        "{'code': 10000, 'data': {'ha_bind_code': '" + bind_code + "', 'img': 'x'}}",
        "data:image/png;base64," + "A" * 240,
        "token=SECRET_TOKEN password='SECRET_PW'",
    ]
    for sample in samples:
        output = redact.redact_text(sample)
        for secret in secrets:
            assert secret not in output, f"脱敏遗漏：{secret}\n输出：{output[:200]}"
        assert "AAAA" not in output
        assert "[redacted" in output
    bare_base64 = "QUJD" * 40
    output = redact.redact_text(f"raw payload {bare_base64} done")
    assert bare_base64 not in output
    assert "redacted-base64" in output
    # 普通诊断文本不应被破坏。
    plain = "data_keys: ['config_devices'] device_count: 3"
    assert redact.redact_text(plain) == plain


def test_safe_summary_truncates_and_redacts():
    redact = _load_redact()
    value = {"user_code": "SECRET_USER", "note": "日志" * 500}
    output = redact.safe_summary(value, max_len=80)
    assert "SECRET_USER" not in output
    assert len(output) <= 80
    assert output.endswith("...")


def test_vlog_central_redaction_is_wired():
    source = (VENDOR / "v_utils" / "vlog.py").read_text(encoding="utf-8")
    assert "from .redact import redact_text" in source
    assert "redact_text(content)" in source, "VLog._log 的中央脱敏不能丢"


def test_vendor_patch_doc_keeps_upstream_provenance_and_scope():
    doc = (VENDOR / "HUIJIAN_PATCHES.md").read_text(encoding="utf-8")
    assert "0cec2e3887d692db212da13f6677e0561d0f0d94" in doc
    assert "2026.09.22.1790076481" in doc
    assert "Apache License 2.0" in doc
    assert "仅日志脱敏" in doc
    # 上游许可证与来源说明必须仍在。
    assert (VENDOR / "LICENSE").is_file()
    assert "0cec2e3887d692db212da13f6677e0561d0f0d94" in (
        VENDOR / "UPSTREAM.md"
    ).read_text(encoding="utf-8")
