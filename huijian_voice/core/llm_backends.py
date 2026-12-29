"""LLM 后端适配层（v1.7.9）。

不同厂商的对话协议在这里归一成内部消息（OpenAI Chat Completions 风格）：

    {"role": "assistant", "content": str|None,
     "tool_calls": [{"id": ..., "type": "function",
                     "function": {"name": ..., "arguments": "<json>"}}]}

支持的后端（llm.profiles[].backend / 旧单套 llm.backend）：

- openai_chat      OpenAI 兼容 /chat/completions（默认，行为与旧版逐字节同）
- ollama           Ollama（走它的 OpenAI 兼容 /v1/chat/completions）
- llama_cpp        llama.cpp server（同上；默认 :8080）
- openai_responses OpenAI Responses API（/responses，工具与消息形态不同）
- anthropic        Anthropic Messages API（/v1/messages，x-api-key + 流事件不同）

纪律：本模块只做协议转换与纯解析，不触碰 HA / 执行器 / settings 落盘；
工具执行仍由 core.agent._tool 的白名单与安全闸统一负责。
"""
from __future__ import annotations

import json
import time
from typing import Any

import aiohttp

# ── 后端标识与默认值 ────────────────────────────────────────────────
BACKEND_OPENAI_CHAT = "openai_chat"
BACKEND_OLLAMA = "ollama"
BACKEND_LLAMA_CPP = "llama_cpp"
BACKEND_OPENAI_RESPONSES = "openai_responses"
BACKEND_ANTHROPIC = "anthropic"

BACKENDS = (
    BACKEND_OPENAI_CHAT,
    BACKEND_OLLAMA,
    BACKEND_LLAMA_CPP,
    BACKEND_OPENAI_RESPONSES,
    BACKEND_ANTHROPIC,
)

# 审计优化（2026-12-29）：probe 的连通性测试响应体给上限——base_url 误指
# 大文件/滴流代理时旧形 `await r.text()` 整包进内存（20–60s 时间窗）。
_LLM_PROBE_MAX_BYTES = 1 << 20

BACKEND_LABELS = {
    BACKEND_OPENAI_CHAT: "OpenAI 兼容 · Chat Completions",
    BACKEND_OLLAMA: "Ollama · 本地",
    BACKEND_LLAMA_CPP: "llama.cpp server · 本地",
    BACKEND_OPENAI_RESPONSES: "OpenAI · Responses API",
    BACKEND_ANTHROPIC: "Anthropic · Messages API",
}

_DEFAULT_BASE = {
    BACKEND_OLLAMA: "http://127.0.0.1:11434/v1",
    BACKEND_LLAMA_CPP: "http://127.0.0.1:8080/v1",
    BACKEND_OPENAI_RESPONSES: "https://api.openai.com/v1",
    BACKEND_ANTHROPIC: "https://api.anthropic.com",
}

_ALIASES = {
    "": BACKEND_OPENAI_CHAT,
    "openai": BACKEND_OPENAI_CHAT,
    "openai_compat": BACKEND_OPENAI_CHAT,
    "openai-compatible": BACKEND_OPENAI_CHAT,
    "openai_chat_completions": BACKEND_OPENAI_CHAT,
    "chat_completions": BACKEND_OPENAI_CHAT,
    "chat": BACKEND_OPENAI_CHAT,
    "llamacpp": BACKEND_LLAMA_CPP,
    "llama.cpp": BACKEND_LLAMA_CPP,
    "llama_cpp_server": BACKEND_LLAMA_CPP,
    "llamacpp_server": BACKEND_LLAMA_CPP,
    "llama-server": BACKEND_LLAMA_CPP,
    "responses": BACKEND_OPENAI_RESPONSES,
    "openai-responses": BACKEND_OPENAI_RESPONSES,
    "anthropic_messages": BACKEND_ANTHROPIC,
    "anthropic_messages_api": BACKEND_ANTHROPIC,
    "claude": BACKEND_ANTHROPIC,
    "claude_messages": BACKEND_ANTHROPIC,
}

# 无法识别的值一律回落 openai_chat（存量配置/手改 settings.json 不因未知串炸掉）
def normalize_backend(value: Any) -> str:
    s = str(value or "").strip().lower()
    if s in BACKENDS:
        return s
    return _ALIASES.get(s, BACKEND_OPENAI_CHAT)


