# -*- coding: utf-8 -*-
"""v1.7.9 后端适配层接线 + ICL 少样本回归（只用内存桩，不发网络请求）。

覆盖：
  - 旧单套 openai_chat 请求路径（fake settings 只有 get()）
  - llama.cpp 默认 Base URL 与官方 /v1/chat/completions 路径
  - OpenAI Responses 请求体/响应归一
  - Anthropic Messages 请求体/响应归一
  - 新协议流式事件（Anthropic、Responses）
  - ICL 默认附带 / 关闭省略 / 自定义示例排在内置之后 / 真实进入 system 消息
  - 方案级 timeout_s 透传到 HTTP 调用
  - 真 Settings 下 active profile 切换与扁平字段兼容
"""
import asyncio
import json

from core.agent import (
    Agent,
    ICL_BUILTIN_EXAMPLES,
    ICL_BUILTIN_TEXT,
    SYSTEM_PROMPT,
    TOOLS,
    _ROUND_END,
)
from core.llm_backends import parse_response
from core.settings import Settings


class _FakeSettings:
    """老测试形态：只有 get()，没有 llm_profile()/data。"""

    def __init__(self, d=None):
        self.d = {
            "llm.enabled": True,
            "llm.backend": "openai_chat",
            "llm.base_url": "http://x/v1",
            "llm.model": "m",
            "llm.temperature": 0.3,
            "llm.stream": True,
        }
        self.d.update(d or {})

    def get(self, key, default=None):
        return self.d.get(key, default)


class _Stream:
    def __init__(self, chunks):
        self.chunks = chunks

    async def read(self, n):
        return self.chunks.pop(0) if self.chunks else b""


class _Resp:
    def __init__(self, payload=None, chunks=None, ctype="application/json",
                 status=200, text=""):
        self.payload = payload
        self.chunks = list(chunks or [])
        self.headers = {"Content-Type": ctype}
        self.status = status
        self._text = text

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    @property
    def content(self):
        # 每次取新包装，但共享同一份底层列表（同 test_experience_batch 形态）。
        return _Stream(self.chunks)

    async def json(self):
        if self.payload is None:
            raise AssertionError("测试桩未配置 JSON 响应")
        return self.payload

    async def text(self):
        return self._text


class _Sess:
    def __init__(self, resp):
        self.resp = resp
        self.calls = []
        self.closed = False

    def post(self, url, **kw):
        self.calls.append((url, kw))
        return self.resp


def _install_session(agent, resp):
    sess = _Sess(resp)

    async def _sess():
        return sess

    agent._sess = _sess
    return sess


def _sse_ev(payload, event=None):
    prefix = f"event: {event}\n" if event else ""
    return (prefix + "data: " + json.dumps(payload, ensure_ascii=False) + "\n\n").encode("utf-8")


def _run_one_round(agent, messages, tools=True):
    async def scenario():
        q = asyncio.Queue()
        msg, streamed = await agent._one_round(messages, tools, q)
        assert q.get_nowait() is _ROUND_END
        return msg, streamed
    return asyncio.run(scenario())


# ── 1. 旧单套 openai_chat 路径 ────────────────────────────────────
def test_legacy_openai_chat_request_and_raw_response_preserved():
    st = _FakeSettings({
        "llm.base_url": "https://api.example.com/v1/",
        "llm.model": "legacy-model",
        "llm.temperature": 0.2,
        "llm.api_key": "sk-test",
    })
    a = Agent(st, None, None)
    payload = {"choices": [{"message": {"role": "assistant", "content": "整包答案"}}]}
    sess = _install_session(a, _Resp(payload=payload))
    msgs = [{"role": "user", "content": "你好"}]

    raw = asyncio.run(a._chat(msgs, tools=True))

    assert raw == payload                         # _chat 仍返回原始 JSON（旧接口）
    assert len(sess.calls) == 1
    url, kw = sess.calls[0]
    assert url == "https://api.example.com/v1/chat/completions"
    body = kw["json"]
    assert body["model"] == "legacy-model"
    assert body["messages"] == msgs
    assert abs(body["temperature"] - 0.2) < 1e-9
    assert body["tools"] == TOOLS and body["tool_choice"] == "auto"
    assert "stream" not in body
    assert kw["headers"] == {"Content-Type": "application/json",
                             "Authorization": "Bearer sk-test"}
    assert "timeout" not in kw                    # timeout_s=0 沿用会话 45s 默认
    assert a._assistant_message("openai_chat", raw)["content"] == "整包答案"


