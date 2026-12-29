"""LLM 档（默认关闭；开启需用户在 Web UI 填 OpenAI 兼容端点）。

v4.1 定案：4C8G 无可用本地 LLM → llm.enabled 默认 False；云端填 base_url/api_key/model
（百炼/火山方舟[慧尖 SFT 模板]/LAN ollama 皆可）。工具面 = huijian_ai 14 意图 +
HA 内置快捷意图的 function-calling 表（与 custom_llm_api 的 15 tools 同构，schema 按
《语音集成源码盘点》§2 意图注册表逐条构造）。工具调用经 Executor 真实执行，
每轮把执行结果回喂模型；最多 max_tool_rounds 轮。
LLM 输出仅进 TTS/屏显文本，不再生成音频（协议 §1.4：LLM 通道禁 binary）。
"""
from __future__ import annotations

import asyncio
import codecs
import contextvars
import json
import logging
import re
from typing import AsyncIterator, Optional

import aiohttp

from . import const
from . import capability
from .llm_backends import (
    build_request,
    feed_stream_event,
    finalize_stream,
    new_stream_state,
    normalize_backend,
    parse_response,
    profile_base,
)

from .nlu.schema import ADDRESSABLE_ATTRIBUTES

logger = logging.getLogger("huijian.agent")

# 流式句读（P2-15）：与 _sentences 同一终止符集，增量切句用
_SENT_END = re.compile(r"[。！？；!?;\n]")
_ROUND_END = object()          # 单轮句子队列的收束哨兵
# 当前轮次实际使用的方案。answer() 在每次尝试前写入（ContextVar，不落实例
# 属性，避免并发会话串方案）；直接调用 _chat/_one_round 的旧测试没有设置时
# 自然退回 settings.llm_profile()。
_CURRENT_LLM_PROFILE: contextvars.ContextVar = contextvars.ContextVar(
    "huijian_llm_profile", default=None)

_TARGET_SCHEMA = {
    "type": "array",
    "description": "目标列表，每项 {area: 区域名, devices: [{name: 设备名(不带区域), domains: [light/cover/climate/fan/...]}]}；全屋则该项省略 devices",
    "items": {"type": "object", "properties": {
        "area": {"type": "string"},
        "devices": {"type": "array", "items": {"type": "object", "properties": {
            "name": {"type": "string"}, "domains": {"type": "array", "items": {"type": "string"}}}}}}},
}

TOOLS: list[dict] = [
    {"type": "function", "function": {
        "name": "TurnDeviceOn", "description": "打开设备", "parameters": {
            "type": "object", "properties": {"target": _TARGET_SCHEMA}, "required": ["target"]}}},
    {"type": "function", "function": {
        "name": "TurnDeviceOff", "description": "关闭设备（锁域例外：关闭门锁=解锁属风险操作，会被执行闸拒绝，此类请引导用户直接说解锁指令走本地确认）", "parameters": {
            "type": "object", "properties": {"target": _TARGET_SCHEMA}, "required": ["target"]}}},
    {"type": "function", "function": {
        # v1.0.42 家电族：暂停运行中的设备（扫地机器人/电视音响/窗帘停走）。
        "name": "PauseDevice", "description": "暂停正在运行的设备：扫地机器人暂停清扫、电视/音箱暂停播放、窗帘停止移动",
        "parameters": {
            "type": "object", "properties": {"target": _TARGET_SCHEMA}, "required": ["target"]}}},
    {"type": "function", "function": {
        "name": "ControlWindow",
        "description": ("控制窗户：action=open 开 / close 关 / pause 暂停 / a 内倒；"
                        "「开窗器/开合器/推窗器」就是窗户设备（button 域），一律用本工具，"
                        "绝不用 TurnDeviceOn/Off、绝不给 domains=cover；"
                        "开窗器参数设定用 speed/strength(0-100，网关 v1.4.3+ 滑动条)，"
                        "如「平开窗速度设为30%」→ speed=30（不带 action）"),
        "parameters": {"type": "object", "properties": {
            "action": {"type": "string", "enum": ["open", "close", "pause", "a"]},
            "speed": {"type": "integer", "description": "开窗速度 0-100"},
            "strength": {"type": "integer", "description": "开窗力度 0-100"},
            "target": _TARGET_SCHEMA}, "required": ["target"]}}},
    {"type": "function", "function": {
        "name": "AdjustDeviceAttribute", "description": "调节设备属性", "parameters": {
            "type": "object", "properties": {
                # v1.1.1 #2：枚举必须=集成 register_adjustment 的注册名。旧表里
                # colour_temperature 是**注册表外死字段**（light 色温注册名
                # temperature），LLM 照表发即 unsupported；补 color（RGB 色值）。
                # v1.1.3：枚举由契约单点生成，不再手抄（历史上这里躺过一个注册表
                # 不存在的 colour_temperature，LLM 照表发即 unsupported）。
                "attribute": {"type": "string", "enum": list(ADDRESSABLE_ATTRIBUTES)},
                "delta": {"type": "string", "description": "绝对值 '50' / 相对 '+10','-20' / max / min"},
                "target": _TARGET_SCHEMA}, "required": ["attribute", "delta"]}}},
    {"type": "function", "function": {
        "name": "SetDeviceMode", "description": "设置设备模式", "parameters": {
            "type": "object", "properties": {
                "mode": {"type": "string"}, "target": _TARGET_SCHEMA}, "required": ["mode"]}}},
    {"type": "function", "function": {
        "name": "huijianGetLiveContext", "description": "查询所有设备实时状态（回答状态类问题的第一工具）",
        "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {
        "name": "HassTriggerVoiceScene", "description": "触发已创建的语音场景", "parameters": {
            "type": "object", "properties": {"trigger_phrase": {"type": "string"}}, "required": ["trigger_phrase"]}}},
    {"type": "function", "function": {
        "name": "HassCreateVoiceScene", "description": (
            "创建语音场景（「当我说X就Y」句式）。actions 每项固定 {intent, params}，"
            "intent ∈ TurnDeviceOn/TurnDeviceOff/ControlWindow/AdjustDeviceAttribute/"
            "SetDeviceMode，params 与该意图直接下令的槽位一致。"
            "一句话涉及多个设备时，actions 数组一个动作一项（窗户→ControlWindow+button，"
            "窗帘→TurnDeviceOn/Off+cover），不要把多种设备塞进同一个 action"), "parameters": {
            "type": "object", "properties": {
                "trigger_phrase": {"type": "string"},
                "actions": {"type": "array", "items": {"type": "object"},
                            "description": "每动作 {intent, params}，多设备=多项"}},
            "required": ["trigger_phrase", "actions"]}}},
    {"type": "function", "function": {
        "name": "HassDeleteVoiceScene", "description": "删除语音场景", "parameters": {
            "type": "object", "properties": {"trigger_phrase": {"type": "string"}}, "required": ["trigger_phrase"]}}},
    {"type": "function", "function": {
        "name": "HassListVoiceScenes", "description": "列出语音场景", "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {
        "name": "HassCreateAutomation", "description": (
            "创建语音自动化（「当[事件]就[动作]」事件型触发，区别于「当我说X」的语音场景）。"
            "传感器阈值 trigger={entity_id:客厅温度, above:28}（低于用 below）；"
            "人体状态 trigger={entity_id:书房人体, to:'on'或'off'}；"
            "每天定时 trigger={at:'07:30'}（24小时制 HH:MM）。"
            "actions 每项 {intent, params}，intent 同设备控制五类；"
            "一句话涉及多个设备时，每个设备动作在 actions 数组里单独占一项"), "parameters": {
            "type": "object", "properties": {
                "trigger": {"type": "object", "properties": {
                    "entity_id": {"type": "string"},
                    "above": {"type": "number"}, "below": {"type": "number"},
                    "to": {"type": "string"}, "at": {"type": "string"}}},
                "actions": {"type": "array", "items": {"type": "object"},
                            "description": "每动作 {intent, params}"}},
            "required": ["trigger", "actions"]}}},
    {"type": "function", "function": {
        "name": "HassListAutomations", "description": "列出语音自动化（返回 automation_id 供删除/修改）",
        "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {
        "name": "HassDeleteAutomation", "description": "删除语音自动化", "parameters": {
            "type": "object", "properties": {"automation_id": {"type": "string"}},
            "required": ["automation_id"]}}},
    {"type": "function", "function": {
        "name": "HassUpdateAutomation", "description": "修改语音自动化（trigger 或 actions 给其一）", "parameters": {
            "type": "object", "properties": {"automation_id": {"type": "string"},
                "trigger": {"type": "object"}, "actions": {"type": "array", "items": {"type": "object"}}},
            "required": ["automation_id"]}}},
]