def backend_label(value: Any) -> str:
    return BACKEND_LABELS.get(normalize_backend(value), BACKEND_LABELS[BACKEND_OPENAI_CHAT])


def default_base_url(value: Any) -> str:
    return _DEFAULT_BASE.get(normalize_backend(value), "")


def requires_base_url(value: Any) -> bool:
    """仅通用 OpenAI 兼容通道要求用户显式填 Base URL（其余后端有内置默认地址）。"""
    return normalize_backend(value) == BACKEND_OPENAI_CHAT


def profile_base(profile: dict) -> str:
    backend = normalize_backend((profile or {}).get("backend"))
    base = str((profile or {}).get("base_url") or "").strip()
    return base or default_base_url(backend)


# ── URL 归一化 ─────────────────────────────────────────────────────
def _chat_completions_url(backend: str, base: str) -> str:
    base = (base or "").strip().rstrip("/")
    if base.endswith("/chat/completions"):
        return base
    if backend in (BACKEND_OLLAMA, BACKEND_LLAMA_CPP):
        if base.endswith("/v1"):
            return base + "/chat/completions"
        return base + "/v1/chat/completions"
    return base + "/chat/completions"


def _responses_url(base: str) -> str:
    base = (base or "").strip().rstrip("/")
    if base.endswith("/responses"):
        return base
    return base + "/responses"


def _messages_url(base: str) -> str:
    base = (base or "").strip().rstrip("/")
    if base.endswith("/messages"):
        return base
    if base.endswith("/v1"):
        return base + "/messages"
    return base + "/v1/messages"