def test_legacy_openai_chat_enabled_still_requires_base_url():
    st = _FakeSettings({"llm.base_url": ""})
    assert Agent(st, None, None).enabled is False


# ── 2. llama.cpp 默认地址与官方路径 ───────────────────────────────
def test_llama_cpp_default_base_url_and_official_chat_path():
    st = _FakeSettings({"llm.backend": "llama_cpp", "llm.base_url": ""})
    a = Agent(st, None, None)

    assert a.enabled is True                      # 非 openai_chat 有内置默认地址
    url, body, headers = a._req([{"role": "user", "content": "hi"}], False, False)
    assert url == "http://127.0.0.1:8080/v1/chat/completions"
    assert headers == {"Content-Type": "application/json"}
    assert "stream" not in body and "tools" not in body

    st2 = _FakeSettings({"llm.backend": "llama_cpp",
                         "llm.base_url": "http://192.168.1.9:8080"})
    url2, _, _ = Agent(st2, None, None)._req([], False, False)
    assert url2 == "http://192.168.1.9:8080/v1/chat/completions"


# ── 3. OpenAI Responses ──────────────────────────────────────────
def test_openai_responses_request_shape_and_response_parse():
    st = _FakeSettings({
        "llm.backend": "openai_responses",
        "llm.base_url": "",
        "llm.api_key": "sk-r",
        "llm.model": "gpt-4.1-mini",
        "llm.max_tokens": 256,
        "llm.temperature": 0.4,
        "llm.stream": False,
    })
    a = Agent(st, None, None)
    assert a.enabled is True
    msgs = [
        {"role": "system", "content": "系统规则"},
        {"role": "user", "content": "打开客厅射灯"},
    ]
    url, body, headers = a._req(msgs, True, True)

    assert url == "https://api.openai.com/v1/responses"
    assert headers["Authorization"] == "Bearer sk-r"
    assert body["model"] == "gpt-4.1-mini"
    assert body["instructions"] == "系统规则"
    assert body["input"] == [{"role": "user", "content": "打开客厅射灯"}]
    assert "messages" not in body
    assert body["stream"] is True and body["store"] is False
    assert body["max_output_tokens"] == 256
    assert abs(body["temperature"] - 0.4) < 1e-9
    assert body["tool_choice"] == "auto"
    fn0 = TOOLS[0]["function"]
    assert body["tools"][0] == {
        "type": "function", "name": fn0["name"],
        "description": fn0["description"], "parameters": fn0["parameters"],
    }

    raw = {
        "output": [
            {"type": "message",
             "content": [{"type": "output_text", "text": "已打开客厅射灯。"}]},
            {"type": "function_call", "call_id": "call_1",
             "name": "TurnDeviceOn", "arguments": '{"target": []}'},
        ]
    }
    msg = parse_response("openai_responses", raw)
    assert msg["content"] == "已打开客厅射灯。"
    tc = msg["tool_calls"][0]
    assert tc["id"] == "call_1" and tc["type"] == "function"
    assert tc["function"]["name"] == "TurnDeviceOn"
    assert json.loads(tc["function"]["arguments"]) == {"target": []}

    # 走 Agent 的非流式单轮：_chat 返回原始 Responses JSON → 归一 assistant 消息。
    async def fake_chat(messages, tools):
        return raw

    a._chat = fake_chat
    out, streamed = _run_one_round(a, msgs)
    assert streamed is False
    assert out["content"] == "已打开客厅射灯。"
    assert out["tool_calls"][0]["function"]["name"] == "TurnDeviceOn"