# 场景/自动化写入类工具（本地级联已零 LLM 全覆盖，LLM 只是兜底，所以写权限
# 必须显式开关——默认口径见 settings.DEFAULTS：场景放行、自动化关）。
_SCENE_WRITE_TOOLS = frozenset({
    "HassCreateVoiceScene", "HassDeleteVoiceScene",
})
_AUTOMATION_WRITE_TOOLS = frozenset({
    "HassCreateAutomation", "HassUpdateAutomation", "HassDeleteAutomation",
})
# 带 actions 的写入类工具（删除类没有动作面，走同一条判断也只是空转）
_CHAIN_WRITE_TOOLS = _SCENE_WRITE_TOOLS | _AUTOMATION_WRITE_TOOLS


def _actions_target_lock(node) -> bool:
    """任意嵌套的 `actions` 里，是否有一条动作指向锁/安防目标。

    判据就是顶层那道 `args_target_lock`（中文名 ∪ 域闭包 ∪ entity_id 前缀），
    只是改为**递归遍历动作节点**——与 `custom_llm_api.scene_actions_hit_risk` 同族。
    刻意不复用它：那份在集成侧（HA 环境），这份在加载项 core（无 HA 依赖），
    两侧本来各有一套 `args_target_lock`（同纪律的受控重复，见 targets.py 头注）。
    永不抛：形制异常按 False（与顶层同口径，漏判由执行面/话术兜，绝不误拦正常句）。
    """
    from .nlu.targets import args_target_lock
    try:
        stack = [node]
        while stack:
            cur = stack.pop()
            if isinstance(cur, dict):
                for pk in ("params", "parameters"):
                    p = cur.get(pk)
                    if isinstance(p, dict) and args_target_lock(p):
                        return True
                stack.extend(v for v in cur.values()
                             if isinstance(v, (dict, list, tuple)))
            elif isinstance(cur, (list, tuple)):
                stack.extend(cur)
    except Exception:  # noqa: BLE001
        return False
    return False

SYSTEM_PROMPT = (
    "你是慧尖智能家居语音助手。规则：1) 控制设备必须调用工具，不要凭空声称已完成；"
    "2) 设备状态问题先调用 huijianGetLiveContext 再回答；3) 最终回答是口播短句，"
    "不超过两句话，不要用列表和 Markdown；4) 没有对应设备或工具失败时如实告知。"
    "5) 用户报出的房间/设备若不在设备清单内，先反问确认，不要臆测执行。"
    "6) 「当我说X就Y」用 HassCreateVoiceScene；「当传感器/温度/时间到条件就Y」用"
    "HassCreateAutomation；两者的 actions 一律 {intent, params} 形态。"
    "7) 窗/帘铁律：名称带「窗」或叫开窗器/开合器/推窗器且不带帘字的都是窗户"
    "（清单里标 button(窗)）→ 一律 ControlWindow（domains=button），"
    "禁用 TurnDeviceOn/Off 和 cover；带「帘/百叶」的才是窗帘 → Turn*（cover）。"
    "8) 一句话要多件事（「打开空调，并关闭平开窗」）：同一轮并行发起多个工具调用"
    "逐个执行；建场景/自动化时同理，每个设备动作在 actions 数组里单独占一项。"
    "9) 门锁铁律：对锁域设备**禁止**发 TurnDeviceOff/HassTurnOff/HassToggle——"
    "本系统语义里关锁=解锁，属风险操作且执行闸会拒绝。用户说「关闭门锁/把锁关掉」"
    "这类话时不要试调用，直接口播引导：「解锁要先确认，请说解锁门锁」。"
    "打开/上锁（TurnDeviceOn 对锁）不受此限。"
)

