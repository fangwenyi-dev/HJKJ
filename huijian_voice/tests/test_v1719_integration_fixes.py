# -*- coding: utf-8 -*-
"""v1.7.19 集成侧低危日志泄露修复回归钉（D3 / D4）。

钉桩纪律沿用本仓惯例（homeassistant 不在测试环境）：
  · 集成侧模块依赖 HA/aioesphomeapi，整包不可导入 → AST 摘单函数/方法执行
    （不复制逻辑），self/hass/config_entries 用最小替身；
  · 脱敏 helper（_redact_url_for_log / _redact_setup_for_log / _redact_setup_uuid）
    一律摘真实出厂代码执行，等价钉防"内联式与 helper 漂移"；
  · 行为臂为主：D3 钉「非 URL 带 token → WARNING 不含 token 原文且仍返回 None」，
    D4 钉「update 分支 DEBUG 不含 token/uuid 原文，但 async_update_reload_and_abort
    仍收到完整未脱敏 config_data（脱敏只影响日志不影响数据）」。

D3 修法说明：warning 按 _redact_url_for_log 同口径内联脱敏式，而非直接调用 helper
——既有钉桩 test_integration_config_flow._clean_mcp_endpoint_fn 以单函数隔离 exec
本函数（命名空间不含 helper），直接引用会 NameError 回归该钉桩且该文件不在写入
范围。本文件的等价钉（test_d3_warning_matches_helper）保证内联式与 helper 不漂移。
"""
import ast
import asyncio
import hashlib
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest

HERE = Path(__file__).resolve().parents[1]
CC = HERE / "custom_components" / "huijian_ai"
CF_PY = CC / "config_flow.py"
HTTP_PY = CC / "huijian" / "http.py"