# ── 4. Anthropic Messages ────────────────────────────────────────
def test_anthropic_messages_request_shape_and_response_parse():
    st = _FakeSettings({
        "llm.backend": "anthropic",
        "llm.base_url": "",
        "llm.api_key": "ak-test",
        "llm.model": "claude-sonnet-4-5",
        "llm.max_tokens": 512,
        "llm.temperature": 0.6,
    })
    a = Agent(st, None, None)
    assert a.enabled is True
    msgs = [
        {"role": "system", "content": "系统规则"},
        {"role": "user", "content": "打开客厅射灯"},
    ]
    url, body, headers = a._req(msgs, True, False)

    assert url == "https://api.anthropic.com/v1/messages"
    assert headers == {"Content-Type": "application/json",
                       "anthropic-version": "2023-06-01",
                       "x-api-key": "ak-test"}
    assert body["model"] == "claude-sonnet-4-5"
    assert body["system"] == "系统规则"
    assert body["messages"] == [{"role": "user", "content": "打开客厅射灯"}]
    assert body["max_tokens"] == 512
    assert abs(body["temperature"] - 0.6) < 1e-9
    assert "stream" not in body
    fn0 = TOOLS[0]["function"]
    assert body["tools"][0] == {
        "name": fn0["name"], "description": fn0["description"],
        "input_schema": fn0["parameters"],
    }

    raw = {
        "id": "msg_1", "type": "message", "role": "assistant",
        "content": [
            {"type": "text", "text": "好的。"},
            {"type": "tool_use", "id": "toolu_1", "name": "TurnDeviceOn",
             "input": {"target": []}},
        ],
    }
    msg = a._assistant_message("anthropic", raw)
    assert msg["content"] == "好的。"
    tc = msg["tool_calls"][0]
    assert tc["id"] == "toolu_1"
    assert tc["function"]["name"] == "TurnDeviceOn"
    assert json.loads(tc["function"]["arguments"]) == {"target": []}


# ── 5. 新协议流式解析 ─────────────────────────────────────────────
def test_anthropic_stream_emits_sentences_and_assembles_tool_use():
    st = _FakeSettings({
        "llm.backend": "anthropic",
        "llm.base_url": "",
        "llm.api_key": "ak-test",
        "llm.model": "claude-sonnet-4-5",
    })
    a = Agent(st, None, None)
    chunks = [
        b": keep-alive\n\n",
        _sse_ev({"type": "message_start", "message": {}}, "message_start"),
        _sse_ev({"type": "content_block_start", "index": 0,
                 "content_block": {"type": "text", "text": ""}}, "content_block_start"),
        _sse_ev({"type": "content_block_delta", "index": 0,
                 "delta": {"type": "text_delta", "text": "第一句。"}},
                "content_block_delta"),
        _sse_ev({"type": "content_block_delta", "index": 0,
                 "delta": {"type": "text_delta", "text": "第二句。"}},
                "content_block_delta"),
        _sse_ev({"type": "content_block_stop", "index": 0}, "content_block_stop"),
        _sse_ev({"type": "content_block_start", "index": 1,
                 "content_block": {"type": "tool_use", "id": "toolu_1",
                                   "name": "TurnDeviceOn", "input": {}}},
                "content_block_start"),
        _sse_ev({"type": "content_block_delta", "index": 1,
                 "delta": {"type": "input_json_delta",
                           "partial_json": '{"target":'}}, "content_block_delta"),
        _sse_ev({"type": "content_block_delta", "index": 1,
                 "delta": {"type": "input_json_delta",
                           "partial_json": "[]}"}}, "content_block_delta"),
        _sse_ev({"type": "content_block_stop", "index": 1}, "content_block_stop"),
        _sse_ev({"type": "message_stop"}, "message_stop"),
    ]
    sess = _install_session(a, _Resp(chunks=chunks, ctype="text/event-stream"))
    got = []

    async def emit(s):
        got.append(s)

    msg = asyncio.run(a._chat_stream([{"role": "user", "content": "打开客厅射灯"}],
                                     True, emit))

    assert got == ["第一句。", "第二句。"]
    assert msg["content"] == "第一句。第二句。"
    tc = msg["tool_calls"][0]
    assert tc["id"] == "toolu_1"
    assert tc["function"]["name"] == "TurnDeviceOn"
    assert json.loads(tc["function"]["arguments"]) == {"target": []}
    url, kw = sess.calls[0]
    assert url == "https://api.anthropic.com/v1/messages"
    assert kw["json"]["stream"] is True
    assert all(m.get("role") != "system" for m in kw["json"]["messages"])