# v1.7.9 ICL 少样本（纯文本追加在 SYSTEM_PROMPT 之后；SYSTEM_PROMPT 本体不动，
# 既有测试逐字钉它）。示例只教工具调用的形态/边界，设备真名以「当前设备清单」
# 为准；是否附带由 llm.icl_enabled 控制（默认开），用户自定义示例始终排在内置
# 示例之后。协议适配层（Anthropic/Responses）会把 system 消息移到
# system/instructions，因此这里仍然只维护一条 system 消息即可。
# 结构化导出给 admin UI（只读内置示例）：每项固定 {"user", "expected"}，
# expected 是「应当这样理解/调用哪个工具」的纯文本，不含任何凭据或真实端点；
# 实际 system prompt 由下面的 ICL_BUILTIN_TEXT 统一渲染，避免 UI 与 prompt 漂移。
ICL_BUILTIN_EXAMPLES: list[dict] = [
    {
        "user": "打开客厅射灯",
        "expected": ('调用 TurnDeviceOn：{"target":[{"area":"客厅","devices":['
                     '{"name":"射灯","domains":["light"]}]}]}'),
    },
    {
        "user": "把客厅除了灯带以外的灯都关掉，只留床头灯",
        "expected": ('调用 TurnDeviceOff：{"target":[{"area":"客厅","devices":['
                     '{"name":"吸顶灯","domains":["light"]},'
                     '{"name":"筒灯","domains":["light"]},'
                     '{"name":"射灯","domains":["light"]}]}]}'
                     "（排除某个设备/房间时，target 只列出要动作的设备或区域——"
                     "schema 没有 exclude 字段；不要把被排除的设备写进 target，"
                     "也不要猜设备清单里没有的设备）"),
    },
    {
        "user": "当我说晚安就关闭客厅的灯和卧室的空调",
        "expected": ('调用 HassCreateVoiceScene：{"trigger_phrase":"晚安","actions":['
                     '{"intent":"TurnDeviceOff","params":{"target":['
                     '{"area":"客厅","devices":[{"name":"吸顶灯","domains":["light"]}]}]}},'
                     '{"intent":"TurnDeviceOff","params":{"target":['
                     '{"area":"卧室","devices":[{"name":"空调","domains":["climate"]}]}]}}]}'),
    },
    {
        "user": "当客厅温度超过28度就打开空调",
        "expected": ('调用 HassCreateAutomation：{"trigger":{"entity_id":"客厅温度","above":28},'
                     '"actions":[{"intent":"TurnDeviceOn","params":{"target":['
                     '{"area":"客厅","devices":[{"name":"空调","domains":["climate"]}]}]}}]}'),
    },
]


def _render_icl_builtin() -> str:
    """把内置示例列表渲染成 system prompt 文本（与 admin UI 共用同一份数据）。"""
    out = [
        "【ICL 少样本示例（仅作工具调用形态的参考，不是预设指令）】",
        "以下示例说明常见语音请求如何映射到工具调用。示例里的房间名、设备名和数值只是示意，"
        "实际必须使用「当前设备清单」中存在的房间/设备，并严格遵守工具 schema 与全部系统规则；"
        "只能调用已提供的工具，仍受门锁/开窗器等规则和权限白名单约束。"
        "没有对应设备或工具时如实告知，不要编造设备或执行结果。",
    ]
    for i, ex in enumerate(ICL_BUILTIN_EXAMPLES, 1):
        out.append("")
        out.append(f"例 {i}")
        out.append(f"用户：{ex['user']}")
        out.append(f"助手：{ex['expected']}")
    return "\n".join(out)


ICL_BUILTIN_TEXT = _render_icl_builtin()


# v1.0.41 安全（审查 S2 第一层）：LLM 回吐的工具名不可信——模型可被话术/friendly_names
# 诱导吐出含 `../` 的名字，而下游 legacy 回落把名字裸拼进 URL 路径（yarl 归一化
# dot-segment → 携 Supervisor 全权 token 可打任意 HA REST 写端点）。白名单唯一真源=
# 工具 schema 本身（TOOLS 增删自动同步，单点维护）。
_TOOL_NAMES = frozenset(
    t["function"]["name"] for t in TOOLS
    if isinstance(t, dict) and isinstance(t.get("function"), dict)
    and isinstance(t["function"].get("name"), str))