# ── 工具/消息形态转换 ───────────────────────────────────────────────
def _text(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for p in content:
            if isinstance(p, dict):
                if p.get("type") in ("text", "input_text", "output_text"):
                    parts.append(str(p.get("text") or ""))
                elif p.get("type") == "tool_result":
                    parts.append(_text(p.get("content")))
            elif p is not None:
                parts.append(str(p))
        return "".join(parts)
    if isinstance(content, dict):
        return str(content.get("text") or "")
    return str(content)


def _json_args(args: Any) -> str:
    if isinstance(args, str):
        return args
    if args is None:
        return "{}"
    try:
        return json.dumps(args, ensure_ascii=False)
    except (TypeError, ValueError):
        return "{}"


def _parse_args(args: Any) -> dict:
    if isinstance(args, dict):
        return args
    if isinstance(args, str):
        try:
            v = json.loads(args) if args.strip() else {}
            return v if isinstance(v, dict) else {}
        except (TypeError, ValueError):
            return {}
    return {}


def tools_for_responses(tools: Any) -> list[dict]:
    out = []
    for t in tools or []:
        fn = t.get("function") if isinstance(t, dict) else None
        if not isinstance(fn, dict):
            continue
        out.append({
            "type": "function",
            "name": str(fn.get("name") or ""),
            "description": str(fn.get("description") or ""),
            "parameters": fn.get("parameters") or {"type": "object", "properties": {}},
        })
    return out


def tools_for_anthropic(tools: Any) -> list[dict]:
    out = []
    for t in tools or []:
        fn = t.get("function") if isinstance(t, dict) else None
        if not isinstance(fn, dict):
            continue
        out.append({
            "name": str(fn.get("name") or ""),
            "description": str(fn.get("description") or ""),
            "input_schema": fn.get("parameters") or {"type": "object", "properties": {}},
        })
    return out


def _responses_input(messages: list) -> tuple[list, str]:
    system_parts: list[str] = []
    items: list[dict] = []
    for m in messages or []:
        if not isinstance(m, dict):
            continue
        role = m.get("role")
        content = m.get("content")
        if role == "system":
            text = _text(content)
            if text:
                system_parts.append(text)
        elif role == "tool":
            items.append({
                "type": "function_call_output",
                "call_id": str(m.get("tool_call_id") or ""),
                "output": _text(content),
            })
        elif role == "assistant":
            if content:
                items.append({"role": "assistant", "content": _text(content)})
            for tc in m.get("tool_calls") or []:
                if not isinstance(tc, dict):
                    continue
                fn = tc.get("function") or {}
                items.append({
                    "type": "function_call",
                    "call_id": str(tc.get("id") or tc.get("call_id") or ""),
                    "name": str(fn.get("name") or ""),
                    "arguments": _json_args(fn.get("arguments")),
                })
        else:  # user / developer
            if content is None:
                continue
            items.append({"role": role or "user", "content": _text(content)})
    return items, "\n\n".join(system_parts)


def _blocks(content: Any) -> list[dict]:
    if isinstance(content, list):
        return list(content)
    text = _text(content)
    return [{"type": "text", "text": text}] if text else []


def _anthropic_messages(messages: list) -> tuple[list, str]:
    system_parts: list[str] = []
    raw: list[dict] = []
    for m in messages or []:
        if not isinstance(m, dict):
            continue
        role = m.get("role")
        content = m.get("content")
        if role == "system":
            text = _text(content)
            if text:
                system_parts.append(text)
        elif role == "tool":
            raw.append({"role": "user", "content": [{
                "type": "tool_result",
                "tool_use_id": str(m.get("tool_call_id") or ""),
                "content": _text(content),
            }]})
        elif role == "assistant":
            blocks: list[dict] = []
            if content:
                blocks.append({"type": "text", "text": _text(content)})
            for tc in m.get("tool_calls") or []:
                if not isinstance(tc, dict):
                    continue
                fn = tc.get("function") or {}
                blocks.append({
                    "type": "tool_use",
                    "id": str(tc.get("id") or ""),
                    "name": str(fn.get("name") or ""),
                    "input": _parse_args(fn.get("arguments")),
                })
            raw.append({"role": "assistant", "content": blocks or ""})
        else:
            raw.append({"role": "user", "content": content if isinstance(content, list) else _text(content)})

    # 相邻同角色消息合并（Anthropic 要求 role 交替；多工具结果合并成一条 user）
    merged: list[dict] = []
    for msg in raw:
        if merged and merged[-1]["role"] == msg["role"]:
            merged[-1]["content"] = _blocks(merged[-1]["content"]) + _blocks(msg["content"])
        else:
            merged.append({"role": msg["role"], "content": msg["content"]})
    while merged and merged[0]["role"] != "user":
        merged.pop(0)
    return merged, "\n\n".join(system_parts)


# ── 请求构造 ───────────────────────────────────────────────────────
def build_request(backend: Any, profile: dict, messages: list, tools: Any, stream: bool
                  ) -> tuple[str, dict, dict]:
    """返回 (url, headers, body)。api_key 为空时不带凭据头（本地 Ollama/llama.cpp 常态）。"""
    backend = normalize_backend(backend)
    profile = profile if isinstance(profile, dict) else {}
    model = str(profile.get("model") or "")
    try:
        temperature = float(profile.get("temperature", 0.3))
    except (TypeError, ValueError):
        temperature = 0.3
    base = profile_base(profile)
    key = str(profile.get("api_key") or "").strip()

    if backend == BACKEND_ANTHROPIC:
        msgs, system = _anthropic_messages(messages)
        try:
            max_tokens = int(profile.get("max_tokens") or 0)
        except (TypeError, ValueError):
            max_tokens = 0
        body: dict[str, Any] = {
            "model": model,
            "max_tokens": max(1, max_tokens or 1024),
            "messages": msgs,
            "temperature": max(0.0, min(1.0, temperature)),
        }
        if system:
            body["system"] = system
        if tools:
            body["tools"] = tools_for_anthropic(tools)
        if stream:
            body["stream"] = True
        headers = {"Content-Type": "application/json",
                   "anthropic-version": "2023-06-01"}
        if key:
            headers["x-api-key"] = key
        return _messages_url(base), headers, body

    if backend == BACKEND_OPENAI_RESPONSES:
        items, instructions = _responses_input(messages)
        body = {
            "model": model,
            "input": items,
            "temperature": max(0.0, min(2.0, temperature)),
            "stream": bool(stream),
            "store": False,
        }
        if instructions:
            body["instructions"] = instructions
        try:
            mt = int(profile.get("max_tokens") or 0)
        except (TypeError, ValueError):
            mt = 0
        if mt:
            body["max_output_tokens"] = mt
        if tools:
            body["tools"] = tools_for_responses(tools)
            body["tool_choice"] = "auto"
        headers = {"Content-Type": "application/json"}
        if key:
            headers["Authorization"] = f"Bearer {key}"
        return _responses_url(base), headers, body

    # OpenAI Chat Completions 家族（openai_chat / ollama / llama_cpp）
    body = {
        "model": model,
        "messages": messages,
        "temperature": max(0.0, min(2.0, temperature)),
    }
    if tools:
        body["tools"] = tools
        body["tool_choice"] = "auto"
    if stream:
        body["stream"] = True
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    return _chat_completions_url(backend, base), headers, body


# ── 非流式响应解析 ─────────────────────────────────────────────────
def _chat_msg_from_response(data: Any) -> dict:
    if not isinstance(data, dict):
        raise RuntimeError("LLM 响应不是 JSON 对象")
    if isinstance(data.get("error"), (dict, str)):
        err = data.get("error")
        msg = err.get("message") if isinstance(err, dict) else str(err)
        raise RuntimeError(f"LLM 返回错误：{str(msg)[:300]}")
    ch = (data.get("choices") or [{}])[0]
    if not isinstance(ch, dict):
        ch = {}
    msg = ch.get("message") or {}
    if not isinstance(msg, dict):
        msg = {}
    out: dict[str, Any] = {"role": "assistant", "content": msg.get("content")}
    if msg.get("tool_calls"):
        out["tool_calls"] = msg["tool_calls"]
    return out


def _parse_responses_object(obj: Any) -> dict:
    if not isinstance(obj, dict):
        raise RuntimeError("Responses 响应不是 JSON 对象")
    if isinstance(obj.get("error"), (dict, str)):
        err = obj.get("error")
        msg = err.get("message") if isinstance(err, dict) else str(err)
        raise RuntimeError(f"Responses 返回错误：{str(msg)[:300]}")
    text_parts: list[str] = []
    calls: list[dict] = []
    for item in obj.get("output") or []:
        if not isinstance(item, dict):
            continue
        t = item.get("type")
        if t == "message":
            for c in item.get("content") or []:
                if not isinstance(c, dict):
                    continue
                if c.get("type") in ("output_text", "text") and c.get("text"):
                    text_parts.append(str(c["text"]))
                elif c.get("type") == "refusal" and c.get("refusal"):
                    text_parts.append(str(c["refusal"]))
        elif t == "function_call":
            calls.append({
                "id": str(item.get("call_id") or item.get("id") or ""),
                "type": "function",
                "function": {
                    "name": str(item.get("name") or ""),
                    "arguments": _json_args(item.get("arguments")),
                },
            })
    out: dict[str, Any] = {"role": "assistant",
                           "content": "".join(text_parts) or None}
    if calls:
        out["tool_calls"] = calls
    return out


def _parse_anthropic_object(obj: Any) -> dict:
    if not isinstance(obj, dict):
        raise RuntimeError("Anthropic 响应不是 JSON 对象")
    if obj.get("type") == "error" or isinstance(obj.get("error"), (dict, str)):
        err = obj.get("error")
        msg = err.get("message") if isinstance(err, dict) else str(err or obj.get("message") or "")
        raise RuntimeError(f"Anthropic 返回错误：{msg[:300]}")
    text_parts: list[str] = []
    calls: list[dict] = []
    for b in obj.get("content") or []:
        if not isinstance(b, dict):
            continue
        if b.get("type") == "text":
            text_parts.append(str(b.get("text") or ""))
        elif b.get("type") == "tool_use":
            calls.append({
                "id": str(b.get("id") or ""),
                "type": "function",
                "function": {
                    "name": str(b.get("name") or ""),
                    "arguments": _json_args(b.get("input")),
                },
            })
    out: dict[str, Any] = {"role": "assistant",
                           "content": "".join(text_parts) or None}
    if calls:
        out["tool_calls"] = calls
    return out


def parse_response(backend: Any, data: Any) -> dict:
    backend = normalize_backend(backend)
    if backend == BACKEND_ANTHROPIC:
        return _parse_anthropic_object(data)
    if backend == BACKEND_OPENAI_RESPONSES:
        if isinstance(data, dict) and isinstance(data.get("response"), dict):
            data = data["response"]
        return _parse_responses_object(data)
    return _chat_msg_from_response(data)


# ── 流式解析（SSE 的读取/UTF-8 增量解码仍在 agent.py，本层只吃 JSON 事件）──
def new_stream_state(backend: Any) -> dict:
    """流式解析状态。content 同步累积，finalize_stream 返回归一 assistant 消息。"""
    return {
        "backend": normalize_backend(backend),
        "content": "",
        "calls": {},          # openai_chat: index -> {id,name,arguments}
        "blocks": {},         # anthropic: index -> {type,id,name,args,text}
        "items": {},          # responses: item_id -> {call_id,name,args,id}
        "final": None,        # responses: response.completed 的完整 response
        "done": False,
    }


def feed_stream_event(state: dict, ev: Any) -> str:
    """处理一个已解析事件，返回新增正文（可能为 ""）；累积写在 state["content"]。"""
    if not isinstance(ev, dict):
        return ""
    backend = state["backend"]

    if backend == BACKEND_ANTHROPIC:
        typ = ev.get("type")
        if typ == "error":
            err = ev.get("error") or {}
            msg = err.get("message") if isinstance(err, dict) else str(err)
            raise RuntimeError(f"Anthropic 流错误：{msg[:300]}")
        if typ == "content_block_start":
            idx = int(ev.get("index") or 0)
            block = ev.get("content_block") or {}
            btype = block.get("type")
            if btype == "tool_use":
                state["blocks"][idx] = {
                    "type": "tool_use", "id": str(block.get("id") or ""),
                    "name": str(block.get("name") or ""), "args": "",
                }
            elif btype == "text":
                state["blocks"][idx] = {"type": "text", "text": str(block.get("text") or "")}
                if block.get("text"):
                    state["content"] += str(block["text"])
                    return str(block["text"])
        elif typ == "content_block_delta":
            idx = int(ev.get("index") or 0)
            delta = ev.get("delta") or {}
            dtype = delta.get("type")
            if dtype == "text_delta":
                text = str(delta.get("text") or "")
                if text:
                    state["content"] += text
                    return text
            elif dtype == "input_json_delta":
                slot = state["blocks"].get(idx)
                if slot is not None:
                    slot["args"] = slot.get("args", "") + str(delta.get("partial_json") or "")
        elif typ == "message_stop":
            state["done"] = True
        return ""

    if backend == BACKEND_OPENAI_RESPONSES:
        typ = str(ev.get("type") or "")
        if typ in ("error", "response.failed"):
            err = ev.get("error") or (ev.get("response") or {}).get("error") or {}
            msg = err.get("message") if isinstance(err, dict) else str(err)
            raise RuntimeError(f"Responses 流错误：{msg[:300]}")
        if typ == "response.output_text.delta":
            text = str(ev.get("delta") or "")
            if text:
                state["content"] += text
                return text
        elif typ == "response.output_item.added":
            item = ev.get("item") or {}
            if isinstance(item, dict) and item.get("type") == "function_call":
                iid = str(item.get("id") or item.get("call_id") or "")
                state["items"][iid] = {
                    "id": str(item.get("call_id") or item.get("id") or ""),
                    "item_id": iid,
                    "name": str(item.get("name") or ""),
                    "args": str(item.get("arguments") or ""),
                }
        elif typ == "response.function_call_arguments.delta":
            iid = str(ev.get("item_id") or "")
            slot = state["items"].get(iid)
            if slot is not None:
                slot["args"] = slot.get("args", "") + str(ev.get("delta") or "")
        elif typ == "response.output_item.done":
            item = ev.get("item") or {}
            if isinstance(item, dict) and item.get("type") == "function_call":
                iid = str(item.get("id") or item.get("call_id") or "")
                state["items"][iid] = {
                    "id": str(item.get("call_id") or item.get("id") or ""),
                    "item_id": iid,
                    "name": str(item.get("name") or ""),
                    "args": str(item.get("arguments") or "") or state["items"].get(iid, {}).get("args", ""),
                }
        elif typ == "response.completed":
            resp = ev.get("response")
            if isinstance(resp, dict):
                state["final"] = resp
            state["done"] = True
        return ""

    # OpenAI Chat Completions 家族
    # M3（2026-12-29 审计）：OpenAI 兼容后端会在 HTTP 200 的 SSE 流里发
    # `data: {"error": {...}}`（限流/过载/网关中途报错）；旧形只读
    # choices[].delta ⇒ 当正常 EOF 收束，错误传播与多档兜底链断裂。
    # 对齐 Anthropic / Responses 的显式 raise。
    _err = ev.get("error")
    ch = (ev.get("choices") or [{}])[0]
    if not isinstance(ch, dict):
        ch = {}
    if not isinstance(_err, (dict, str)):
        _err = ch.get("error")
    if isinstance(_err, (dict, str)) and _err:
        msg = _err.get("message") if isinstance(_err, dict) else str(_err)
        if msg is None and isinstance(_err, dict):
            msg = json.dumps(_err, ensure_ascii=False)
        raise RuntimeError(f"LLM 流错误：{str(msg)[:300]}")
    delta = ch.get("delta") or {}
    if not isinstance(delta, dict):
        delta = {}
    text = delta.get("content") or ""
    if text:
        state["content"] += text
    for tc in delta.get("tool_calls") or []:
        if not isinstance(tc, dict):
            continue
        idx = int(tc.get("index") or 0)
        slot = state["calls"].setdefault(idx, {
            "id": "", "type": "function",
            "function": {"name": "", "arguments": ""},
        })
        if tc.get("id"):
            slot["id"] = tc["id"]
        fn = tc.get("function") or {}
        if not isinstance(fn, dict):
            fn = {}
        if fn.get("name"):
            slot["function"]["name"] += fn["name"]
        if fn.get("arguments"):
            slot["function"]["arguments"] += fn["arguments"]
    return text if isinstance(text, str) else ""


def finalize_stream(state: dict) -> dict:
    backend = state["backend"]
    content = state.get("content") or ""
    if backend == BACKEND_ANTHROPIC:
        calls = []
        for idx in sorted(state.get("blocks") or {}):
            slot = state["blocks"][idx]
            if slot.get("type") != "tool_use":
                continue
            args = slot.get("args") or "{}"
            try:
                json.loads(args)
            except (TypeError, ValueError):
                args = "{}"
            calls.append({
                "id": slot.get("id") or f"toolu_{idx}",
                "type": "function",
                "function": {"name": slot.get("name") or "", "arguments": args},
            })
        msg: dict[str, Any] = {"role": "assistant", "content": content or None}
        if calls:
            msg["tool_calls"] = calls
        return msg

    if backend == BACKEND_OPENAI_RESPONSES:
        final = state.get("final")
        if isinstance(final, dict) and final.get("output"):
            msg = _parse_responses_object(final)
            # 流式正文以增量累积为准；final 只在无事前增量时兜底
            if content:
                msg["content"] = content
            return msg
        calls = []
        for key in sorted(state.get("items") or {}):
            slot = state["items"][key]
            calls.append({
                "id": slot.get("id") or key,
                "type": "function",
                "function": {"name": slot.get("name") or "",
                             "arguments": slot.get("args") or "{}"},
            })
        msg = {"role": "assistant", "content": content or None}
        if calls:
            msg["tool_calls"] = calls
        return msg

    calls = [state["calls"][k] for k in sorted(state.get("calls") or {})]
    msg = {"role": "assistant", "content": content or None}
    if calls:
        msg["tool_calls"] = calls
    return msg


# ── 连通性测试（Web「测试连接」）────────────────────────────────────
async def probe(profile: dict, timeout_s: float = 20.0) -> dict:
    """最小连通性测试：不带工具、不触发任何设备动作。失败抛异常。"""
    backend = normalize_backend((profile or {}).get("backend"))
    prof = dict(profile or {})
    prof["backend"] = backend
    if not prof.get("base_url"):
        prof["base_url"] = default_base_url(backend)
    messages = [
        {"role": "system", "content": "You are a connectivity test. Reply with OK."},
        {"role": "user", "content": "ping"},
    ]
    url, headers, body = build_request(backend, prof, messages, None, False)
    try:
        to = float(prof.get("timeout_s") or 0) or float(timeout_s)
    except (TypeError, ValueError):
        to = float(timeout_s)
    to = max(1.0, min(to, 60.0))
    t0 = time.monotonic()
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=to, connect=8)) as sess:
        async with sess.post(url, json=body, headers=headers) as r:
            raw = await r.content.read(_LLM_PROBE_MAX_BYTES + 1)
            if len(raw) > _LLM_PROBE_MAX_BYTES:
                raise RuntimeError("响应过大（上限 1MiB）")
            text = raw.decode("utf-8", "replace")
            if r.status != 200:
                raise RuntimeError(f"HTTP {r.status}: {text[:200]}")
            try:
                data = json.loads(text)
            except (TypeError, ValueError):
                raise RuntimeError("响应不是 JSON")
    msg = parse_response(backend, data)
    reply = str(msg.get("content") or "").strip()
    return {"reply": reply[:200], "latency_ms": int((time.monotonic() - t0) * 1000),
            "backend": backend}


def probe_timeout_for(profile: dict) -> float:
    try:
        v = float((profile or {}).get("timeout_s") or 0)
    except (TypeError, ValueError):
        v = 0.0
    return v if v > 0 else 20.0