def test_responses_stream_deltas_completed_and_tool_call():
    st = _FakeSettings({
        "llm.backend": "openai_responses",
        "llm.base_url": "",
        "llm.api_key": "sk-r",
        "llm.model": "gpt-4.1-mini",
    })
    a = Agent(st, None, None)
    final_response = {
        "output": [
            {"type": "message",
             "content": [{"type": "output_text", "text": "第一句。第二句。"}]},
            {"type": "function_call", "id": "fc_1", "call_id": "call_1",
             "name": "TurnDeviceOn", "arguments": '{"target": []}'},
        ]
    }
    chunks = [
        _sse_ev({"type": "response.created", "response": {}}, "response.created"),
        _sse_ev({"type": "response.output_text.delta", "delta": "第一句。"},
                "response.output_text.delta"),
        _sse_ev({"type": "response.output_text.delta", "delta": "第二句。"},
                "response.output_text.delta"),
        _sse_ev({"type": "response.output_item.added",
                 "item": {"type": "function_call", "id": "fc_1",
                          "call_id": "call_1", "name": "TurnDeviceOn",
                          "arguments": ""}}, "response.output_item.added"),
        _sse_ev({"type": "response.function_call_arguments.delta",
                 "item_id": "fc_1", "delta": '{"target": []}'},
                "response.function_call_arguments.delta"),
        _sse_ev({"type": "response.output_item.done",
                 "item": {"type": "function_call", "id": "fc_1",
                          "call_id": "call_1", "name": "TurnDeviceOn",
                          "arguments": '{"target": []}'}}, "response.output_item.done"),
        _sse_ev({"type": "response.completed", "response": final_response},
                "response.completed"),
    ]
    _install_session(a, _Resp(chunks=chunks, ctype="text/event-stream"))
    got = []

    async def emit(s):
        got.append(s)

    msg = asyncio.run(a._chat_stream([{"role": "user", "content": "打开客厅射灯"}],
                                     True, emit))

    assert got == ["第一句。", "第二句。"]
    assert msg["content"] == "第一句。第二句。"
    tc = msg["tool_calls"][0]
    assert tc["id"] == "call_1"
    assert tc["function"]["name"] == "TurnDeviceOn"
    assert json.loads(tc["function"]["arguments"]) == {"target": []}


# ── 6. ICL ────────────────────────────────────────────────────────
def test_icl_prompt_included_by_default_with_custom_after_builtin():
    custom = "用户：关掉书房台灯\n助手调用 TurnDeviceOff：{\"target\":[]}"
    st = _FakeSettings({"llm.icl_examples": custom})
    prompt = Agent(st, None, None)._system_prompt()

    # admin UI 只读导出：list[dict]，每项固定 {user, expected}。
    assert isinstance(ICL_BUILTIN_EXAMPLES, list) and ICL_BUILTIN_EXAMPLES
    for ex in ICL_BUILTIN_EXAMPLES:
        assert isinstance(ex, dict) and set(ex) == {"user", "expected"}
        assert ex["user"] and ex["expected"]
    builtin = ICL_BUILTIN_TEXT
    assert SYSTEM_PROMPT in prompt
    assert builtin in prompt
    assert "少样本示例" in prompt and "白名单" in prompt
    for tool_name in ("TurnDeviceOn", "TurnDeviceOff",
                      "HassCreateVoiceScene", "HassCreateAutomation"):
        assert tool_name in builtin
    assert '"exclude":' not in builtin                # schema 无 exclude 字段
    assert "http://" not in builtin and "https://" not in builtin
    assert "api_key" not in builtin and "sk-" not in builtin
    assert prompt.index(builtin) < prompt.index(custom)
    assert prompt.index("【用户自定义示例") < prompt.index(custom)


def test_icl_disabled_omits_builtin_and_custom_examples():
    st = _FakeSettings({"llm.icl_enabled": False,
                        "llm.icl_examples": "自定义示例ABC"})
    prompt = Agent(st, None, None)._system_prompt()
    assert prompt == SYSTEM_PROMPT
    assert "ICL" not in prompt and "自定义示例ABC" not in prompt


def test_icl_enters_real_system_message_only_when_enabled():
    for enabled in (True, False):
        st = _FakeSettings({
            "llm.stream": False,
            "llm.icl_enabled": enabled,
            "llm.icl_examples": "自定义示例XYZ",
        })
        a = Agent(st, None, None)
        captured = {}

        async def fake_chat(messages, tools):
            captured["messages"] = messages
            return {"choices": [{"message": {"role": "assistant", "content": "好的。"}}]}

        async def brief():
            return "客厅射灯[light]@客厅=off"

        a._chat = fake_chat
        a._device_brief = brief
        out = asyncio.run(_collect_answer(a, "打开客厅射灯"))
        assert out == ["好的。"]
        system = captured["messages"][0]["content"]
        assert system.startswith(SYSTEM_PROMPT)
        assert system.endswith("客厅射灯[light]@客厅=off")
        if enabled:
            assert ICL_BUILTIN_TEXT in system
            assert "自定义示例XYZ" in system
        else:
            assert "ICL" not in system and "自定义示例XYZ" not in system