def _source(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _exec_nodes(path: Path, names, ns: dict | None = None) -> dict:
    """按原顺序 exec 顶层函数/常量（不复制实现），future 注解免求值期绑定。"""
    src = _source(path)
    tree = ast.parse(src)
    wanted = set(names)
    nodes = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if node.name in wanted:
                nodes.append(node)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any(getattr(t, "id", None) in wanted for t in targets):
                nodes.append(node)
    assert nodes, f"{path} 找不到 {sorted(wanted)}"
    body = "from __future__ import annotations\n\n" + "\n\n".join(
        ast.get_source_segment(src, n) for n in nodes
    )
    out = dict(ns or {})
    exec(compile(body, str(path), "exec"), out)  # noqa: S102
    return out


def _extract_method(path: Path, class_name: str, method_name: str, ns: dict):
    """摘类内方法真实源码段 exec（同 test_integration_config_flow 的 AST 范式）。"""
    src = _source(path)
    tree = ast.parse(src)
    cls = next(n for n in tree.body
               if isinstance(n, ast.ClassDef) and n.name == class_name)
    fn = next(n for n in cls.body
              if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
              and n.name == method_name)
    body = "from __future__ import annotations\n\n" + ast.get_source_segment(src, fn)
    out = dict(ns)
    exec(compile(body, str(path), "exec"), out)  # noqa: S102
    return out[method_name]


def _real_redactors():
    """真实出厂脱敏 helper：URL 口径 + setup 快照 + uuid 哈希引用。"""
    cf = _exec_nodes(
        CF_PY,
        {"_redact_url_for_log", "_SETUP_LOG_ENDPOINT_KEYS",
         "_SETUP_LOG_SECRET_KEYS", "_redact_setup_for_log"},
        {},
    )
    uuid_red = _exec_nodes(HTTP_PY, {"_redact_setup_uuid"}, {"hashlib": hashlib})
    return cf["_redact_url_for_log"], cf["_redact_setup_for_log"], uuid_red["_redact_setup_uuid"]


# ════════════════════════════════════════════════════════════════════
#  D3：非 URL 形态 mcp_endpoint 的 WARNING 不得落 token 原文，仍按空处理
# ════════════════════════════════════════════════════════════════════
_NON_URL_WITH_TOKEN = [
    "192.168.1.9:8000/mcp?token=SECRET_TOKEN_123",
    "host/path?token=ABCDEF",
    "?token=ONLY_QUERY",
    "garbage-no-scheme?token=X9",
]


def _clean_fn(logger_name="t.v1719.clean"):
    ns = _exec_nodes(
        CF_PY, {"_clean_mcp_endpoint"},
        {"Any": object, "_LOGGER": logging.getLogger(logger_name)},
    )
    return ns["_clean_mcp_endpoint"]


@pytest.mark.parametrize("value", _NON_URL_WITH_TOKEN)
def test_d3_non_url_warning_redacts_token_and_returns_none(value, caplog):
    f = _clean_fn()
    token = value.split("token=", 1)[1]
    with caplog.at_level(logging.WARNING, logger="t.v1719.clean"):
        assert f(value) is None, "非 URL 形态必须仍按空处理（返回 None）"
    warns = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert warns, "非 URL 形态必须保留告警语义（不得静默吞掉）"
    msg = warns[-1].getMessage()
    assert "按空处理" in msg and "非 URL 形态" in msg, "告警语义被改动"
    assert token not in msg and token not in caplog.text, f"token 原文落 WARNING：{msg}"
    assert "token=" not in caplog.text, f"query 原文落 WARNING：{caplog.text}"


@pytest.mark.parametrize("value", _NON_URL_WITH_TOKEN + ["plain-garbage-no-query"])
def test_d3_warning_matches_helper(value, caplog):
    """等价钉：内联脱敏式与 _redact_url_for_log 逐字同口径（防漂移）。"""
    redact_url, _, _ = _real_redactors()
    f = _clean_fn()
    with caplog.at_level(logging.WARNING, logger="t.v1719.clean"):
        f(value)
    warns = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert warns and warns[-1].args, "warning 必须带脱敏后的实参"
    assert warns[-1].args[0] == redact_url(value), (
        f"内联式与 helper 漂移：{warns[-1].args[0]!r} != {redact_url(value)!r}"
    )


def test_d3_normal_url_and_empty_passthrough(caplog):
    """正常 URL 形态原样穿透、空值归 None，且都不触发 WARNING（行为不变）。"""
    f = _clean_fn()
    with caplog.at_level(logging.WARNING, logger="t.v1719.clean"):
        assert f("https://mcp.hi-chip.com/mcp/?token=OK") == "https://mcp.hi-chip.com/mcp/?token=OK"
        assert f("ws://192.168.1.9:8000/xiaozhi/v1/llm") == "ws://192.168.1.9:8000/xiaozhi/v1/llm"
        assert f("  HTTPS://x.test/mcp ") == "HTTPS://x.test/mcp"
        assert f(None) is None
        assert f("") is None
        assert f("   ") is None
    assert [r for r in caplog.records if r.levelno == logging.WARNING] == [], (
        "合法 URL / 空值不得触发非 URL 告警"
    )


# ════════════════════════════════════════════════════════════════════
#  D4：update 既有 assist 条目的 DEBUG 脱敏，但 entry 更新仍收完整 data
# ════════════════════════════════════════════════════════════════════
_RAW_UUID = "0123456789abcdef0123456789abcdef"
_SECRETS = ("MCP_SECRET", "LLM_SECRET", "STT_SECRET", "TTS_SECRET")


def _assist_config_data():
    return {
        "config_type": "assist",
        "uuid": _RAW_UUID,
        "speak_id": "spk-1",
        "device_name": "客厅语音",
        "mcp_endpoint": "wss://gw.example/mcp?token=MCP_SECRET",
        "llm_endpoint": "ws://192.168.1.9:8000/xiaozhi/v1/llm?token=LLM_SECRET",
        "stt_endpoint": "ws://192.168.1.9:8000/xiaozhi/v1/stt?token=STT_SECRET",
        "tts_endpoint": "ws://192.168.1.9:8000/xiaozhi/v1/tts?token=TTS_SECRET",
    }


class _Entries:
    def __init__(self, entry):
        self._entry = entry

    def async_entry_for_domain_unique_id(self, domain, haid):
        return self._entry


class _FlowStub:
    """最小 flow 替身：只实现 _async_create_or_update_assist 用到的面。"""

    def __init__(self, entry):
        self.hass = SimpleNamespace(config_entries=_Entries(entry))
        self.cleaned = 0
        self.updated = []          # [(entry, data)]
        self.created = []          # [kwargs]
        self.unique_ids = []
        self.abort_checks = 0

    def clean_setup(self):
        self.cleaned += 1

    def async_update_reload_and_abort(self, entry, **kw):
        self.updated.append((entry, kw.get("data")))
        return {"type": "abort", "reason": "reconfigure_successful"}

    async def async_set_unique_id(self, haid):
        self.unique_ids.append(haid)

    def _abort_if_unique_id_configured(self):
        self.abort_checks += 1

    def async_create_entry(self, **kw):
        self.created.append(kw)
        return {"type": "create_entry", **kw}


def _update_assist_fn():
    redact_url, redact_setup, redact_uuid = _real_redactors()

    async def _get_haid(hass):
        return "haid-test"

    ns = {
        "get_haid": _get_haid,
        "DOMAIN": "huijian_ai",
        "_LOGGER": logging.getLogger("t.v1719.cf"),
        "_redact_setup_for_log": redact_setup,
        "_redact_setup_uuid": redact_uuid,
    }
    fn = _extract_method(CF_PY, "ConfigFlowHandler", "_async_create_or_update_assist", ns)
    return fn, redact_url, redact_uuid


def test_d4_update_debug_redacts_token_and_uuid_but_data_intact(caplog):
    fn, redact_url, redact_uuid = _update_assist_fn()
    entry = SimpleNamespace(entry_id="e-assist", unique_id="haid-test")
    flow = _FlowStub(entry)
    config_data = _assist_config_data()
    snapshot = dict(config_data)

    with caplog.at_level(logging.DEBUG, logger="t.v1719.cf"):
        result = asyncio.run(fn(flow, config_data))

    # 走了 update 分支，且 async_update_reload_and_abort 收到完整未脱敏 data
    assert result == {"type": "abort", "reason": "reconfigure_successful"}
    assert len(flow.updated) == 1 and flow.created == []
    got_entry, got_data = flow.updated[0]
    assert got_entry is entry
    assert got_data is config_data, "entry 更新必须收到原 config_data 对象（非脱敏副本）"
    assert got_data == snapshot, "entry 更新收到的 data 被脱敏/篡改"
    assert got_data["uuid"] == _RAW_UUID
    assert "LLM_SECRET" in got_data["llm_endpoint"]
    assert flow.cleaned == 1, "clean_setup 仍须执行（uuid 便签清理不回退）"

    # 原 config_data 未被脱敏副本回写污染
    assert config_data == snapshot

    # DEBUG 日志不含任何 token / uuid 原文
    debugs = [r for r in caplog.records
              if r.levelno == logging.DEBUG and "Update existing assist entry" in r.getMessage()]
    assert debugs, "update 分支必须保留 DEBUG 留痕"
    blob = caplog.text
    for secret in _SECRETS:
        assert secret not in blob, f"端点 token 原文落 DEBUG：{secret}"
    assert _RAW_UUID not in blob, "一次性配网 uuid 原文落 DEBUG"
    assert "token=" not in blob, f"query 原文落 DEBUG：{blob}"

    # 脱敏副本逐键核对：端点走 URL 口径、uuid 走哈希引用、非密键透传
    # 注：logging 对「单个非空 Mapping 实参」会把 record.args 直接设为该 dict
    # （供 %(key)s 格式化），故此处兼容 dict / tuple 两种形态。
    _args = debugs[-1].args
    logged = _args[0] if isinstance(_args, tuple) else _args
    assert logged["uuid"] == redact_uuid(_RAW_UUID)
    for key in ("mcp_endpoint", "llm_endpoint", "stt_endpoint", "tts_endpoint"):
        assert logged[key] == redact_url(config_data[key]), f"{key} 未按 URL 口径脱敏"
        assert "token=" not in logged[key]
    assert logged["device_name"] == "客厅语音"
    assert logged["speak_id"] == "spk-1"
    assert logged["config_type"] == "assist"


def test_d4_create_branch_unchanged(caplog):
    """无既有 entry → create 分支行为不变（unique_id/abort 校验/建条数据完整）。"""
    fn, _, _ = _update_assist_fn()
    flow = _FlowStub(None)
    config_data = _assist_config_data()

    with caplog.at_level(logging.DEBUG, logger="t.v1719.cf"):
        result = asyncio.run(fn(flow, config_data))

    assert flow.updated == [], "无既有 entry 不得走 update 分支"
    assert flow.unique_ids == ["haid-test"]
    assert flow.abort_checks == 1
    assert flow.cleaned == 1
    assert len(flow.created) == 1
    assert flow.created[0]["title"] == "huijian AI"
    assert flow.created[0]["data"] is config_data, "create 分支仍收完整未脱敏 data"
    assert result["type"] == "create_entry"
    # create 分支不打 "Update existing" DEBUG
    assert not [r for r in caplog.records if "Update existing assist entry" in r.getMessage()]