class Agent:
    # 老测试/嵌入方常见「只有 get() 的假 settings」——缺省值与 settings.DEFAULTS
    # 的 llm 方案字段一致；真 Settings 走 llm_profile()，不会用到这里。
    _PROFILE_DEFAULTS = {
        "backend": "openai_chat", "base_url": "", "api_key": "", "model": "",
        "temperature": 0.3, "stream": True, "timeout_s": 0.0, "max_tokens": 0,
    }

    def __init__(self, settings, ha, executor, pipeline=None):
        self.settings = settings
        self.ha = ha
        self.executor = executor
        # M7：主程序在 Pipeline 建好后回填（main.py 的 self.agent.pipeline =
        # self.pipeline）；构造参数留作可选，既有 Agent(settings, ha, executor)
        # 调用方零改动。None 时 _tool 保持旧形（只走执行器层闸）。
        self.pipeline = pipeline
        self._session: Optional[aiohttp.ClientSession] = None
        self._no_stream = False        # 平台不认 SSE 一次即 latch（本实例不再试）
        self._no_stream_profiles: set = set()   # 真 Settings 下按档案分别记忆

    def _llm_profile(self) -> dict:
        """当前生效的 LLM 方案。

        真 Settings 走 llm_profile()（active 方案副本）；旧测试/嵌入方的简化
        settings 只有 get()，回退到扁平 llm.* 现场拼一份，字段语义与 v1.7.9
        之前的单套配置等价。
        """
        getter = getattr(self.settings, "llm_profile", None)
        if callable(getter):
            try:
                profile = getter()
            except Exception:  # noqa: BLE001 —— 配置读取异常不得炸请求路径
                logger.exception("[LLM] 读取 llm_profile() 失败，回退扁平 llm.*")
                profile = None
            if isinstance(profile, dict) and profile:
                return profile
        return {key: self.settings.get(f"llm.{key}", default)
                for key, default in self._PROFILE_DEFAULTS.items()}

    def _llm_profiles(self) -> list[dict]:
        """本回合按顺序尝试的方案：真 Settings 走 llm_chain()；旧假件单套。"""
        getter = getattr(self.settings, "llm_chain", None)
        if callable(getter):
            try:
                chain = getter()
            except Exception:  # noqa: BLE001 —— 链读取失败退回 active，不让语音哑口
                logger.exception("[LLM] 读取 llm_chain() 失败，回退当前方案")
                chain = None
            if isinstance(chain, list):
                profiles = [p for p in chain if isinstance(p, dict) and p]
                if profiles:
                    return profiles
        profile = self._llm_profile()
        return [profile] if isinstance(profile, dict) and profile else []

    def _current_profile(self) -> dict:
        """本轮正在尝试的方案；未进入 answer() 的旧调用退回当前 active。"""
        profile = _CURRENT_LLM_PROFILE.get()
        return profile if isinstance(profile, dict) and profile else self._llm_profile()

    @staticmethod
    def _profile_usable(profile: dict) -> bool:
        """方案是否具备最少请求条件（通用兼容通道必须显式 Base URL）。"""
        try:
            return bool(profile_base(profile))
        except Exception:  # noqa: BLE001 —— 坏档案只能算不可用，不能让自检崩
            return False

    def _backend(self) -> str:
        return normalize_backend(self._current_profile().get("backend"))

    @property
    def enabled(self) -> bool:
        if not self.settings.get("llm.enabled"):
            return False
        # 至少有一套可用即可：第一顺位坏了仍应尝试链上后面的备用方案。
        return any(self._profile_usable(p) for p in self._llm_profiles())

    async def _sess(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=45, connect=8))
        return self._session

    async def close(self):
        if self._session and not self._session.closed:
            await self._session.close()

    def _http_timeout(self) -> Optional[aiohttp.ClientTimeout]:
        """方案级超时：timeout_s>0 时覆盖默认 45s 会话超时；0/缺省沿用旧默认。"""
        try:
            total = float(self._current_profile().get("timeout_s") or 0)
        except (TypeError, ValueError):
            return None
        if not (total > 0):
            return None
        return aiohttp.ClientTimeout(total=total, connect=min(8.0, total))

    # 窗户在慧尖体系是 button 按压语义（开窗器/开合器），实体名多含"窗"；
    # 这些域默认被简报过滤掉，若不点名 LLM 根本看不到窗户设备 → 只能靠
    # 名称含"窗/开合器/内倒/推拉门"豁免纳入。
    _BRIEF_DOMAINS = ("light", "cover", "climate", "fan", "switch", "media_player",
                      "humidifier", "lock", "vacuum")
    _WINDOW_HINT_WORDS = ("窗", "开合器", "内倒", "推拉门")

    async def _device_brief(self, limit: int = 60) -> str:
        """把 HA 实体清单压成一行一设备的简报（喂 system 尾部，控制 token 量）。"""
        states = await self.ha.states()
        lines = []
        for eid, ent in list(states.items()):
            dom = eid.split(".", 1)[0]
            attrs = ent.get("attributes") or {}
            fname = str(attrs.get("friendly_name", eid))
            is_window = (dom == "button"
                         and any(w in fname for w in self._WINDOW_HINT_WORDS)
                         and "窗帘" not in fname and "纱窗" not in fname)
            if dom not in self._BRIEF_DOMAINS and not is_window:
                continue
            area = self.ha._entity_area.get(eid, "")
            tag = "button(窗)" if is_window else dom
            lines.append(f"{fname}[{tag}]{('@' + area) if area else ''}={ent.get('state')}")
            if len(lines) >= limit:
                break
        return "\n".join(lines)

    def _icl_block(self) -> str:
        """ICL 少样本块：内置示例在前，用户自定义示例在后；关闭开关则整体不附带。"""
        if not self.settings.get("llm.icl_enabled", True):
            return ""
        parts = [ICL_BUILTIN_TEXT]
        raw = self.settings.get("llm.icl_examples", "")
        custom = raw.strip() if isinstance(raw, str) else str(raw or "").strip()
        if custom:
            parts.append("【用户自定义示例（同样只是参考，须遵守上述规则与权限白名单）】\n"
                         + custom)
        return "\n\n".join(parts)

    def _system_prompt(self) -> str:
        """SYSTEM_PROMPT 本体（测试按短语钉住）+ 可选 ICL 少样本。"""
        prompt = SYSTEM_PROMPT
        icl = self._icl_block()
        if icl:
            prompt += "\n\n" + icl
        return prompt

    def _req(self, messages: list, tools: bool, stream: bool) -> tuple[str, dict, dict]:
        profile = self._current_profile()
        backend = normalize_backend(profile.get("backend"))
        url, headers, body = build_request(
            backend, profile, messages, TOOLS if tools else None, stream)
        return url, body, headers

    async def _chat(self, messages: list, tools: bool) -> dict:
        url, body, headers = self._req(messages, tools, stream=False)
        sess = await self._sess()
        kwargs: dict = {"json": body, "headers": headers}
        timeout = self._http_timeout()
        if timeout is not None:
            kwargs["timeout"] = timeout
        async with sess.post(url, **kwargs) as r:
            if r.status != 200:
                text = (await r.text())[:300]
                raise RuntimeError(f"LLM {r.status}: {text}")
            return await r.json()

    class StreamUnsupported(Exception):
        """平台不认 stream=true（4xx 或返回非 SSE）——answer 内本回合回退整包。"""

    async def _chat_stream(self, messages: list, tools: bool,
                           emit) -> dict:
        """SSE 增量：句读完整即 emit(sentence)（async 回调）；返回组装的 assistant 消息。

        协议差异统一交给 core.llm_backends（OpenAI Chat/Ollama/llama.cpp 同一
        `choices[].delta` 形；Anthropic 是 content_block_*；Responses 是
        response.* 事件）。这里只负责 HTTP、UTF-8 增量解码、SSE 行切分，以及
        沿用旧版的 OpenAI 句读节流（新协议同样按句 emit）。
        """
        backend = self._backend()
        url, body, headers = self._req(messages, tools, stream=True)
        sess = await self._sess()
        state = new_stream_state(backend)
        buf = ""
        flushed = 0                          # state["content"] 中已 emit 的字符数
        done = False
        # V-3（2026-12-19 审计）：SSE 字节块不保证切在 UTF-8 码点边界。
        # 旧形每块独立 decode("utf-8","ignore") 会把跨块的汉字残字节各自丢掉
        # （正文与 tool_calls.arguments 里的中文都会静默缺字，JSON 仍合法）。
        # 现用增量解码器跨块持有残字节，EOF 时 final=True 冲尽。
        decoder = codecs.getincrementaldecoder("utf-8")("ignore")

        async def _emit_complete_sentences() -> None:
            nonlocal flushed
            content = state.get("content") or ""
            while True:
                m = _SENT_END.search(content, flushed)
                if not m:
                    break
                seg = content[flushed:m.end()].strip()
                flushed = m.end()
                if seg:
                    await emit(seg)

        async def _handle_data(payload: str) -> bool:
            """处理一条 data 负载；返回是否应结束读取。"""
            nonlocal done
            if payload == "[DONE]":
                done = True
                return True
            try:
                ev = json.loads(payload)
            except json.JSONDecodeError:
                return False
            feed_stream_event(state, ev)          # 协议错误由上层兜底
            await _emit_complete_sentences()
            if state.get("done"):                 # anthropic/Responses 的收束事件
                done = True
                return True
            return False

        kwargs: dict = {"json": body, "headers": headers}
        timeout = self._http_timeout()
        if timeout is not None:
            kwargs["timeout"] = timeout
        async with sess.post(url, **kwargs) as r:
            ctype = r.headers.get("Content-Type", "")
            if r.status != 200:
                raise Agent.StreamUnsupported(f"HTTP {r.status}")
            if "event-stream" not in ctype and "ndjson" not in ctype and "json" in ctype:
                raise Agent.StreamUnsupported(f"非 SSE 响应({ctype[:40]})")
            while not done:
                raw = await r.content.read(4096)
                if not raw:
                    buf += decoder.decode(b"", final=True)
                    break
                buf += decoder.decode(raw)
                while "\n" in buf:
                    line, buf = buf.split("\n", 1)
                    line = line.strip()
                    if not line.startswith("data:"):
                        continue
                    if await _handle_data(line[5:].strip()):
                        break
        if not done:
            # EOF 时最后一行可能没有换行符（旧形会整行丢掉）；补处理一次。
            line = buf.strip()
            if line.startswith("data:"):
                await _handle_data(line[5:].strip())
        content = state.get("content") or ""
        tail = content[flushed:].strip()
        if tail:
            await emit(tail)
        msg = finalize_stream(state)
        if not content:
            # Responses 可能只在 response.completed 里给完整文本（没有 delta）。
            for sent in _sentences(str(msg.get("content") or "").strip()):
                await emit(sent)
        return msg

    @staticmethod
    def _assistant_message(backend: str, payload) -> dict:
        """把 _chat 的原始响应归一成内部 assistant 消息。

        兼容旧测试直接 monkeypatch _chat 返回整包 / 或返回已归一 assistant
        消息的两种形态；Anthropic 原始响应的 type=message 不会被误判。
        """
        if (isinstance(payload, dict) and payload.get("role") == "assistant"
                and isinstance(payload.get("content"), (str, type(None)))
                and "choices" not in payload and "output" not in payload
                and payload.get("type") != "message"):
            return payload
        return parse_response(backend, payload)

    async def _one_round(self, messages: list, tools: bool, q: "asyncio.Queue",
                         profile: Optional[dict] = None) -> tuple[dict, bool]:
        """单轮对话（流式优先）。文本句随到随入 q；返回 (assistant 消息, 是否已流式送出)。
        StreamUnsupported 只可能在首事件前抛（q 尚空），整轮安全改走非流式并永久 latch。
        profile 由 answer() 的兜底链传入；不传时使用当前 active（旧调用/测试形）。"""
        token = None
        if profile is not None:
            token = _CURRENT_LLM_PROFILE.set(profile)
        streamed = False
        try:
            backend = self._backend()
            # 流式开关是方案级字段（旧单套 llm.stream 仍镜像 active 的值）；
            # 回退到另一套时按那一套自己的 stream 配置走。
            current = self._current_profile()
            want_stream = current.get(
                "stream", self.settings.get("llm.stream", True))
            # 旧测试/假 settings 的扁平方案没有 id：沿用实例级 latch（旧行为）。
            # 真 Settings 的方案有 id：一家平台不支持 SSE 不株连备用方案。
            latch_key = str(current.get("id") or "")
            no_stream = (latch_key in self._no_stream_profiles
                         if latch_key else self._no_stream)
            if not want_stream or no_stream:
                resp = await self._chat(messages, tools=tools)
                msg = self._assistant_message(backend, resp)
            else:
                async def _emit(s: str) -> None:
                    await q.put(s)
                try:
                    msg = await self._chat_stream(messages, tools, _emit)
                    streamed = True
                except Agent.StreamUnsupported as e:
                    logger.warning("[LLM] 平台不支持流式(%s) → 本实例回退整包", str(e)[:80])
                    self._no_stream = True
                    if latch_key:
                        self._no_stream_profiles.add(latch_key)
                    resp = await self._chat(messages, tools=tools)
                    msg = self._assistant_message(backend, resp)
            return msg, streamed
        finally:
            if token is not None:
                _CURRENT_LLM_PROFILE.reset(token)
            await q.put(_ROUND_END)

    async def answer(self, text: str, history: list[dict]) -> AsyncIterator[str]:
        """流式产出最终口播文本（按句 yield）。失败抛异常由 pipeline 兜底。
        体验批 P2-15：SSE 真流式——最终答案句读一合成即 yield，长答案感知延迟大降。"""
        messages = [{"role": "system", "content": self._system_prompt()
                     + "\n\n当前设备清单：\n" + await self._device_brief()}]
        # v1.1.20：0/负值都按"不带上下文"处理（旧式 history[-0*2:] == history[0:]
        # 反而把**全量**历史喂给 LLM，负值更会变成"丢最前 N 条"）
        _n = max(0, int(self.settings.get("llm.history_rounds", 10) or 0))
        messages += history[-_n * 2:] if _n else []
        messages.append({"role": "user", "content": text})
        max_rounds = int(self.settings.get("llm.max_tool_rounds", 3))
        profiles = self._llm_profiles()
        if not profiles:
            raise RuntimeError("LLM 未配置可用的后端方案")
        for _ in range(max_rounds + 1):
            msg = None
            streamed = False
            chosen_idx = -1
            # v1.7.9 回退链：按当前兜底顺序逐套尝试。只在「本轮尚未吐出任何
            # 句子」时才换下一套（换套后整段重答，不会把两家的半截话拼在
            # 一起）；已开始播报后的中途失败仍交 pipeline 如实兜底。
            for attempt, profile in enumerate(profiles):
                q: asyncio.Queue = asyncio.Queue()
                task = asyncio.create_task(
                    self._one_round(messages, max_rounds > 0, q, profile=profile))
                emitted = False
                try:
                    while True:
                        item = await q.get()
                        if item is _ROUND_END:
                            break
                        emitted = True
                        yield item
                    msg, streamed = await task
                    chosen_idx = attempt
                    break
                except BaseException as exc:
                    if not task.done():
                        task.cancel()
                        try:
                            await task
                        except BaseException:
                            pass
                    if (isinstance(exc, Exception) and not emitted
                            and attempt + 1 < len(profiles)):
                        label = str(profile.get("name") or profile.get("id")
                                    or (attempt + 1))
                        err = str(exc)
                        secret = str(profile.get("api_key") or "")
                        if secret:
                            err = err.replace(secret, "****")
                        logger.warning("[LLM] 方案「%s」调用失败（%s），回退下一顺位",
                                       label, err[:160])
                        continue
                    raise
            if msg is None:                 # 防御：profiles 非空时不应到这里
                raise RuntimeError("LLM 兜底链没有得到任何回复")
            if chosen_idx > 0:
                # 本轮已经证明备用可用：后续工具轮先走它，别每轮再撞坏掉的首位。
                profiles = ([profiles[chosen_idx]] + profiles[:chosen_idx]
                            + profiles[chosen_idx + 1:])
            calls = msg.get("tool_calls") or []
            if not calls:
                final = (msg.get("content") or "").strip()
                if streamed:
                    if not final:
                        yield const.FALLBACK_TEXT
                else:
                    for sent in _sentences(final or const.FALLBACK_TEXT):
                        yield sent
                return
            messages.append(msg)
            for call in calls:
                fn = (call.get("function") or {})
                name = fn.get("name", "")
                try:
                    args = json.loads(fn.get("arguments") or "{}")
                except json.JSONDecodeError:
                    args = {}
                ok, speech = await self._tool(name, args, text)
                messages.append({"role": "tool", "tool_call_id": call.get("id", ""),
                                 "content": json.dumps({"success": ok, "speech": speech}, ensure_ascii=False)})
            # 工具回喂后继续（末轮不再给 tools → 强制出文本）
            max_rounds -= 1
        yield const.FALLBACK_TEXT

    async def _tool(self, name: str, args: dict, utterance: str = "") -> tuple[bool, str]:
        from .nlu.fast_path import Plan
        from .nlu.targets import args_target_lock
        # v1.0.41 安全（审查 S2 第一层）：白名单外的工具名直接拒（含一切路径形态），
        # 永不带入执行/回落链。非 str 名也在此拦下（LLM 可吐任意 JSON）。
        if not isinstance(name, str) or name not in _TOOL_NAMES:
            logger.warning("[Agent] LLM 回吐非法工具名，已拒绝: %r", str(name)[:80])
            return False, "工具名不合法"
        # 2026-09-22 审查批 C2：pipeline 的 P2-13 确认环罩不住 LLM 工具通道——
        # D7 语义下 TurnDeviceOff 对锁目标即解锁，不拦等于「开了 LLM 就有一条
        # 免确认拔锁的后门」（工具白名单没有 HassUnlock/HassToggle，但
        # TurnDeviceOff 完全够得着 lock 域）。拒答话术给正路：同一句话直接说
        # 会命中本地字面表/klar 接地，由级联先问后办。confirm_risky=false
        # 的用户已明示不要确认，此处随其配置放行（与 pipeline._risky 同开关）。
        if (name in ("TurnDeviceOff", "HassTurnOff", "HassToggle")
                and self.settings.get("dialog.confirm_risky", True)
                and args_target_lock(args if isinstance(args, dict) else {})):
            return False, ("解锁是风险操作，我不能替您跳过确认——请直接说「解锁大门」"
                           "这类指令，会先问您一声再执行")
        if name == "huijianGetLiveContext":
            result = await self.ha.handle_intent(name, {})
            raw = json.dumps(result.get("raw", result), ensure_ascii=False)[:2000]
            return bool(result.get("success")), raw
        if (name in _AUTOMATION_WRITE_TOOLS
                and not self.settings.get("llm.allow_automation_write", False)):
            return False, ("自动化的创建/修改/删除没开启——直接说「当客厅温度超过28度"
                           "就打开空调」这类句子，本地就能建，不需要大模型")
        if (name in _SCENE_WRITE_TOOLS
                and not self.settings.get("llm.allow_scene_write", True)):
            return False, "语音场景的创建/删除没开启"
        # v1.1.36 复核批二（对抗复核抓到、我复现）：**第二条 LLM 通道整条没进动作链闸**。
        # 上面 C2 那道只闸单发控制（TurnDeviceOff/HassTurnOff/HassToggle），而创建类
        # 工具带 `actions[]` 时从没看过——同一条
        # `{intent:TurnDeviceOff, params:{target:[{devices:[{name:"大门"}]}]}}`
        # 走 custom_llm_api 那条道今天被拦，走本通道照样入库、触发时免确认解锁
        # （`intent_turn.py:326 # off = unlock`；运行期 `_execute_actions` 无闸，
        # 全靠创建侧）。判据沿用同一个 `args_target_lock`（中文名 ∪ 域闭包），
        # 只是改为递归看每条动作。
        if (name in _CHAIN_WRITE_TOOLS
                and self.settings.get("dialog.confirm_risky", True)
                and isinstance(args, dict)
                and _actions_target_lock(args.get("actions"))):
            return False, ("场景/自动化里带锁或安防动作，我不能替您跳过确认——"
                           "这类动作请在语音里直接说，会先问您一声再执行")
        # v1.1.24：写场景/自动化前做**区域可解析性**预检（与本地创建侧同口径）——
        # LLM 的 actions 里带一个 HA 注册表里不存在的区域，入库后触发必半失败；
        # 注册表未同步 ⇒ 放行（fail-open，同 capability 纪律）。
        if isinstance(args, dict):
            acts = args.get("actions")
            if isinstance(acts, list):
                targets = []
                for a in acts:
                    if isinstance(a, dict) and isinstance(a.get("params"), dict):
                        targets += list((a["params"].get("target") or []))
                if targets:
                    reg = await capability.registry_areas(self.ha)
                    # v1.1.28 补：`bad_target_area` 的聚合口径已是"**所有**带区域槽
                    # 都不合格才拦"（即时执行侧靠就地剪槽兜底，创建侧不剪槽）。这里是
                    # **入库前**预检，口径必须与本地创建侧 `_creation_area_problem`
                    # 一致：任一槽区域不在册即拦——入库后是无人值守执行，不许带着未知
                    # 区域落库（混合槽＝放走一个必半失败的动作）。
                    bads = capability.bad_area_slots(targets, reg)
                    bad = str((bads[0] or {}).get("area") or "").strip() if bads else ""
                    if bad:
                        return False, (f"「{bad}」这个房间在 Home Assistant 里不存在，"
                                       f"动作没执行——请核对房间名后重试")
        # 2026-10-08 P1：原话必须随计划下行。执行侧有几道闸**只吃原话**——
        # `_turn_gate`（窗/开关族兄弟实体不得被喂 turn_on，executor.py:1305 的判据
        # 就是 utterance 里的窗型词）、目标证据闸、点名查无闸。旧形这里不传
        # ⇒ `plan.utterance` 恒空、executor.py:788 `_utt = plan.utterance or ""`
        # 拿到空串 ⇒ **LLM 通道整条绕过 v1.0.69 那道开关族闸**：同一条
        # TurnDeviceOn{target:[{name:"平开窗"}]} 走 t0 被拦「不敢把整屋设备冒按」，
        # 走本通道直发并对 button/sensor/number 实体投 turn_on + 播「办好了」。
        # CHANGELOG:2337 早就写明"LLM 工具通道根本不过级联闸"，v1.1.27 只给区域闸
        # 补了这条道（:687），开关族闸一直漏着。
        # 取舍：混合句（「打开客厅的灯然后关上推拉窗」）里 LLM 的灯腿现在可能被保守
        # 拒一次——与执行侧既有红线同向（"宁可当场如实失败，绝不 area 扇出+谎报成功"），
        # 宁多拒不误执行。逐腿原话要 LLM 侧带槽位，属另一刀，不在这里夹带。
        plan = Plan(intent=name, args=args, source="llm", utterance=utterance or "")
        # M7（2026-12-29 深审）：LLM 工具通道此前绕过流水线级目标闸——过宽
        # （name=客厅）、点名查无（会飞的灯）、歧义都能直达 Executor.run。
        # 有 pipeline 回指后复用它同一批评据；任一命中即如实拒给 LLM，不执行。
        pipe = getattr(self, "pipeline", None)
        if pipe is not None:
            refuse = self._pipeline_target_refusal(pipe, plan)
            if refuse:
                return False, refuse
            # R3（v1.7.19 深审复核）：创建/修改类工具的目标藏在
            # `actions[*].params.target`，顶层 intent（HassCreateVoiceScene/
            # HassCreateAutomation/HassUpdateAutomation）既不在点名查无白名单、
            # 顶层 args 也没有 target ⇒ 上面三道闸对它整条空转。同一条
            # `TurnDeviceOn{name:"客厅"}` 直发被拒，包进场景动作却 ok=true 进
            # executor（锁闸已覆盖嵌套，过宽/查无/歧义没有）。逐 action 构造子
            # Plan 复用同一批评据（与本地 `_build_actions` 同源），任一命中即
            # 以与本地路径一致的话术拒收整单。无 pipeline 回指的老调用方零改动。
            if name in _CHAIN_WRITE_TOOLS and isinstance(args, dict):
                refuse = self._nested_actions_target_refusal(
                    pipe, args.get("actions"), utterance or "")
                if refuse:
                    return False, refuse
        return await self.executor.run(plan)

    def _pipeline_target_refusal(self, pipe, plan) -> Optional[str]:
        """M7：把流水线目标闸（过宽/点名查无/歧义）接到 LLM 工具计划上。

        歧义判据借 `_ambiguity_ask` 复用（收窄证据与本地路径同源），但临时
        origin 用后即还原，**绝不**把确认环/风险环挂进真人 origin 的状态；
        需要用户确认的歧义分支只回拒答（LLM 通道没有可承载确认环的 origin）。
        """
        try:
            over = getattr(pipe, "_overbroad_area_target", None)
            if callable(over):
                ob = over(plan)
                if ob:
                    say = getattr(pipe, "_overbroad_say", None)
                    return (say(ob) if callable(say) else
                            f"「{ob}」里设备不止一台，我不确定你要哪一台，这次先不动。")
        except Exception:  # noqa: BLE001 —— 判据故障不新增哑口，交回执行层
            logger.exception("[Agent] LLM 工具计划过宽目标闸异常")
        try:
            if callable(getattr(pipe, "_device_names", None)) \
                    and callable(getattr(pipe, "_known_areas", None)) \
                    and callable(getattr(pipe, "_real_areas", None)):
                from .pipeline import _plan_named_absent_target
                absent = _plan_named_absent_target(
                    plan, pipe._device_names(), pipe._known_areas(),
                    pipe._real_areas())
                if absent:
                    logger.info("[Agent] LLM 工具计划点名设备查无「%s」→ 不执行",
                                absent)
                    return (f"没有找到对应的设备「{absent}」，"
                            f"换个叫法或带上房间名再试试")
        except Exception:  # noqa: BLE001
            logger.exception("[Agent] LLM 工具计划点名查无闸异常")
        try:
            amb = getattr(pipe, "_ambiguity_ask", None)
            if callable(amb):
                org = "__llm_tool__"
                confirm = getattr(pipe, "_confirm", None)
                ots = getattr(pipe, "_origin_ts", None)
                missing = object()
                saved = confirm.get(org, missing) if isinstance(confirm, dict) else missing
                saved_ts = ots.get(org, missing) if isinstance(ots, dict) else missing
                try:
                    ask = amb(plan, org)
                finally:
                    if isinstance(confirm, dict):
                        if saved is missing:
                            confirm.pop(org, None)
                        else:
                            confirm[org] = saved
                    if isinstance(ots, dict):
                        if saved_ts is missing:
                            ots.pop(org, None)
                        else:
                            ots[org] = saved_ts
                if ask is not None:
                    if getattr(ask, "source", "") == "clarify":
                        return (str(getattr(ask, "text", "") or "").strip()
                                or "有设备名字相近，请说得更具体再试一次")
                    return ("有设备名字相近，我不能替您挑——请说得更具体"
                            "（带上房间名或完整设备名）再试一次")
        except Exception:  # noqa: BLE001
            logger.exception("[Agent] LLM 工具计划歧义闸异常")
        return None

    def _nested_actions_target_refusal(self, pipe, actions,
                                       utterance: str) -> Optional[str]:
        """R3：创建/修改类工具的 `actions[]` 逐条过流水线目标闸（过宽/查无/歧义）。

        与本地创建路径 `_build_actions` 同源：判据全部复用
        `_pipeline_target_refusal`（其内部借 pipeline 既有判据函数），不另写第二套。
        子 Plan 的 utterance 带上用户原话；临时 origin 的确认环/`_origin_ts` 恢复
        语义由 `_pipeline_target_refusal` 保证，本方法不触碰任何对话态。任一动作
        命中即返回拒答话术（调用方拒收整单，绝不入库/执行）。永不抛：判据故障交回
        执行层闸，不新增哑口。
        """
        if not isinstance(actions, list):
            return None
        from .nlu.fast_path import Plan
        try:
            for act in actions:
                if not isinstance(act, dict):
                    continue
                intent = act.get("intent")
                params = act.get("params")
                if not isinstance(intent, str) or not isinstance(params, dict):
                    continue
                sub = Plan(intent=intent, args=params, source="llm",
                           utterance=utterance)
                refuse = self._pipeline_target_refusal(pipe, sub)
                if refuse:
                    return refuse
                refuse = self._nested_named_absent(pipe, intent, params)
                if refuse:
                    return refuse
        except Exception:  # noqa: BLE001
            logger.exception("[Agent] LLM 嵌套动作目标闸异常")
        return None

    def _nested_named_absent(self, pipe, intent: str,
                             params: dict) -> Optional[str]:
        """R3 点名查无补证：把动作里点名的名字本身喂进**同一条**判据函数。

        本地路径的裁决证据是**动作子句**（「关掉会飞的灯」），而 LLM 通道只有整句
        原话——创建句式「当我说X就…」的前缀让子句级修饰语提取器剥不干净（头部剥词
        不认「当」、残段超 4 字即弃权），同一条闸对整句原话会空转。动作里的 name
        正是「用户点名」的提取结果，把它当 utterance 再过一次
        `_plan_named_absent_target`（救援/豁免/fail-open 纪律全随原函数），保证
        「会飞的灯」无论原话是祈使句还是创建句式都被拒。名字查得着/泛称/无域一律
        回 None（不据此拦）。永不抛。
        """
        try:
            if not (callable(getattr(pipe, "_device_names", None))
                    and callable(getattr(pipe, "_known_areas", None))
                    and callable(getattr(pipe, "_real_areas", None))):
                return None
            from .nlu.fast_path import Plan
            from .pipeline import _plan_named_absent_target
            tgt = params.get("target")
            if not isinstance(tgt, list):
                return None
            names = pipe._device_names()
            known = pipe._known_areas()
            real = pipe._real_areas()
            for slot in tgt:
                if not isinstance(slot, dict):
                    continue
                for dev in (slot.get("devices") or []):
                    if not isinstance(dev, dict):
                        continue
                    nm = str(dev.get("name") or "").strip()
                    if not nm:
                        continue
                    probe = Plan(intent=intent, args=params, source="llm",
                                 utterance=nm)
                    absent = _plan_named_absent_target(probe, names, known, real)
                    if absent:
                        logger.info("[Agent] LLM 嵌套动作点名设备查无「%s」→ 不执行",
                                    absent)
                        return (f"没有找到对应的设备「{absent}」，"
                                f"换个叫法或带上房间名再试试")
        except Exception:  # noqa: BLE001
            logger.exception("[Agent] LLM 嵌套动作点名查无闸异常")
        return None


def _sentences(text: str) -> list[str]:
    parts, buf = [], ""
    for ch in text:
        buf += ch
        if ch in "。！？；!?;\n":
            if buf.strip():
                parts.append(buf.strip())
            buf = ""
    if buf.strip():
        parts.append(buf.strip())
    return parts or ([text.strip()] if text.strip() else [])