async def _collect_answer(agent, text):
    return [s async for s in agent.answer(text, [])]


# ── 7. 方案级 timeout_s ───────────────────────────────────────────
def test_profile_timeout_s_applied_to_http_call():
    st = _FakeSettings({"llm.timeout_s": 17})
    a = Agent(st, None, None)
    sess = _install_session(a, _Resp(payload={"choices": [{"message": {"content": "ok"}}]}))

    asyncio.run(a._chat([{"role": "user", "content": "hi"}], False))

    kw = sess.calls[0][1]
    assert kw["timeout"].total == 17
    assert kw["timeout"].connect == 8


# ── 8. 真 Settings：active profile 选择与扁平兼容 ─────────────────
def test_active_profile_selection_and_flat_llm_compat(tmp_path):
    p1 = {"id": "p1", "name": "云端", "backend": "openai_chat",
          "base_url": "https://a.example/v1", "api_key": "k1", "model": "m1",
          "temperature": 0.1, "stream": True, "timeout_s": 0, "max_tokens": 0}
    p2 = {"id": "p2", "name": "本地/Claude", "backend": "anthropic",
          "base_url": "", "api_key": "k2", "model": "m2",
          "temperature": 0.5, "stream": False, "timeout_s": 30, "max_tokens": 256}
    s = Settings(tmp_path / "settings.json")
    s.update({"llm": {"enabled": True, "profiles": [p1, p2], "active": "p2"}})
    a = Agent(s, None, None)

    prof = a._llm_profile()
    assert prof["id"] == "p2" and prof == s.llm_profile()
    assert a.enabled is True
    url, body, headers = a._req([{"role": "user", "content": "hi"}], False, False)
    assert url == "https://api.anthropic.com/v1/messages"
    assert body["model"] == "m2" and body["max_tokens"] == 256
    assert headers["x-api-key"] == "k2"
    assert a._http_timeout().total == 30

    # 切换 active：只改 active 字段，不动已保存的 profiles。
    s.update({"llm": {"active": "p1"}})
    prof = a._llm_profile()
    assert prof["id"] == "p1" and prof == s.llm_profile()
    url, body, headers = a._req([{"role": "user", "content": "hi"}], False, False)
    assert url == "https://a.example/v1/chat/completions"
    assert body["model"] == "m1"
    assert headers["Authorization"] == "Bearer k1"
    assert a._http_timeout() is None

    # 旧客户端只写扁平 llm.model → 同步进 active 方案并生效。
    s.update({"llm": {"model": "m1-flat"}})
    assert s.get("llm.model") == "m1-flat"
    assert s.llm_profile()["model"] == "m1-flat"
    assert a._llm_profile()["model"] == "m1-flat"


# ── 9. 回退链：配置顺序 + 请求失败自动换下一套 ──────────────────────
def _chain_prof(pid, host, **kw):
    out = {"id": pid, "name": pid, "backend": "openai_chat",
           "base_url": f"https://{host}/v1", "api_key": "k-" + pid,
           "model": "model-" + pid, "temperature": 0.3, "stream": False,
           "timeout_s": 0, "max_tokens": 0}
    out.update(kw)
    return out


def _chain_settings(tmp_path, profiles, chain=None):
    s = Settings(tmp_path / "settings.json")
    llm = {"enabled": True, "profiles": profiles}
    if chain is not None:
        llm["chain"] = chain
    s.update({"llm": llm})
    return s


def _no_brief(agent):
    async def _brief():
        return ""
    agent._device_brief = _brief


def test_chain_order_legacy_active_switch_and_flat_mirror(tmp_path):
    p1, p2, p3 = (_chain_prof("p1", "a"), _chain_prof("p2", "b"),
                  _chain_prof("p3", "c"))
    s = Settings(tmp_path / "settings.json")
    s.update({"llm": {"enabled": True, "profiles": [p1, p2, p3],
                      "active": "p2"}})
    # 旧配置只有 active：只把 active 上链，其余档案保存但不自动启用。
    assert s.get("llm.chain") == ["p2"]
    assert s.get("llm.active") == "p2"
    assert [p["id"] for p in s.llm_chain()] == ["p2"]
    got = s.llm_chain()
    got[0]["name"] = "改副本"
    assert s.llm_chain()[0]["name"] == "p2"        # 返回副本，不是内部引用

    s.update({"llm": {"chain": ["p3", "p2"]}})
    assert s.get("llm.chain") == ["p3", "p2"]
    assert s.get("llm.active") == "p3"
    assert s.get("llm.model") == "model-p3"        # 扁平字段镜像链首

    # 旧客户端只写 active（无 chain）：该方案上到链首，既有顺位依次后移。
    s.update({"llm": {"active": "p1"}})
    assert s.get("llm.chain") == ["p1", "p3", "p2"]
    assert [p["id"] for p in s.llm_chain()] == ["p1", "p3", "p2"]
    assert s.get("llm.model") == "model-p1"

    # 显式移出链首：active 跟随新链首；p1 档案仍在，只是不再被尝试。
    s.update({"llm": {"chain": ["p3"]}})
    assert s.get("llm.active") == "p3"
    assert all(p["id"] != "p1" for p in s.llm_chain())
    assert any(p["id"] == "p1" for p in s.get("llm.profiles"))
    s.update({"llm": {"model": "m3-flat"}})
    assert s.llm_profile()["id"] == "p3"
    assert s.llm_profile()["model"] == "m3-flat"

    # 无效链 id 被过滤；过滤后为空则回落到给定 active（不凭空猜第一套档案）。
    s.update({"llm": {"chain": ["ghost"], "active": "p1"}})
    assert s.get("llm.chain") == ["p1"]
    assert s.get("llm.active") == "p1"


def test_enabled_when_only_backup_in_chain_is_usable(tmp_path):
    bad = _chain_prof("bad", "", base_url="")
    good = _chain_prof("good", "good")
    s = _chain_settings(tmp_path, [bad, good], ["bad", "good"])
    assert Agent(s, None, None).enabled is True
    # 把唯一可用档案移出链后，保存仍在但兜底不可用 → enabled 必须为假。
    s.update({"llm": {"chain": ["bad"]}})
    assert Agent(s, None, None).enabled is False


class _SeqSess:
    """按调用顺序返回不同响应，并记录 URL/参数。"""
    def __init__(self, responses):
        self._responses = list(responses)
        self.calls = []
        self.closed = False

    def post(self, url, **kw):
        self.calls.append((url, kw))
        return self._responses.pop(0)


def test_answer_falls_back_to_next_profile_on_http_error(tmp_path):
    profiles = [
        _chain_prof("unused", "unused"),
        _chain_prof("backup", "backup", timeout_s=30),
        _chain_prof("primary", "primary", timeout_s=5),
    ]
    s = _chain_settings(tmp_path, profiles, ["primary", "backup"])
    a = Agent(s, None, None)
    _no_brief(a)
    sess = _SeqSess([
        _Resp(status=503, text="primary down"),
        _Resp(payload={"choices": [{"message": {
            "role": "assistant", "content": "备用回答。"}}]}),
    ])

    async def _sess():
        return sess
    a._sess = _sess
    out = asyncio.run(_collect_answer(a, "你好"))

    assert out == ["备用回答。"]
    # 链上未加入的 unused 不得被尝试；首套 503 后只换到第二顺位。
    assert [c[0] for c in sess.calls] == [
        "https://primary/v1/chat/completions",
        "https://backup/v1/chat/completions",
    ]
    assert sess.calls[0][1]["json"]["model"] == "model-primary"
    assert sess.calls[1][1]["json"]["model"] == "model-backup"
    # 超时也按当前正在尝试的那套方案取，而不是永远用链首的。
    assert sess.calls[0][1]["timeout"].total == 5
    assert sess.calls[1][1]["timeout"].total == 30


def test_answer_stream_falls_back_when_failure_is_before_any_output(tmp_path):
    profiles = [_chain_prof("p1", "a", stream=True),
                _chain_prof("p2", "b", stream=True)]
    s = _chain_settings(tmp_path, profiles, ["p1", "p2"])
    a = Agent(s, None, None)
    _no_brief(a)
    seen = []

    async def fake_stream(messages, tools, emit):
        pid = a._current_profile()["id"]
        seen.append(pid)
        if pid == "p1":
            raise RuntimeError("stream failed before first byte")
        await emit("备用流式回答。")
        return {"role": "assistant", "content": "备用流式回答。"}

    a._chat_stream = fake_stream
    out = asyncio.run(_collect_answer(a, "你好"))
    assert out == ["备用流式回答。"]
    assert seen == ["p1", "p2"]


def test_stream_unsupported_latch_is_per_profile(tmp_path):
    profiles = [_chain_prof("p1", "a", stream=True),
                _chain_prof("p2", "b", stream=True)]
    s = _chain_settings(tmp_path, profiles, ["p1", "p2"])
    a = Agent(s, None, None)
    _no_brief(a)
    sess = _SeqSess([
        # _chat_stream 看到非 SSE 的 JSON → StreamUnsupported → 本方案改整包。
        _Resp(chunks=[b'{"choices":[]}'], ctype="application/json"),
        _Resp(payload={"choices": [{"message": {
            "role": "assistant", "content": "p1整包。"}}]}),
    ])

    async def _sess():
        return sess
    a._sess = _sess
    assert asyncio.run(_collect_answer(a, "你好")) == ["p1整包。"]
    assert a._no_stream is True
    assert a._no_stream_profiles == {"p1"}

    # 切到 p2：p1 的「不支持流式」不得株连 p2，仍走 SSE。
    s.update({"llm": {"chain": ["p2"]}})
    sess2 = _SeqSess([_Resp(chunks=[
        _sse_ev({"choices": [{"delta": {"content": "p2流式。"}}]}),
        b"data: [DONE]\n\n",
    ], ctype="text/event-stream")])

    async def _sess2():
        return sess2
    a._sess = _sess2
    assert asyncio.run(_collect_answer(a, "你好")) == ["p2流式。"]
    assert len(sess2.calls) == 1


def test_answer_does_not_switch_after_partial_stream_was_emitted(tmp_path):
    profiles = [_chain_prof("p1", "a", stream=True),
                _chain_prof("p2", "b", stream=True)]
    s = _chain_settings(tmp_path, profiles, ["p1", "p2"])
    a = Agent(s, None, None)
    _no_brief(a)
    seen = []
    out = []

    async def mid_stream(messages, tools, emit):
        seen.append(a._current_profile()["id"])
        await emit("半句。")
        raise RuntimeError("failed after partial output")

    a._chat_stream = mid_stream

    async def scenario():
        try:
            async for sentence in a.answer("你好", []):
                out.append(sentence)
        except RuntimeError:
            return True
        return False

    assert asyncio.run(scenario()) is True
    assert out == ["半句。"]
    assert seen == ["p1"]              # 不换 p2 重答，避免把两家的半截话拼一起


def test_answer_fallback_on_later_tool_round_uses_backup(tmp_path):
    profiles = [_chain_prof("p1", "a"), _chain_prof("p2", "b")]
    s = _chain_settings(tmp_path, profiles, ["p1", "p2"])
    a = Agent(s, None, None)
    _no_brief(a)
    calls, tools_called = [], []

    async def fake_chat(messages, tools):
        pid = a._current_profile()["id"]
        calls.append(pid)
        has_tool_result = any(m.get("role") == "tool" for m in messages)
        if pid == "p1" and not has_tool_result:
            return {"choices": [{"message": {
                "role": "assistant", "content": None,
                "tool_calls": [{"id": "call1", "type": "function",
                                "function": {"name": "TurnDeviceOn",
                                             "arguments": "{}"}}]}}]}
        if pid == "p1":
            raise RuntimeError("primary died on the round after the tool")
        return {"choices": [{"message": {
            "role": "assistant", "content": "备用收尾。"}}]}

    async def fake_tool(name, args, utterance=""):
        tools_called.append(name)
        return True, "执行成功"

    a._chat = fake_chat
    a._tool = fake_tool
    out = asyncio.run(_collect_answer(a, "打开客厅射灯"))
    assert out == ["备用收尾。"]
    # 第一轮主方案成功出工具调用；执行一次工具后第二轮主方案失败换备用，
    # 备用看得到工具回喂并收尾——不重复调用工具、不重复执行设备动作。
    assert calls == ["p1", "p1", "p2"]
    assert tools_called == ["TurnDeviceOn"]
