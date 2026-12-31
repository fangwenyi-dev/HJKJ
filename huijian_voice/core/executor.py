"""执行层：Plan → POST /api/intent/handle → 中文话术。

话术映射依据《语音集成源码盘点》§3.1/§4 与收编 _friendly_text：
- huijian_ai handler 返回裸 dict：{success, control_targets:[{name,area}]} /
  {success, message} / {success:False, error:"英文"}（窗口抽取失败等）。
- 锁语义反转修复（D7 加载项侧兜底）：控制目标名词含「锁」时，TurnDeviceOn 播报
  「已上锁」、TurnDeviceOff 播报「已解锁」（handler 无 domain 字段，取设备名启发）。
- 英文 error 中文化（D5）：常见失败短语映射，未知失败给可复述的通用短句。
"""
from __future__ import annotations

import logging
import re
from contextvars import ContextVar
from typing import Optional

from . import capability
from .nlu.schema import ATTR_CN, ATTR_TO_WIRE
from .nlu.fast_path import (FLAG_AREA_BULK, FLAG_CTX_RELAY, Plan, color_word, is_pronoun, is_whole_house,
                            normalize_polite)

logger = logging.getLogger("huijian.executor")

# 第四轮审计 P1（跨会话串播）：本轮的"代打"留痕桶按**任务**隔离——Executor 是
# 进程单例，旧形 self._repointed 共享表被并发会话互相复位/串写（A 轮播报带上
# B 轮的「已改指」注）。contextvars 天然按 asyncio 任务隔离；run() 每轮置新桶。
_REPOINTED: ContextVar[Optional[list]] = ContextVar("huijian_repointed", default=None)
# v1.7.5（并发轮互脏·同法第二处）：`last_run` 的执行状态按任务隔离，理由见类内 property。
_LAST_RUN: ContextVar[Optional[dict]] = ContextVar("huijian_last_run", default=None)

ACT_CN = {"open": "打开", "close": "关闭", "pause": "暂停", "a": "内倒", "tilt": "内倒"}
# ATTR_CN 已上收到契约单点（core/nlu/schema.py），本模块直接引用。

# 出站属性名映射（v1.1.1 #2）：网关内部属性名 ≠ 集成注册表名。
# color_temperature / colour_temperature 在集成 register_adjustment 里**从未
# 注册**（light 色温的注册名是 temperature）⇒ 「色温调到4000K」必 unsupported，
# 三日实锤死字段。内部名不能就地改：temperature 在网关侧是**空调℃口径**
# （_T0_ATTR_WORD / H1 改道 / 播报"调到X度"三分支全按 color_temperature 挑
# 「色温/调冷调暖」），改名即串台。故只在**上 wire 前**单点映射，
# Plan.args 与话术层一律不动。
_ATTR_WIRE = ATTR_TO_WIRE        # 契约单点见 core/nlu/schema.py（v1.1.3 收口）


def wire_args(name: str, args: dict) -> dict:
    """执行出站参数归一（当前仅 AdjustDeviceAttribute 属性名对注册表）。永不抛。"""
    try:
        if name != "AdjustDeviceAttribute" or not isinstance(args, dict):
            return args
        mapped = _ATTR_WIRE.get(args.get("attribute"))
        if not mapped:
            return args
        out = dict(args)
        out["attribute"] = mapped
        return out
    except Exception:  # noqa: BLE001 —— 归一故障退回原参数（宁 unsupported 不猜）
        logger.exception("[执行] 出站属性名归一异常")
        return args
MODE_CN = {"heat": "制热", "cool": "制冷", "dry": "除湿", "fan_only": "送风", "auto": "自动",
           "eco": "节能", "sleep": "睡眠", "offline": "关闭",
           "comfort": "舒适", "silent": "静音", "boost": "强力", "normal": "标准"}
_EN_ERR_MAP = [
    ("could not extract window name", "没找到要控制的窗户，试试说「客厅的窗户内倒」"),
    ("window control failed", "窗户控制没成功，可能窗户没在 HA 里配好"),
    # 2026-10-08 P1：裸窗句（「关窗」「开窗」）在加载项字面表里就是**无 target** 的
    # ControlWindow。集成旧形在 slot 校验阶段抛 voluptuous 英文串，这条友好支到不了；
    # 现在 target 改 Optional 后回的是这个短语——话术必须给**正确的句式引导**，
    # 不能落进末行的「这一步没有执行成功（No target specified）」把英文念出来。
    # 与用户红线一致：宁如实引导，绝不猜房间、绝不冒按全区窗钮。
    ("no target specified", "要说哪扇窗——请带上房间名和窗型（如「打开办公室的平开窗」），"
                            "或直接用窗名（如「关掉悬窗」）"),
    # 2026-10-08 P2：颜色形态闸（集成 intent_adjust_attribute.adjust_light_color）抛的
    # 正规失败句。不落进末行「这一步没有执行成功（Colour value …）」把英文念出来。
    ("not a hex colour", "这个颜色我调不了——请说颜色名（如「把灯调成暖光」）或六位色号"),
    # v1.0.71（开错房间事故）：集成如实失败句「Could not find open button for X
    # in Y」旧表不认，播报被截成英文残句「（Could not find op」——现场实锤。
    ("could not find", "没找到要操作的窗户——请确认房间名和窗型叫法（如「办公室平开窗」）"),
    ("no available", "没找到符合条件的设备，试试带上房间名或换个叫法"),
    # v1.1.17：逐台回执里的能力类真原因（"does not support set_cover_position"）此前
    # 落进兜底模板，与"没听清"同形——用户重说十遍也没用。这类错是**设备做不到**。
    ("does not support", "这台设备不支持这个操作，换个说法或换台设备试试"),
    ("ha 内部错误", "慧尖 AI 集成还没生效——若是首次使用，请先安装集成（设备与服务→添加集成）并完成一次设备配对；若是刚升级，请在 Supervisor 重启（或重载）HA Core 再试"),
    ("unknown intent", "还没安装或加载慧尖 AI 集成——设备执行能力由集成提供，请先安装集成并配对一台设备"),
    ("no match", "没找到符合条件的设备"),
    ("not found", "没找到这个设备"),
    ("entity", "设备清单里没匹配到，请换个叫法试试"),
    ("timeout", "执行超时了，请再试一次"),
    ("unauthorized", "HA 令牌权限不足，请在加载项检查集成安装"),
]


def zh_error(raw: str, klar: bool = False, indeterminate: bool = False) -> str:
    """英文错误 → 中文播报。klar=True（引擎直调/内置意图通道）时，禁止把
    失败归因到「慧尖集成没生效」——该通道与集成无关，2026-09-08 实机误报：
    Supervisor 代理 5xx 被播成了集成话术，把用户引去装集成。

    indeterminate=True（v1.1.36，发布后方差复核③）= **调用侧已判定结果不确定**
    （超时/连接/5xx：HA 可能已执行、只是回执丢了）。旧形只靠 raw 文本启发，而
    加载项侧把异常折叠成中文短句「HA 通道异常」（ha_client.py:144/157/189），
    `_INDETERMINATE_HINTS` 认不出来 ⇒ 播「这一步没有执行成功」＝**假确定**；5xx
    更被 `_EN_ERR_MAP` 第 68 行先抢成「集成还没生效」＝假确定＋假归因。判据既然
    已经算出来，话术就必须与它同源（上方 v1.0.87 注释的原始要求）。
    **不传旗时逐字不变**——文本启发式与映射表一概不动，免得把"不确定"当万能挡箭牌。
    """
    low = (raw or "").lower()
    if indeterminate:
        # 集成侧 5xx（vol.Invalid 也走这条，见 _INDETERMINATE_SAY_INTEGRATION 头注）
        # ⇒ 不确定话术 + 保留"重启/重载 HA Core"这条现场换来的指引，两边不撒谎。
        if not klar and any(k in low for k, zh in _EN_ERR_MAP if "集成" in zh):
            return _INDETERMINATE_SAY_INTEGRATION
        return _INDETERMINATE_SAY
    for key, zh in _EN_ERR_MAP:
        if key in low:
            if klar and "集成" in zh:
                return ("抱歉，和 Home Assistant 的连接没有走通，这次没有执行。"
                        "请检查 HA 核心是否正常运行、加载项 API 地址配置是否正确")
            return f"抱歉，{zh}"
    # v1.0.87（现场 13:06:37 案）：结果**不确定**（超时/连接/5xx）时断言"没有
    # 执行成功"是假确定——同一盏 ZHA 灯在 13:06:42.349 迟到的 500 证明命令其实
    # 落了地。假确定的代价很实际：用户听"没成功"就再说一遍 = 手动二次动作，
    # 而系统侧刚被闸成"不自动重放"（见 pipeline 级联闸）。话术必须与判据同源：
    # 说"没拿到回执、可能已动作"，并把是否重试的决定权明明白白交回用户。
    if is_indeterminate(raw):
        return _INDETERMINATE_SAY
    detail = (raw or "").strip()[:30]
    if not detail:
        # v1.0.34（审查 L5）：无原因可给时别播空括号「（）」
        return "抱歉，这一步没有执行成功，可以换个说法再试"
    return f"抱歉，这一步没有执行成功（{detail}），可以换个说法再试"


# ── klar 直调路径：目标词回显（2026-09-14 用户拍板）────────────────
# 引擎 zh_cn 语料把「灯」写成拼音占位（speech.rs:45 area_light="deng {loc}"），
# 出口清洗只能删引导词、补不出主语（klar_client.fix_zh_pinyin）→ 播报成
# 「办公室开了」这种缺主语病句。标准开关族从此不采信引擎泛化话术，改为回显
# **用户自己说的那个词** + 方向动词：说「打开办公室射灯」→ 播「射灯开了」。
# 词来自原话，一定听得懂；不依赖引擎 speech、不查 entity_registry、不带拼音。
# 带数值的意图（亮度/温度/开合度/风量）仍用引擎话术——数值只在那里。
_KLAR_ECHO_VERB = {
    "HassTurnOn": "开了", "HassTurnOff": "关了", "HassToggle": "切换了",
    "HassLock": "上锁了", "HassUnlock": "解锁了",
}
# D7 锁语义反转（与 _klar_direct 同向）：目标是 lock 域时"打开"=上锁
_KLAR_ECHO_LOCK = {"HassTurnOn": "上锁了", "HassTurnOff": "解锁了"}
# 动作/语气词**只剥首尾（锚定）**，不吃句中——防「关灯助手」这类设备名被咬掉；
# 裸「开/关」再加邻字护栏，防「开关面板 → 关面板」「灯开关 → 灯」把名词啃残
# （长形态 打开/关闭/关掉/开了 排在交替式前，天然优先）。
_ECHO_PREP = re.compile(r"^(?:把|将|给|帮我把|帮我将)")
_ECHO_HEAD = re.compile(
    r"^(?:打开来|打开|关闭|关掉|开了|关了|开一下|关一下|开启|关上|启动|停止|解锁|开锁|锁上|落锁|上锁|切换(?!器)|开(?!关)|关|换|锁)")
_ECHO_TAIL = re.compile(
    r"(?:打开来|打开|关闭|关掉|开一下|关一下|开启|关上|起来|启动|停止|解锁|开锁|锁上|落锁|上锁|(?<!开)关|开)+$")
_ECHO_TONE = re.compile(r"(?:了吧|啦|咯|了|吧|呢|呀|啊|哦|嘛|都|全部|全)+$")
# 复合/连接残留：多目标回显会错指，交回原路径（多分句另有链话术）
_ECHO_MULTI = re.compile(r"[和与跟]|还有|然后|接着|顺便|并且|同时")


def echo_target(utterance: str, area: str = "") -> str:
    """用户原话 → 目标词。「打开办公室射灯」→「射灯」；拿不准返回 ""。永不抛。"""
    try:
        t = re.sub(r"[\s。，,！!？?~～]+", "", normalize_polite((utterance or "").strip()))
        for _ in range(3):
            prev = t
            t = _ECHO_TONE.sub("", _ECHO_TAIL.sub("", _ECHO_HEAD.sub(
                "", _ECHO_PREP.sub("", t, count=1), count=1)))
            if t == prev:
                break
        area = (area or "").strip()
        if area and area in t:
            t = t.replace(area, "", 1)
        t = re.sub(r"^(?:里面的?|里|内的?|的)+", "", t)
        t = _ECHO_TONE.sub("", t)
        if not (1 <= len(t) <= 8) or is_pronoun(t) or _ECHO_MULTI.search(t):
            return ""
        # 必须是实义名词（含汉字/字母/数字），且没被剥成动词残片
        return t if re.search(r"[\u4e00-\u9fffA-Za-z0-9]", t) else ""
    except Exception:  # noqa: BLE001 —— 话术层任何意外都不该伤语音链
        logger.exception("[执行] 目标词回显解析异常 → 沿用原话术")
        return ""


_INDETERMINATE_HINTS = (
    "timeout", "timed out", "超时", "connect", "connection", "连接",
    "network", "网络", "502", "503", "504", "500",
)

# 结果不确定时的唯一话术（文本判据与调用侧判据共用，见 zh_error 的 indeterminate）：
# 单点定义，免得两条通道各写一份、日后改一份就出现"同一个事实两种说法"。
_INDETERMINATE_SAY = ("这一步没拿到执行回执，设备可能已经动作了——"
                      "为防重复执行，我不自动再试；确认要再来一遍请再说一次")
# 集成侧 5xx 专用合成本（v1.1.36 复核③撞出的真冲突，两边都不能丢）：
# `intent_helper.py:48-56` 记着 HA 对 `vol.Invalid`（必填键缺失/值不合型）**直接炸
# HTTP 500**——请求根本没落到设备上，"没执行"是确定的；而 `ha_client.py:204-207`
# 把所有 5xx 一律标 indeterminate（状态码分不出"handler 受理前抛"与"执行中途断"）。
# 单选一边都会撒谎：只说不确定⇒丢了"重启/重载 HA Core"这条现场换来的可执行指引
# （「关闭」误诊三日悬案）；只说没执行⇒回到 v1.0.87 明令禁止的假确定。
# 故合成播：如实承认拿不到回执，同时给出该做的那一步。
_INDETERMINATE_SAY_INTEGRATION = (
    "这一步没拿到执行回执，设备可能已经动作了——为防重复执行，我不自动再试。"
    "如果反复出现，请在 Supervisor 重启（或重载）HA Core 再试一次")

def is_indeterminate(err: str) -> bool:
    """失败原因是否"结果不确定"：超时/连接断开/5xx——HA 侧可能已经执行，只是
    回执在路上丢了。这类失败**绝不能**让 LLM 拿原句复议重做（相对量动作会叠加
    第二遍），是"LLM 只做兜底、不与本地执行冲突"的关键判据。"""
    low = (err or "").lower()
    return any(h in low for h in _INDETERMINATE_HINTS)


# 链式分句真伪判定用（见 Executor._leg_truth）：只对"状态名就是 on/off/locked"的域判空操作。
# v1.1.17 复审补漏：慧尖自有意图名是 `TurnDeviceOn/Off`（fast_path.py:240 / agent.py），
# `HassTurnOn/Off` 是 klar/HA 内置那套——旧表只收后者，于是**字面表主形状（target 形）
# 一上来就被判据以"意图不认识"放行**，target 支在生产里等于死码。两族都收，并把锁族
# 纳入（锁的逐台 rows 是硬编码 success=True，intent_lock.py:85，只有快照能证伪）。
_LEG_DESIRED_STATE = {"HassTurnOn": ("on",), "HassTurnOff": ("off",),
                      "TurnDeviceOn": ("on",), "TurnDeviceOff": ("off",),
                      "HassLock": ("locked",), "HassUnlock": ("unlocked",)}
_LEG_NOOP_DOMAINS = {"light", "fan", "switch", "humidifier", "input_boolean", "lock"}
# 开合类意图的目标态按 action 取（v1.1.15 收口批）：ControlWindow 不进上表是因为
# 它的"要求状态"藏在参数里。只用于**查无此名/已在要求态**的证伪，空白 action（stop 等）
# 一律不判。
_LEG_WINDOW_DESIRED = {"open": ("open",), "close": ("closed",), "closed": ("closed",)}


# 「动作=上锁」的意图集（v1.1.29 复核 A1）：TurnDeviceOn×lock 与 HassLock/
# HassTurnOn 同义（集成 intent_turn.py:288 on=lock）——漏了它 ⇒ 上锁成功反报
# 「还没确认到已解锁」、真没锁上反被静默放行。TurnDeviceOff/HassTurnOff/
# HassToggle 在 lock 域都落 unlock（同文件 else 支）⇒ 不在此列。
_LOCK_WANT_LOCKED = ("HassLock", "HassTurnOn", "TurnDeviceOn")

# 「(区域)所有设备」白名单**之外**、但本身可开关的域——批量口令故意不碰、且必须在
# 播报里点名是哪一类（见 Executor._bulk_skipped_note）。只收"用户会以为也一起动了
# 就出事"的这几类；表外的域（遥控器、二进制传感器…）只报台数不举例，绝不编因果。
_KEPT_RISKY_SAY = {"lock": "门锁", "alarm_control_panel": "报警面板",
                   "camera": "摄像头", "scene": "场景", "script": "脚本",
                   "todo": "清单", "input_button": "输入按钮"}


def _area_bulk_slot(args: dict) -> bool:
    """target 是否为「区域 + 空名 + 域过滤」的**区域内批量**形（v1.2.10）。

    与 `pipeline._is_wholehouse_args` 同形判据，差别就在带区域：全屋形是
    「打开所有灯」，区域批量形是「关闭展厅所有灯」。只看 args 不看旗标——
    链里次腿的 flags 不随 extra_steps 传，判据必须对两条通道同形
    （同 v1.1.39 把"点名查无"上提到 args 层的理由）。永不抛。
    """
    try:
        for slot in ((args or {}).get("target") or []):
            if not isinstance(slot, dict) or not str(slot.get("area") or "").strip():
                continue
            devs = slot.get("devices")
            if not isinstance(devs, list) or not devs:
                continue
            if all(isinstance(d, dict) and not str(d.get("name") or "").strip()
                   and (d.get("domains") or []) for d in devs):
                return True
        return False
    except Exception:  # noqa: BLE001
        return False


def _bulk_area_prefix(args) -> str:
    """批量目标所属区域 → 播报前缀「办公室的 」（取第一个非空 area；都没有回空串）。

    空串是**故意的**：无区域的批量形（全屋「所有灯」）没有可点的房间名，
    播报退成「3 台本来就在要求的状态上」，绝不编一个区域出来。永不抛。
    """
    try:
        for slot in ((args or {}).get("target") or []):
            if isinstance(slot, dict):
                a = str(slot.get("area") or "").strip()
                if a:
                    return f"{a}的 "
        return ""
    except Exception:  # noqa: BLE001
        return ""


def _bulk_all_devices_slot(args: dict, flags=frozenset()) -> bool:
    """本次批量是否为"所有设备"口径。

    **旗标优先**（第七轮审计 B2）：旧判据是"域集 ⊇ 白名单"的集合相等——它同时
    是这条口径唯一的身份来源，于是「关闭**展厅**所有灯」这类**单域批量**只要
    表长出来恰好覆盖白名单就会误触发这条"还有多少台没动"的注，把"只关灯"念成
    "整个展厅还有一堆没动"（播报噪音＝对用户编了个不相干的因果）。t0 在
    `_area_bulk_target` 里产这条口径时已经打了 `FLAG_AREA_BULK`＋空名，旗标才
    是"这是设备面批量"的**权威身份**；域集判据降级为**旗标传不到时**（链里
    次腿不随 extra_steps 带 flags、旧回放、直呼 Executor 的测试）的兼容形状。
    只有它需要如实交代"还有哪些台不支持开关、没动"——用户点名「所有灯」时
    不提空调是正解，提了反而是噪音。永不抛。
    """
    try:
        wl = set(capability.BULK_TOGGLEABLE_DOMAINS)
        for slot in ((args or {}).get("target") or []):
            for d in ((slot or {}).get("devices") or []):
                # 空名是**设备面**的形状本身（「所有灯」这类具名批量带的是用户说的
                # 那个词），旗标只回答"这条是不是区域批量"。两件都得在：只看旗标会把
                # 「关闭办公室所有灯」也念成"还有多少台没动"，只看集合判据又会给
                # "具名批量的域集恰好铺满白名单"那种表漂移留误判面（B2 两个方向）。
                if str((d or {}).get("name") or "").strip():
                    continue
                if "area_bulk" in (flags or ()):
                    return True
                if set(str(x) for x in ((d or {}).get("domains") or [])) >= wl:
                    return True
        return False
    except Exception:  # noqa: BLE001
        return False


def _lock_domain_target(args: dict) -> bool:
    """目标是否为 lock 域（v1.1.19：锁确证按域判，不看意图名）。永不抛。"""
    try:
        raw = (args or {}).get("entity_id")
        eids = [raw] if isinstance(raw, str) else [
            e for e in (raw or []) if isinstance(e, str)]
        if any(str(e).split(".", 1)[0] == "lock" for e in eids):
            return True
        for slot in ((args or {}).get("target") or []):
            for d in ((slot or {}).get("devices") or []):
                if "lock" in ((d or {}).get("domains") or []):
                    return True
        return False
    except Exception:  # noqa: BLE001
        return False


def _leg_want(name: str, args: dict):
    """本步"要求的状态"集合；None＝该意图不判（口径见 _leg_truth 的 docstring）。"""
    if name == "ControlWindow":
        act = str((args or {}).get("action") or "").strip().lower()
        return _LEG_WINDOW_DESIRED.get(act)
    return _LEG_DESIRED_STATE.get(name)


class Executor:
    # v1.5.2（N2，1.5.1 现网实锤 21:47）：百分比语义族——这些 attribute 的**裸绝对值**
    # 合法量程是 0~100；越界形态（「亮度调到200」）在分发前如实拦下（见
    # _adjust_range_refuse）。temperature（℃）与 color_temperature（K）各有自己的
    # 量程、number 域逐实体不同——不在本表＝不判（判不准就不判，v1.1.15 纪律）。
    _PERCENT_ATTRS = frozenset({"brightness", "position", "fan_speed",
                                "humidity", "volume", "opacity"})

    def __init__(self, ha, settings=None):
        self.ha = ha
        self.settings = settings
        # 最近一次 run 的执行状态（pipeline 复议安全闸读它；永不作为业务返回值，
        # 免得动 run 的 (ok, speech) 契约把既有调用点/测试全推翻）。
        # v1.7.5：这里**直写实例槽**，不走 property——构造发生在装配任务自己的上下文里，
        # 经 property 会把这份"零轮"初值种进那条上下文的 ContextVar，此后任何**没在本任务跑过轮**
        # 的读方（面板/遥测/另一条 asyncio.run 腿）读到的就是这枚初值而不是最近一轮，
        # 恰好把 getter 的"没写过就回落实例槽"这条兜底路自己堵死（test_audit4_p2 的
        # indeterminate 钉实发：run_raw 之后从主上下文读到 __init__ 种的零轮桶）。
        self._last_run_store: dict = {"steps": 0, "applied": 0, "indeterminate": False}
        # 能力预检"整体放行"的分因闩锁（见 _capability_refuse）
        self._gate_blind_warned = False
        # 本轮"代打"留痕（收口批）：目标离线→同名改指过的 (设备名, 改指目标区域)，
        # 按轮复位，由 _named() 落到播报——绝不静默换设备（见 _repoint_offline_twin）。
        self._repointed: list[tuple[str, str]] = []

    @property
    def last_run(self) -> dict:
        """v1.7.5（并发轮互脏根修）：本槽过去是**实例级单点**，而 Executor 是进程单例——
        面板 execute（admin_api）、延时预约到期腿（pipeline._fire_delay 重入 handle）、
        真人轮三条腿可以并发进 run()，后写覆盖先写；pipeline 在 `await executor.run(plan)`
        **之后**才读 exec_risk ⇒ 读到的可能是别一轮的状态。后果落在"结果不确定就不许
        降级重放/LLM 复议"这道闸上（相对量被做第二遍、锁被多解一次），正是 v1.1.x 一族
        谎报里最贵的那类。与 _REPOINTED 同法按 asyncio 任务隔离：
          · 写：同时落本任务的 ContextVar 与实例槽；
          · 读：本任务写过就用本任务的，没写过（面板读"最近一轮"）回落实例槽＝旧语义；构造那一步因此**直写**实例槽（见 __init__），否则"零轮"初值会被种进
            装配任务自己的上下文，这条兜底路被它自己的构造堵死（v1.7.5 由 test_audit4_p2
            的 indeterminate 钉实发并修正）
        零调用点改动（run/run_raw 里那 9 处赋值语义不变）。
        """
        v = _LAST_RUN.get()
        return self._last_run_store if v is None else v

    @last_run.setter
    def last_run(self, st: dict) -> None:
        self._last_run_store = st
        _LAST_RUN.set(st)

    async def run_raw(self, plan: Plan) -> tuple[bool, dict]:
        """单步意图执行，返回 (success, 原始 result dict)——供列表类意图
        （HassListAutomations 等）读结构化数据。永不抛，失败也带回 error dict。"""
        try:
            result = await self.ha.handle_intent(plan.intent,
                                                 wire_args(plan.intent, plan.args))
        except Exception as e:
            logger.info("[执行raw] %s 异常: %s", plan.intent, e)
            self.last_run = {"steps": 1, "applied": 0,
                             "indeterminate": is_indeterminate(str(e))}
            return False, {"success": False, "error": str(e)[:120]}
        if not isinstance(result, dict):
            self.last_run = {"steps": 1, "applied": 0, "indeterminate": False}
            return False, {"success": False, "error": "bad response"}
        ok = bool(result.get("success"))
        self.last_run = {"steps": 1, "applied": 1 if ok else 0,
                         "indeterminate": False if ok else (
                             bool(result.get("indeterminate"))
                             or is_indeterminate(str(result.get("error")
                                                     or result.get("message") or "")))}
        return ok, result

    async def _capability_refuse(self, name: str, args: dict) -> Optional[str]:
        """v1.1.3 P0-2 只读预裁：拿本家实体真实能力判这条命令能不能成立。

        只拒不改写；拿不到候选实体（注册表未同步/无匹配）一律放行，让集成端
        按它自己的口径判——网关不越权凭空拒掉本来能做的动作。永不抛。

        v1.1.17 收口：**entity_id 形也进矩阵**。旧形态第一行 `tgt = args.get("target")`，
        不是 list 即 return None ⇒ 引擎 grounded 的腿整条从能力预裁旁边走过去
        （开关类由 _turn_gate 兜住，**属性能力**无人兜：纯 on/off 灯"调到 50%"照样下发）。
        与 _availability_refuse / _leg_truth_by_entity 同口径：候选按 eid 直取快照，
        取不到即放行。
        """
        try:
            tgt = (args or {}).get("target")
            has_tgt = isinstance(tgt, list) and bool(tgt)
            raw = (args or {}).get("entity_id")
            eids = [raw] if isinstance(raw, str) and "." in raw else [
                e for e in (raw or []) if isinstance(e, str) and "." in e]
            if not has_tgt and not eids:
                return None
            states = await self.ha.states()
            if not states:
                # 放行是对的（桥不通时拒=凭空少做），但放行意味着这条动作
                # **没过任何能力检查**。不留痕的话，v1.0.69 那类"假成功 +
                # ServiceNotSupported 风暴"会重新变成无迹可查。
                if not self._gate_blind_warned:
                    self._gate_blind_warned = True
                    logger.warning("[执行] HA 状态读空，本条及后续能力预检整体放行"
                                   "（未做能力检查）；reachable=%s last_error=%s",
                                   getattr(self.ha, "reachable", None),
                                   getattr(self.ha, "last_error", ""))
                return None
            self._gate_blind_warned = False
            if has_tgt:
                cands = capability.resolve_candidates(
                    states, getattr(self.ha, "_entity_area", {}) or {}, tgt)
            else:
                cands = [states[e] for e in eids if e in states]
            return capability.gate(name, args, cands)
        except Exception:  # noqa: BLE001 裁决故障=放行（宁多发一次，绝不少做）
            logger.exception("[执行] 能力预裁异常（放行）")
            return None

    async def _availability_refuse(self, name: str, args: dict) -> Optional[str]:
        """v1.1.7（办公室实锤 light.she_deng unavailable 谎报「客厅的灯关了」）：
        klar grounded entity_id 计划执行前查目标实体可用态。

        病灶：HA 对 unavailable 实体的 service call **照样回 success**（空操作），
        而 klar 直调走 call_service、结果无 per-entity `states`，_receipt 回落顶层
        success ⇒ 谎报成功。能力预裁（_capability_refuse）只看 target 形，对
        entity_id 形直接放行，罩不住这条。

        闸规则（保守，宁漏放不误拒，同 capability.py:116/201 纪律）：
          · 目标 entity_id **全部**在 states 快照里且**全部** state=='unavailable'
            → 如实失败；
          · 任一可用 / 目标不在快照（未知，快照可能不全）/ 快照空（桥不通）→ 放行；
          · 只认 'unavailable'（确证离线），不碰 'unknown'（推送实体未首 poll 瞬态）。
        永不抛。"""
        try:
            raw = (args or {}).get("entity_id")
            eids = [raw] if isinstance(raw, str) and "." in raw else [
                e for e in (raw or []) if isinstance(e, str) and "." in e]
            if not eids:
                return None
            states = await self.ha.states()
            if not states:
                return None                       # 桥不通/快照空：拒=凭空少做，放行
            present = [states[e] for e in eids if e in states]
            if not present:
                return None                       # 目标都不在快照=未知，不凭空拒
            if not all(str((e or {}).get("state")) == "unavailable" for e in present):
                return None                       # 有可用/未知台 → 放行（交 _receipt）
            nm = ""
            for e in present:
                nm = str(((e.get("attributes") or {}).get("friendly_name")) or "")
                if nm:
                    break
            what = f"「{nm}」" if nm else "目标设备"
            return f"{what}现在离线（不可用），这条没执行成，等它恢复再试"
        except Exception:  # noqa: BLE001 裁决故障=放行（宁多发一次，绝不少做）
            logger.exception("[执行] 可用态预裁异常（放行）")
            return None

    async def _offline_names(self, name: str, args: dict) -> list[str]:
        """本条**确证没动成**的那几台的点名（与 _availability_refuse 同口径：只认
        'unavailable'，'unknown'/不在快照一律不算）。

        病灶：可用态闸只在"**全部**离线"时拒答；「点名 3 台、2 台离线」是部分离线 ⇒
        闸放行 → 而 HA 对离线实体的 service call 照样回 success ⇒ 播报笼统成功，
        用户永远不知道那两台没动。这里把"哪几台没执行"在播报里点出来（只改播报，
        不改成败口径）。target 形与 entity_id 形都覆盖。

        v1.1.28 修「离线孪生污染播报」（192.168.1.91 实锤）：`light.she_deng`（客厅
        射灯，unavailable）与 `light.ban_gong_shi_she_deng`（办公室射灯）**同名**。
        说「打开射灯」时真机真正被 turn_on 的是办公室那台（事后复核 state=on），但旧
        口径把整个 target 按 name 重做一遍实体匹配，同名孪生因此被捞进来点名 ⇒
        播报成了「好的，「射灯」现在离线、这条没执行」——与事实相反。
        新口径（target 形）＝**逐个设备槽全票通过才算**：只有当用户点到的这一个名字
        在本家解析到的**所有**实体都确证 unavailable 时才点名（此时无论集成挑了哪一台，
        都确实没动成）；同名里只要还有一台可用 ⇒ 不许点名（那一台很可能才是真正被执行
        的一台；宁可不点，绝不把做成了说成没做）。**未点名的槽**（整区/纯域）不适用
        这条孪生规则——那里没有"按名重解析"这一步，区域+域本身就是真下发集合，其中
        确证离线的每一台照旧逐台点名（v1.1.17 原意）。entity_id 形仍按实际下发的
        entity_id 精确取（那本来就是"真下发集合"）。
        """
        try:
            raw = (args or {}).get("entity_id")
            eids = [raw] if isinstance(raw, str) and "." in raw else [
                e for e in (raw or []) if isinstance(e, str) and "." in e]
            states = await self.ha.states()
            if not states:
                return []
            out: list[str] = []
            if eids:
                for e in eids:
                    ent = states.get(e)
                    if isinstance(ent, dict) and str(ent.get("state")) == "unavailable":
                        nm = str(((ent.get("attributes") or {})
                                  .get("friendly_name")) or "").strip()
                        out.append(nm or str(e))
            else:
                tgt = (args or {}).get("target")
                if not isinstance(tgt, list) or not tgt:
                    return []
                entity_area = getattr(self.ha, "_entity_area", {}) or {}
                for slot in tgt:
                    if not isinstance(slot, dict):
                        continue
                    for dev in (slot.get("devices") or []):
                        if not isinstance(dev, dict):
                            continue
                        named = bool(str(dev.get("name") or "").strip())
                        # 逐个设备槽单独解析——同槽里其它可用设备不得替这台背书，
                        # 更不许被这台拖累（v1.1.28 孪生口径）
                        same = capability.resolve_candidates(
                            states, entity_area, [{**slot, "devices": [dev]}])
                        if not same:
                            continue                 # 这台查不到 ⇒ 无从点名
                        if named and not all(str((e or {}).get("state")) == "unavailable"
                                             for e in same):
                            continue                 # 点名了、同名还有可用的 ⇒ 不许点名（孪生）
                        # 未点名槽（整区/纯域）不适用孪生规则：区域+域本身就是真下发
                        # 集合，其中确证离线的每一台都没动成 ⇒ 照旧逐台点名（v1.1.17）。
                        for ent in same:
                            if not named and str((ent or {}).get("state")) != "unavailable":
                                continue
                            nm = str(((ent.get("attributes") or {})
                                      .get("friendly_name")) or "").strip()
                            if nm:
                                out.append(nm)
            return list(dict.fromkeys(out))
        except Exception:  # noqa: BLE001 判不了就不判（绝不凭空点名）
            logger.exception("[执行] 离线目标点名异常（不判）")
            return []

    async def _lock_unconfirmed(self, name: str, args: dict) -> list[str]:
        """锁命令发完后的**后置确证**（v1.1.17 复审补漏）：返回"还没到要求锁态"的点名串。

        病灶：锁族的逐台回执是硬编码 `success: True`（intent_lock.py:85）⇒ 只靠回执
        永远看不出"命令发了、锁没动"（本条之前只能靠快照判"本来就已经锁着"，那是
        **执行前**的前置判定）。这里在执行后强制刷一次状态做确证。

        纪律（宁可不点，绝不把做了说成没做）：
          · 只报**未确证**、不断言失败——锁状态可能滞后/正在动作（locking/unlocking），
            措辞是「还没确认到已上锁」，用户自己去面板核对即可；
          · 非 lock 域 / 目标不在快照 / 快照空 / 'unknown' 与中间态 / 任何异常
            → 一律当已确认（不打扰）；
          · 强制刷新失败 → 不判。
        """
        # v1.1.22：按 D7 语义判方向，不按意图名——klar 的 HassTurnOn×lock 落的是
        # `lock.lock`（:1002-1003，_KLAR_ECHO_LOCK 同为"上锁"），旧式非 HassLock
        # 一律取 "unlocked" ⇒ 上锁成功反报「还没确认到已解锁」。
        want = "locked" if name in _LOCK_WANT_LOCKED else "unlocked"
        try:
            rf = getattr(self.ha, "refresh_states", None)
            if rf is not None:
                await rf(force=True)
            # v1.1.38：本函数 docstring 承诺的「强制刷新失败 → 不判」此前同样落空——
            # `refresh_states` 失败从不抛，只把 `_states_ok` 置否并留着旧快照，
            # 下面 `states()` 读回的就是那份旧的 ⇒ 拿陈旧真值指控「还没确认到已解锁」。
            # 用客户端的具名原因 `states_stale()` 兑现承诺：非空=这次没读到，返回 []
            # （按本函数既有语义＝当已确认、不打扰，宁可不点名）。
            _st = getattr(self.ha, "states_stale", None)
            if _st is not None and str(_st() or ""):
                logger.info("[执行] 锁具确证读未成（%s）→ 不判", _st())
                return []
            states = await self.ha.states()
            if not states:
                return []
            raw = (args or {}).get("entity_id")
            eids = [raw] if isinstance(raw, str) and "." in raw else [
                e for e in (raw or []) if isinstance(e, str) and "." in e]
            if eids:
                ents = [states[e] for e in eids if e in states]
            else:
                tgt = (args or {}).get("target")
                if not isinstance(tgt, list) or not tgt:
                    return []
                ents = capability.resolve_candidates(
                    states, getattr(self.ha, "_entity_area", {}) or {}, tgt)
            if not ents:
                return []
            out: list[str] = []
            for ent in ents:
                eid = str((ent or {}).get("entity_id") or "")
                if eid.split(".", 1)[0] != "lock":
                    return []                       # 非锁域：本闸不管
                st = str((ent or {}).get("state"))
                if st not in ("locked", "unlocked"):
                    return []                       # 'unknown'/动作中/不可用：无从判
                if st != want:
                    nm = str(((ent.get("attributes") or {}).get("friendly_name"))
                             or eid).strip()
                    out.append(f"「{nm}」还没确认到{'已上锁' if want == 'locked' else '已解锁'}")
            return out
        except Exception:  # noqa: BLE001 确证故障=不打扰
            logger.exception("[执行] 锁后置确证异常（不判）")
            return []

    def _fanout_scope(self, args: dict):
        """本步"要在哪一块里展开、按什么挑台" → [(area, mode, domains)]，永不抛。

        10-24 复核 BUG-4：本闸首版只读 `args["area"]`，那是 **Hass 形**的位置；而
        `_TURN_FAMILY` 里明摆着还有自有开关意图（`TurnDeviceOn/TurnDeviceOff/ToggleDevice`，
        v1.0.90 因"降级通道不再复检、先拦下又谎报成功"特意补进族），它们的区域在
        `args["target"][].area`。族里一半成员走不到闸＝判据只覆盖一半——同仓每条同类判据
        （`_lock_domain_target`／`_bulk_area_prefix`／`_capability_refuse`）都读两个形状。

        mode 三档，**不是一档**（这是被 `test_p1_chain_first_leg_uses_own_clause` 抓出来的：
        第一版把"没带 domains"一律当成不限域，于是「打开客厅的灯」这种**具名批量**
        ——`devices:[{name:"灯"}]`、按名称包含回捞——被整区唯一性判据误拒，一条合法句被打死）：
          · "area"    整区展开（Hass 形；或自有形里既无域名也无域清单的槽）→ 两条判据都成立
          · "domains" 带域清单（v1.2.10「关闭展厅所有设备」走白名单域）→ 只判"清单自身含不可开关域"
          · "named"   只带名称约束（集成按同域＋名称包含回捞）→ **不预演**：我们复刻不出
                      那个匹配器，硬猜就会把合法句拒掉；这条形状的危险面由词法闸＋逐台能力闸守
        """
        out = []
        try:
            a = str((args or {}).get("area") or "").strip()
            if a:
                out.append((a, "area", frozenset()))
            for slot in ((args or {}).get("target") or []):
                if not isinstance(slot, dict):
                    continue
                sa = str(slot.get("area") or "").strip()
                if not sa:
                    continue
                devs = slot.get("devices")
                if not isinstance(devs, list) or not devs:
                    out.append((sa, "area", frozenset()))   # 没有 devices＝整区
                    continue
                doms = set()
                has_name = has_dom = loose = False
                for d in devs:
                    if not isinstance(d, dict):
                        loose = True
                        continue
                    nm = str(d.get("name") or "").strip()
                    dd = d.get("domains") or []
                    if nm:
                        has_name = True
                    if dd:
                        has_dom = True
                        doms.update(str(x) for x in dd)
                    if not nm and not dd:
                        loose = True               # 既没名字也没域清单＝不限
                if loose:
                    out.append((sa, "area", frozenset()))
                elif has_dom:
                    out.append((sa, "domains", frozenset(doms)))
                elif has_name:
                    out.append((sa, "named", frozenset()))
                else:
                    out.append((sa, "area", frozenset()))
        except Exception:  # noqa: BLE001 取范围失败＝不判（宁漏不误伤）
            return []
        return out

    async def _area_fanout_refuse(self, name: str, args: dict) -> str | None:
        """None=放行；str=必须如实失败的播报正文（与 `_turn_gate` 同一句话，两处不各写一份）。

        v1.7.5（`_turn_gate` 里那条"已知残留缺口"的正解，代码自述"纯词法判据修不了它"）：
        开关族意图**没有 entity_id** 时 HA core 会把整个区域的 exposed 实体展开逐个 turn_on
        ⇒ 传感器/按钮/媒体播放器被硬喂成错误风暴、窗没动却播"开了"。词法闸只拦"话里带窗型词"
        那一类，而 ASR 把「推拉窗」听成「推纱窗」时会被自家"先剔纱窗再找窗"洗成无窗句
        （现网 10:26 复现过），所以正解只能是**拿状态缓存在扇出前预演一遍**。

        判据按 `_fanout_scope` 的三档形状分别成立（10-24 复核 BUG-4/5 定稿）：
          · "area"：区域内存在不支持 turn_on/toggle 的域 → 拒；可开关台数不唯一 → 拒。
          · "domains"：只在**清单自身**含非可开关域时拒；清单内多台是用户明说的批量语义，
            **不许**用唯一性判据拒（那是 v1.2.10 的合法句）。
          · "named"：不预演（复刻不出集成的名称匹配器）。
          · 前两档都保留：该区域在状态缓存里**一个都没匹配上**（matched==0）→ 不拒。
            10-24 复核 BUG-5：旧实现用 `toggleable == 0` 当"没看见"，于是全传感器区域
            被当成不认识而放行——那恰是第一条要拒的形态。"没看见"是 matched==0，
            与可开关台数无关。
        永不抛（异常=放行＝回到今天的行为，不会因为这道新闸多出故障）。
        """
        try:
            if name not in self._TURN_FAMILY:
                return None
            raw = (args or {}).get("entity_id")
            eids = ([raw] if isinstance(raw, str) and "." in raw else
                    [e for e in (raw or []) if isinstance(e, str) and "." in e])
            if eids:
                return None          # 已点到台：逐台能力闸负责，不在本闸范围
            scope = self._fanout_scope(args)
            if not scope:
                return None
            area_map = getattr(self.ha, "_entity_area", {}) or {}
            if not area_map:
                return None          # 区域表还没同步：看不见就不拒（见 docstring 末条）
            states = await self.ha.states()
            if not states:
                return None
            for area, mode, doms in scope:
                if mode == "named":
                    continue
                matched = unsupported = toggleable = 0
                for eid in states:
                    if not isinstance(eid, str) or "." not in eid:
                        continue
                    if str(area_map.get(eid) or "").strip() != area:
                        continue
                    dom = eid.split(".", 1)[0]
                    if doms and dom not in doms:
                        continue     # 带域清单：清单外的实体不会被这条碰到
                    matched += 1
                    if dom in self._UNTOGGLEABLE_DOMAINS:
                        unsupported += 1
                    else:
                        toggleable += 1
                if matched == 0:
                    continue         # 真不认识这块（或清单与本区域无交集）：不拒
                why = None
                if unsupported:
                    why = "unsupported"
                elif mode == "area" and toggleable != 1:
                    why = "ambiguous"  # 唯一性只判"整区冒按"那一档
                if why:
                    logger.info("[执行] 区域扇出预演拦下 area=%s（%s：可见 %d 台、可开关 %d 台、"
                                "不支持 %d 类、档=%s、域清单=%s）",
                                area, why, matched, toggleable, unsupported, mode,
                                "不限" if not doms else "+".join(sorted(doms)))
                    return ("没有把握找到要开关的设备，不敢把整屋设备冒按；"
                            "是窗户的话请带上完整窗型名称")
            return None
        except Exception:
            logger.exception("[执行] 区域扇出预演异常（按放行处理，不新增故障面）")
            return None

    async def _repoint_offline_twin(self, args: dict) -> None:
        """v1.1.15（办公 .91 实锤 D4）：目标确证离线时，先改指**同名同域且唯一可用**
        的那一台，而不是直接回「"射灯"现在离线（不可用）」。

        现场：「打开客厅的灯」/「打开床头灯」/「把客厅的灯关掉」三条都被 klar 落到
        `light.she_deng`——一条已离线、friendly_name 恰好也叫"射灯"的孪生实体；而真正
        可用的 `light.ban_gong_shi_she_deng` 同名就在旁边。v1.1.7 的闸如实报了离线，
        话是**真话**，但用户听到的是"这机器坏了/我的灯不受控"，实际是**选错了台**：
        klar 的家快照里根本没有 state 字段（`snapshot.rs:59-83`），它无从避开离线实体。

        判据保守到不发虚：只认 `friendly_name` **全等** + 同域 + **恰好一台**可用；
        两台以上同名、名字缺失、快照里没有可用台 → 一律不动，交回闸如实说。
        永不抛、永不阻断（异常=原样继续）。

        v1.6.8 刀13（现网 1.6.6/1.6.7 实锤）：**两侧区域都已知而不同 ⇒ 不改指**。
        现场：「打开客厅灯」被 klar 落到离线的 `light.she_deng`（展厅），而唯一同名
        可用台是 `light.ban_gong_shi_she_deng`（办公室）⇒ 旧判据三条全满足，于是
        **客厅的话点亮了办公室的灯**（回执带"已改指…在办公室"，话是真话，动的是别间）。
        v1.1.15 立这条时的现场同样是"客厅的灯→办公室那台"，当时把它当"救回一次执行"，
        代价是用户以为动的是自己说的那间——与本仓"宁可如实失败，绝不 area 扇出/谎报成功"
        （见 run() 里能力闸那条注）相反，故收成同区才换。
        区域**未知**那一半 10-24 曾判成"同一缺陷的第二半"并动手收紧，**盘上有反证 ⇒ 已回退**：
        v1.1.15/v1.1.17 把这条口径写得很明白——"那不是猜台（同名全等＋同域＋恰好一台仍是硬
        条件），而跨区才是确证的错"，且改指成功时播报**点名改指目标所在区域**（"在办公室"），
        用户听得到动的是哪一间。收紧之后 `test_repoint_note_names_the_area` 那台离线灯不再被救回、
        而这正是该功能被造出来的那个现场 ⇒ 这条属**已披露的权衡**，不是谎报族。
        留这一注是为了下一次再审别再同一处来回改：要动它，得先给出"披露了区域仍被误动"的现场证据。
        """
        try:
            raw = (args or {}).get("entity_id")
            eids = [raw] if isinstance(raw, str) and "." in raw else [
                e for e in (raw or []) if isinstance(e, str) and "." in e]
            if not eids:
                return
            states = await self.ha.states()
            if not states:
                return
            area_map = getattr(self.ha, "_entity_area", {}) or {}
            fixed = {}
            for eid in eids:
                ent = states.get(eid)
                if not isinstance(ent, dict) or str(ent.get("state")) != "unavailable":
                    continue
                nm = str(((ent.get("attributes") or {}).get("friendly_name")) or "").strip()
                dom = str(eid).split(".", 1)[0]
                if not nm:
                    continue
                # 改指目标必须**确证可用**：'unavailable' 与 'unknown' 都排除
                # （'unknown'=未首 poll 的瞬态，与 _availability_refuse 不碰它的口径一致），
                # 且 friendly_name 全等、同域。
                cands = [o for o, oe in states.items()
                         if isinstance(oe, dict) and o != eid and o.startswith(dom + ".")
                         and str(oe.get("state")) not in ("unavailable", "unknown")
                         and str(((oe.get("attributes") or {}).get("friendly_name")) or "").strip() == nm]
                # 刀13：只在"两侧区域都已知"时施加同区约束——未知区域不参与判断（不因此改判），
                # 已知跨区则剔除该候选；筛后仍"恰好一台"才改指（两台同名依旧不猜）。
                a_old = str(area_map.get(eid) or "").strip()
                if a_old:
                    cands = [c for c in cands
                             if (a_new := str(area_map.get(c) or "").strip()) in ("", a_old)]
                if len(cands) == 1:
                    fixed[eid] = (cands[0], nm)
            if not fixed:
                return
            for old, (new, nm) in fixed.items():
                if isinstance(raw, str):
                    args["entity_id"] = new
                else:
                    args["entity_id"] = [new if e == old else e for e in (args.get("entity_id") or [])]
                rec = (nm, str(area_map.get(new) or "").strip())
                bucket = _REPOINTED.get()
                if bucket is None:
                    bucket = self._repointed     # 桶缺席（直接调用本方法）=旧口径
                if rec not in bucket:
                    bucket.append(rec)
                logger.info("[执行] 目标离线·同名改指 %s → %s（%s%s）", old, new, nm,
                            f"·{rec[1]}" if rec[1] else "")
        except Exception:  # noqa: BLE001 改指故障=不改（闸仍在后面兜底）
            logger.exception("[执行] 离线同名改指异常（不动目标）")

    async def _leg_truth_confirmed(self, name: str, args: dict) -> tuple[str, str]:
        """判"空操作"前要**确证读**一次状态（v1.1.17 复审补漏，实测复现）。

        病灶：`states()` 是 TTL 缓存（ha_client.refresh_states 默认 5s 且不回灌
        执行后果），而 `_leg_truth` 是**执行前**判的 ⇒ 同一 Executor 连发两条时，
        第二条读到的还是第一条之前的旧值：「打开台灯」(off→on 真落地) 后立刻
        「关闭台灯」，判据看到 off 就宣告"台灯本来就在要求的状态上"——把**真做了的
        那条**说成没做，正是本仓"绝不把做了说成没做"的红线反面（我 1.1.16/17 把判据
        从链放宽到单步、又补了 TurnDevice 族之后才够得到）。

        代价与边界：只在**要指控空操作**这条可疑路径上强制刷一次（正常口令零新增
        网络开销，由开销钉把住）；刷完仍成立才点名，刷不动/异常则不判（保守）。
        """
        kind, label = await self._leg_truth(name, args)
        if kind != "noop":
            return kind, label
        try:
            rf = getattr(self.ha, "refresh_states", None)
            if rf is None:
                return "", ""
            await rf(force=True)
        except Exception:  # noqa: BLE001 确证读失败=不指控（宁可不点名）
            logger.exception("[执行] 空操作确证读失败（不点名）")
            return "", ""
        # v1.1.38（外部审计复现成立·P1）：上面那条 except 是**死码**——
        # `ha_client.refresh_states` 从不抛：非 200 支（令牌过期 401/403、
        # Supervisor 抖 500/502）与 except 支都只置 `_states_ok=False` 后正常返回，
        # 并**原样保留旧 `_states`**（core/ha_client.py:258-292）。于是"刷失败"与
        # "刷成功"在调用点上同形，紧跟着的第二次 `_leg_truth` 经 `states()` 读回
        # **同一份陈旧快照**照判 noop ⇒ 把"无从判断"播成确定的
        # 「『台灯』本来就在要求的状态上」（做了说成没做，本仓红线反面）。
        # 客户端早备好了具名原因 `states_stale()`（v1.1.32 为"读取失败"加的），
        # 这一支第一次真正用上它：非空=这次确证读没成，不指控。
        try:
            _st = getattr(self.ha, "states_stale", None)
            if _st is not None and str(_st() or ""):
                logger.info("[执行] 空操作确证读未成（%s）→ 不点名", _st())
                return "", ""
        except Exception:                                       # noqa: BLE001
            return "", ""
        return await self._leg_truth(name, args)

    async def _leg_truth(self, name: str, args: dict) -> tuple[str, str]:
        """v1.1.15（办公 .91 实锤 D2）：链式分句"这一条到底成不成立"。

        现场：「打开办公室射灯和打开床头灯」回了"好的，都办妥了"，而 HA 侧**零状态
        变化**——第一条是对已开着的灯做开（HA 照样回 success 的空操作），第二台的
        设备名在这屋里根本不存在。顶层 success 罩不住这两种（`_receipt` 只在 result
        带 per-entity `states` 时才计数，见 :366-367 自己的注释）。

        返回 ("", "")＝无从证伪（快照空/认不出域/非开关族，一律不猜）；
        ("missing", 名)＝本家快照里查不到这个设备名；
        ("noop", 名)＝目标当前已全部处在指令要求的状态上。
        只读、永不抛。
        """
        try:
            want = _leg_want(name, args)
            tgt = (args or {}).get("target")
            has_tgt = isinstance(tgt, list) and bool(tgt)
            if want is None or (not has_tgt and not (args or {}).get("entity_id")):
                return "", ""
            states = await self.ha.states()
            if not states:
                return "", ""                       # 快照空＝无从判，绝不凭空改名话术
            if not has_tgt:
                # v1.1.15 E1：只有 entity_id 的分句（klar grounded 腿）过去在这里
                # 恒返回"无从证伪"——14:04 那条混形链的第二腿正是这一形制，
                # 于是 D2 的点名对新加的直调路完全不设防。走专用判据。
                return self._leg_truth_by_entity(want, args, states)
            area_map = getattr(self.ha, "_entity_area", {}) or {}
            # 区域表护栏（收口批）：区域表来自注册表刷新（ha_client._entity_area），
            # 桥不通/未首刷时为空；而 resolve_candidates 对**句带区域**的槽在区域表
            # 为空时恒返 []（实测）⇒ 会把屋里真有的设备说成"没找到"。区域都认不出
            # 的时候，"查无此名"无从判——宁可不点名。
            want_areas = {str((s or {}).get("area") or "").strip()
                          for s in tgt if isinstance(s, dict)}
            want_areas.discard("")
            if want_areas and not want_areas.issubset(set(area_map.values())):
                return "", ""
            cands = capability.resolve_candidates(states, area_map, tgt)
            names = [str((d or {}).get("name") or "").strip()
                     for slot in tgt for d in (slot.get("devices") or [{}])]
            names = [n for n in names if n]
            if not cands:
                if not names:
                    return "", ""
                # HA 别名（{eid: [改名/原名/别名]}，ha_client._entity_alias）：本仓快照
                # 里只有 friendly_name，按名字查候选对别名句恒空——那不是"查无此名"。
                # 按 eid 补一次真判（用户明明说对了名字，绝不能报"没找到"）。
                cands = self._alias_candidates(states, names)
            if not cands:
                if not names:
                    return "", ""
                # "此区没有"≠"屋里没有"（收口批反向判据）：区域表是注册表快照
                # （ha_client._entity_area，可能陈旧/不全），resolve_candidates 按
                # (名字, 区域, 域提示) 三重过滤 ⇒ 过滤空不代表查无此名。名字在快照里
                # 别处存在（换区域或换域）时一律不点名——把"有"说成"没找到"是红线；
                # 真实的"此区没有"口径由能力闸/可用态闸承担，不靠这句话术。
                anywhere = [{"devices": [{"name": (d or {}).get("name"), "domains": []}
                                         for d in ((s or {}).get("devices") or [])]}
                            for s in tgt if isinstance(s, dict)]
                if capability.resolve_candidates(states, {}, anywhere):
                    return "", ""
                # v1.2.10（线上 v1.2.9 实锤 2026-10-08 17:21:01）：裸窗泛称不是设备名。
                # 执行面（intent_window_control 的 `is_bare_window_name` 分支）把
                # 「窗户/窗/窗子」刻意升级成"本区域全部窗"的**按钮按压**，从不按名字
                # 匹配实体；判据面按 friendly_name 子串查证据必空（展厅那三扇叫
                # 「悬窗 开窗器」）⇒ 真关了三扇窗却被播成「窗户」我没找到。判据对
                # "执行面按类别展开"的词没有证伪权——剔除后无可点名的名字就不判。
                # 具名窗型（推拉窗）与带修饰段的真名字（会飞的窗）不在豁免面内，
                # 「点名查无」那条红线原样保留。
                named = [n for n in names
                         if not capability.is_generic_window_name(n)]
                if not named:
                    return "", ""
                return "missing", "、".join(named)
            # 空操作判定只对"状态名就是 on/off"的域成立；cover/climate/media_player
            # 等状态词不同（open/closed、hvac_action…），一律不判，宁可不点名。
            if any(str(eid).split(".", 1)[0] not in _LEG_NOOP_DOMAINS
                   for eid in (c[0] if isinstance(c, tuple) else c.get("entity_id") or "" for c in cands)):
                return "", ""
            cur = {str((e or {}).get("state")) for e in cands}
            if cur and cur.issubset(want):
                # v1.2.10 点名材料三级取第一个能用的：**解析到的真体名 → 用户说的词 →
                # 区域+N 台**。只念用户自己的词会播成「「灯」本来就在要求的状态上」
                # （声学链实测），而真体名「射灯」才是这条命令实际涉及的那台；
                # 纯批量形（「所有设备」，name=""）没有可比名字，按台数说——
                # 绝不退到 entity_id（机器名进 TTS 是纯噪音，E1 对 entity_id 形同口径）。
                if names:
                    real = [str(((c or {}).get("attributes") or {})
                                .get("friendly_name") or "").strip() for c in cands]
                    label = "、".join([r for r in real if r][:3]) or "、".join(names)
                else:
                    label = f"{_bulk_area_prefix(args)}{self._cand_devices(cands)} 台"
                return "noop", label
            return "", ""
        except Exception:  # noqa: BLE001 判不了就不判（话术退回既有口径）
            logger.exception("[执行] 分句真伪判定异常（不判）")
            return "", ""

    @staticmethod
    def _leg_truth_by_entity(want: tuple, args: dict, states: dict) -> tuple[str, str]:
        """entity_id 形分句的真伪判据（v1.1.15 E1，只读、永不抛）。

        只判两形，与 target 形同一口径：
          · 快照非空却查无此台 → ("missing", "")（**不给名字**：entity_id 念进播报
            只是噪音，由调用方按数量如实说"找不到对应的设备"）；
          · 目标全部已在指令要求的状态上 → ("noop", friendly_name)；
        一律不判的：非 on/off 域（cover/climate… 状态词不同）、'unknown'
        （未首 poll 的瞬态，同 _availability_refuse 的口径）、没有一台能定名。
        """
        raw = (args or {}).get("entity_id")
        eids = [raw] if isinstance(raw, str) and "." in raw else [
            e for e in (raw or []) if isinstance(e, str) and "." in e]
        if not eids:
            return "", ""
        # v1.1.17 收口：缺台判定**先于**域闸——与 target 形同序（那边 missing 也在域闸
        # 之前）。旧序下 cover/climate 腿根本走不到这段，同一条"快照里没这台"的事实，
        # entity_id 形静默成功、target 形点名，两条路两种口径。
        # 域闸仍只管"空操作"：非 on/off 域状态词不同（open/closed、hvac_action…），
        # 一律不判 noop，防把"开到头"说成没动。
        if any(e not in states for e in eids):
            return "missing", ""
        if any(str(e).split(".", 1)[0] not in _LEG_NOOP_DOMAINS for e in eids):
            return "", ""
        rows, nm = [], ""
        for e in eids:
            ent = states[e] or {}
            st = str(ent.get("state"))
            if st == "unknown":
                return "", ""                   # 瞬态＝无从判，宁可不点名
            rows.append(st)
            nm = nm or str(((ent.get("attributes") or {}).get("friendly_name")) or "").strip()
        if rows and all(r in want for r in rows):
            return "noop", (nm or "")
        return "", ""

    def _named(self, ok: bool, reply: str) -> tuple[bool, str]:
        """把本轮的"代打"留痕落进播报（收口批，run 的唯一出口）。

        措辞只陈述**目标替换**这件事（"离线 / 已改指同名的另一台"），不陈述成败——
        失败支的"抱歉"照旧由本句给出，注不得替它宣称办妥。按 run 复位，
        上一句的留痕不得粘到下一句。
        v1.1.17：改指目标有区域时一并念出（同名两台靠名字分不出房间，不报区域
        等于让用户以为动的是他说的那间）；区域未知则不加，绝不编。
        第四轮审计 P1：读**本轮任务**的桶（run() 置入）——旧形读共享表，
        并发会话互相复位/串写（A 轮播报带上 B 轮的注）。
        """
        notes = _REPOINTED.get()
        if notes is None:
            notes = self._repointed          # 桶缺席（测试直接调本方法）=旧口径
        if not notes:
            return ok, reply
        segs = []
        for nm, area in dict.fromkeys(notes):
            segs.append(f"「{nm}」离线，已改指同名的另一台" + (f"，在{area}" if area else ""))
        note = "（注：" + "；".join(segs) + "）"
        return ok, (reply.rstrip() + note if reply else note)

    def _alias_candidates(self, states: dict, names: list[str]) -> list:
        """按 HA 别名/改名把用户说的名字还原成实体（v1.1.15 收口批，只读、永不抛）。

        `states` 只有 friendly_name；别名在注册表（`ha_client._entity_alias`，
        {eid: [改名后的 name, original_name, …aliases]}）里。用户说的是别名时，
        按名字查候选恒空，若不还原就会把"说对了名字"报成"没找到"。
        返回与 `capability.resolve_candidates` 同形的实体行（entity_id/state/attributes）。
        """
        try:
            amap = getattr(self.ha, "_entity_alias", {}) or {}
            if not amap:
                return []
            want = {str(n).strip() for n in names if str(n).strip()}
            out = []
            for eid, als in amap.items():
                ent = states.get(eid)
                if not isinstance(ent, dict):
                    continue
                if any(str(a).strip() in want for a in (als or [])):
                    out.append(ent)
            return out
        except Exception:  # noqa: BLE001 还原故障＝按"无候选"走原判据（不阻断）
            logger.exception("[执行] 别名候选还原异常（不判）")
            return []

    def _bulk_area_view(self, states: dict, area: str) -> dict:
        """本区域批量面的**同源**视图（同步读已缓存快照 ⇒ 零新增网络）。

        为什么 core 也要有一份：折叠发生在集成侧，而播报的数字算在 core 侧——
        两边判据不同源就会各说各话（本仓"同类洞只修一边""一条链两个时钟"的教训）：
        · `collapse`：集成侧 `_build_entities_for_item` **只在整组跨 >1 域时**才按设备折叠；
          core 若无条件按"每台只留一条"算功能位，就会把真动过的通道播成"没跟着动"。
        · `sat_devices`：卫星＝本集成平台实体所在的**整台设备**（不是逐条域）。逐域判会漏：
          卫星的 `assist_satellite.*`/音量 `number.*` 既不在可开关白名单、也不在
          "不支持开关"里 ⇒ 被塞进"为防误动没碰的一台"，凭空给客户多报一台设备。
        快照不可用（空表）⇒ `collapse=False`＋空表，调用方退回保守口径，绝不编数。
        """
        wl = set(capability.BULK_TOGGLEABLE_DOMAINS)
        area_map = getattr(self.ha, "_entity_area", {}) or {}
        plat = getattr(self.ha, "_entity_platform", {}) or {}
        dev_map = getattr(self.ha, "_entity_device", {}) or {}
        in_area = [e for e in (states or {}) if area_map.get(e) == area]
        dev_of = {e: (dev_map.get(e) or f"@{e}") for e in in_area}
        # v3.0.6：除 platform=huijian_ai 外，接住 HAClient 从设备注册表
        # via_device 连通树认出的整套卫星自有设备（MA 给卫星另建的播放器是
        # 另一台 device，单看 platform 抓不到它）。
        try:
            satellite_devices = set(
                getattr(self.ha, "_satellite_device_ids", set()) or set())
        except Exception:  # noqa: BLE001 - 旧替身/取不到：退回平台判据
            satellite_devices = set()
        sat = {dev_of[e] for e in in_area
               if plat.get(e) == capability.BULK_SELF_PLATFORM
               or dev_of[e] in satellite_devices}
        bulk = [e for e in in_area
                if str(e).split(".", 1)[0] in wl and dev_of[e] not in sat]
        doms = {str(e).split(".", 1)[0] for e in bulk}
        groups: dict = {}
        for e in bulk:
            groups[dev_of[e]] = groups.get(dev_of[e], 0) + 1
        _unzoned = self._bulk_unzoned_shadow(states, area, wl, area_map,
                                             dev_map, sat)
        return {"collapse": len(doms) > 1, "sat_devices": sat, "dev_of": dev_of,
                "groups": groups, "unzoned": _unzoned, "touched_area": bool(bulk)}

    def _bulk_unzoned_shadow(self, states: dict, area: str, wl: set,
                             area_map: dict, dev_map: dict, sat: set) -> list[str]:
        """本区域批量面上"整台没登记区域"的候选（core 侧视图，v1.2.11）。

        与集成侧 `find_bulk_entities_by_area` 的 tier 2 同判据的**近似**：域在白名单、
        `_entity_area` 取不到归属（含设备层继承）、友好名里没有**别的**注册区域名
        （有就是确凿别区，本来就该静默不动）。core 侧拿不到设备显示名，所以只在
        友好名上找区域词 ⇒ 只会**少数**不会多数；最终是否真"没跟着动"由调用方拿
        **回执**再减一次（集成侧才是执行权威）。永不抛。
        """
        try:
            other = [str(n) for n in (getattr(self.ha, "_areas", {}) or {}).values()
                     if n and str(n) != area]
            out: list[str] = []
            for eid, ent in (states or {}).items():
                if area_map.get(eid) or str(eid).split(".", 1)[0] not in wl:
                    continue
                if (dev_map.get(eid) or f"@{eid}") in sat:
                    continue
                fn = str(((ent or {}).get("attributes") or {})
                         .get("friendly_name") or "") or str(eid)
                if any(o and o in fn for o in other):
                    continue
                out.append(str(eid))
            return out
        except Exception:  # noqa: BLE001
            return []

    def _bulk_dev_count(self, targets: list) -> int:
        """回执行了台数（一台三路开关模块的三条通道＝1 台）。

        行数≠台数：集成侧 `control_targets` 是按 area+name 去重的**实体**行。
        拿不到 entity_id（旧集成/窗侧回执形制）或表里没这条 ⇒ 回 0，调用方退回
        按行数（＝现版行为，绝不因为"数不出设备"而把 3 台念成 1 台）。
        """
        dev_map = getattr(self.ha, "_entity_device", {}) or {}
        devs: set = set()
        for t in targets or []:
            eid = str(t.get("entity_id") or "") if isinstance(t, dict) else ""
            if not eid:
                return 0
            devs.add(dev_map.get(eid) or (t.get("name") if isinstance(t, dict) else "")
                     or eid)
        return len(devs)

    def _cand_devices(self, cands: list) -> int:
        """core 侧候选（两种形制：HA state 行 dict 与 `(entity_id, …)` 元组）的台数。
        任一条拿不到 entity_id ⇒ 退回条数＝现版行为，不猜。"""
        rows = []
        for c in cands or []:
            if isinstance(c, dict):
                rows.append({"entity_id": c.get("entity_id") or ""})
            elif isinstance(c, (tuple, list)) and c:
                rows.append({"entity_id": str(c[0] or "")})
            else:
                return len(cands or [])
        return self._bulk_dev_count(rows) or len(cands or [])

    async def _bulk_skipped_note(self, args: dict, result=None) -> str:
        """「(区域)所有设备」没碰到的部分，分因如实报（v1.2.10 用户拍板口径）。

        · **功能位**：同一台设备名下、被"只动电源位"折叠掉的那些条（空调的
          ECO/上下摆风/辅热/干燥/睡眠/提示音…）——本体关了不等于它们也关了，
          用户说的是"所有设备"，这些条没动就要认账；
        · **不支持开关**：域在 `capability.UNTOGGLEABLE_DOMAINS`（传感器/按钮/数值/
          选择器这类设备零件，HA 语义里根本没有 turn_on 动作）；
        · **为防误动没碰**：域可开关但不在批量白名单里（门锁、报警面板、场景…）——
          这一档必须说出来：一道口令悄悄跳过门锁不报，等于让他以为门也一起锁上了。
        · **语音卫星自身**：集成侧已从批量面摘掉（防自杀式静音），注里也要认账。
        单位口径：**「台」只用于设备**（后两档按 device_id 归堆再数），零件与功能位
        用「个」——集成侧折叠后回执那句"2 台"是**设备**，这里若继续按实体数，
        办公室会念成"2 台都关了，另有 16 台没动"（真机 2 台设备挂 27 条实体），
        等于凭空多出 14 台客户没有的设备。
        快照走 TTL 缓存、本轮判据已经读过 ⇒ 零新增网络。数不出来 ⇒ 空串（绝不编数）。
        """
        try:
            slot = next((s for s in ((args or {}).get("target") or [])
                         if isinstance(s, dict) and str(s.get("area") or "").strip()),
                        None)
            if slot is None:
                return ""
            area = str(slot.get("area") or "").strip()
            states = await self.ha.states()
            if not states:
                return ""
            view = self._bulk_area_view(states, area)
            dev_of, sat = view["dev_of"], view["sat_devices"]
            wl = set(capability.BULK_TOGGLEABLE_DOMAINS)
            unsupport = 0
            kept_devs: set = set()
            kept_domains = set()
            for eid in states:
                dev = dev_of.get(eid)
                if dev is None or dev in sat:
                    # 不在本区域 / 是语音卫星那台设备——卫星的 assist_satellite/音量 number
                    # 既不在白名单也不在"不支持开关"里，逐域判会把整台卫星塞进
                    # "为防误动没碰的一台"，凭空给客户多报一台设备（v1.2.10 对抗复核 A4）。
                    continue
                dom = str(eid).split(".", 1)[0]
                if dom in capability.UNTOGGLEABLE_DOMAINS:
                    unsupport += 1
                elif dom not in wl:
                    kept_devs.add(dev)
                    kept_domains.add(dom)
            own_devs = sat
            # 折叠判据与集成侧同源：**单域那一摊每条通道都会被真动**，此时按
            # "每台只留一条"算 extras 就是把动过的说成"没跟着动"（对抗复核 A3）。
            extras = (sum(n - 1 for n in view["groups"].values())
                      if view["collapse"] else 0)
            segs = []
            if extras:
                segs.append(f"{extras} 个功能位")
            if unsupport:
                segs.append(f"{unsupport} 个不支持开关")
            if kept_devs:
                # 「（门锁这类）」只在**真是那几个域**时才写——写死一个例子会在
                # "其实是一台遥控器"的家里播成"门锁没动"，那是编出来的因果。
                say = "、".join(_KEPT_RISKY_SAY[d] for d in sorted(kept_domains)
                                if d in _KEPT_RISKY_SAY)
                segs.append(f"{len(kept_devs)} 台"
                            + (f"（{say}这类）" if say else "") + "为防误动")
            if own_devs:
                # 防自杀式静音：卫星的麦克风开关/媒体播放器都在可开关域里，客户把它
                # 登记在房间里的话，「所有设备」就会把它自己关掉——下一句再没人听得见。
                segs.append(f"{len(own_devs)} 台是语音卫星自身")
            tail = ("另有 " + "、".join(segs) + "，都没动") if segs else ""
            # v1.2.11：批量面按**区域证据**展开后，"没登记房间"的那一批要么被
            # 兜底一起动了、要么被区域实锤遮掉——两种都必须说出来（判据见
            # `_bulk_unzoned_segs`）。静默处理＝拿一句「已关闭」替一份残缺的
            # 注册表背书，正是本仓"半假成功/静默跳过"那条老账的形状。
            parts = self._bulk_unzoned_segs(args, result, states, view)
            if tail:
                parts.append(tail)
            return "；".join(parts)
        except Exception:  # noqa: BLE001 数不出来就不说，绝不编
            return ""

    def _bulk_unzoned_segs(self, args: dict, result, states: dict,
                           view: Optional[dict] = None) -> list[str]:
        """批量面里"整台没登记区域、却被一起动了"的设备，点名说给用户（v1.2.11）。

        执行面（`intent_window_const.find_bulk_entities_by_area`）按**区域证据**收
        集成侧 `find_bulk_entities_by_area` 按**区域证据**三档选实体，与窗控同一条
        纪律：本房间有区域实锤 ⇒ 只动实锤；一条实锤都没有 ⇒ 才把"整台没挂区域"的
        候选兜底放行。两种结果都必须说出来——不说就是拿一句「已关闭」替一份残缺的
        注册表背书（本仓"半假成功/静默跳过"老账），而且这一档本身就是诊断：用户
        听见「没登记房间」就会去 HA 把设备归到房间，补上之后这句话自动消失。
        · **一起动了**（兜底放行）：回执里真动了、但注册表没有区域归属；
        · **没跟着动**（被实锤遮掉）：候选里没进回执的那些，附"归到本区域就一起动"。

        判据只用**回执**（集成侧真动了谁）＋ core 的注册表视图，绝不在此重算 tier
        三档——重算就是第二条时钟，"区域"的判据必须只有一处（本仓"一条链一个时钟"）。
        台数按 device_id 归堆（一台三路开关＝一台），拿不到 device_id 时各自成组
        （与集成侧 `_bulk_one_per_device` 同口径，宁多不少）。回执读不出 entity_id
        ⇒ 一个字都不说（绝不编数）。永不抛。
        """
        segs: list[str] = []
        try:
            cts = (result or {}).get("control_targets") or []
            if not isinstance(cts, list) or not cts:
                return segs
            emap = getattr(self.ha, "_entity_area", {}) or {}
            dev_map = getattr(self.ha, "_entity_device", {}) or {}
            touched = [str((t or {}).get("entity_id") or "")
                       for t in cts if isinstance(t, dict)]
            if not any(touched):
                return segs              # 旧集成/窗侧回执形制：数不出就不说

            def bucket(eids):
                devs: set = set()
                names: list[str] = []
                for e in eids:
                    devs.add(dev_map.get(e) or f"@{e}")
                    nm = str((((states or {}).get(e) or {})
                              .get("attributes") or {})
                             .get("friendly_name") or "").strip() or e
                    if nm not in names:
                        names.append(nm)
                shown = ("（" + "、".join(names[:3])
                         + ("…" if len(names) > 3 else "") + "）") if names else ""
                return len(devs), shown

            area = _bulk_area_prefix(args).rstrip("的 ")
            area_say = f"「{area}」" if area else "本区域"

            moved = [e for e in touched if e and not emap.get(e)]
            if moved:
                n, shown = bucket(moved)
                segs.append(f"其中 {n} 台没登记房间，按{area_say}一起动了{shown}"
                            f"——在 HA 里给它们归好区域，这句就没了")
            # 本区域**有**区域实锤 ⇒ 无证据候选被集成侧遮掉（与窗控同一条纪律）。
            # 用户以为"这间房全关了"，必须点名；一条实锤都没有时不走这支
            # （那些已经落进上面那句「一起动了」）。
            view = view or {}
            if view.get("touched_area"):
                shadow = [e for e in (view.get("unzoned") or []) if e not in touched]
                if shadow:
                    n, shown = bucket(shadow)
                    segs.append(f"另有 {n} 台没登记房间，这次没跟着动{shown}"
                                f"——在 HA 里把它们归到{area_say}就会一起动")
        except Exception:  # noqa: BLE001 数不出来就不说，绝不编
            return segs
        return segs

    # v1.6.5（刀4·B4）：非百分比族的量程来源单点表——
    # (domain, attribute) → (min 键, max 键, 集成侧缺省 min, 缺省 max)。
    # climate 行那两个缺省**逐字取自**集成 `intent_adjust_attribute
    # .adjust_climate_temperature` 的 `.get(ATTR_MIN_TEMP, 10)/.get(ATTR_MAX_TEMP, 30)`：
    # 实体没上报属性时集成仍会按 10~30 钳位并回成功——core 闸不同口径就对不上
    # 真行为，「温度调到200度」被钳成 30 度执行、播「已设为30度」＝工单点名的谎报族。
    # number/value 行只判实体**显式上报**的 min/max（缺省=None＝造不出缺省就不判）；
    # color_temperature（K）等其余族来源不明＝不判（v1.1.15 判不准就不判）。
    _RANGE_SOURCES = {
        ("climate", "temperature"): ("min_temp", "max_temp", 10.0, 30.0),
        ("number", "value"): ("min", "max", None, None),
    }

    async def _adjust_range_refuse(self, name: str, args: dict) -> Optional[str]:
        """v1.5.2（N2，1.5.1 现网实锤 21:47/21:48）：百分比族 Adjust 的**越界绝对值**
        在分发前如实拦下。现网形：「把亮度调到200」→ 表规则 :207 裸数直收（v1.1.27
        量程闸只拦 4 位裸数，3 位的 150/200 漏网）→ 集成把 200 当量程顶钳位执行，
        播报「亮度已设为200%」——灯确实变了，但 200% 是不可能状态（谎报）。
        判据口径与 parse_percent_value 的 `0-100 之外不属百分比语义`（fast_path :130）
        同源：**只判裸绝对值**——带符号相对档（+20/-10）由集成 calc_target 自行
        clamp（那是合法"调高20"），max/min/中文数词已在上游换算，都不是本闸射程。
        射程＝百分比语义族：brightness/position/fan_speed/humidity/volume/opacity；
        temperature（℃）与 color_temperature（K）有各自量程，value（number 域量程
        逐实体不同）一概不判——判不准就不判（v1.1.15 纪律），绝不把合法句拦死。

        v1.6.5 刀4两改（本会话，1.5.9 深审工单 B3/B4）：
          · B4：非百分比族不再一律放行——按 `_RANGE_SOURCES` 读**目标实体注册表
            量程**判越界，与集成钳位同口径（缺省值同源自集成代码）；候选里出现
            来源不明的实体＝整条不判（宁漏勿错）。多台时只要有一台量程够就放行
            （集成按台处理，拦死全部＝误伤合法句）。
          · B3：调用闸位后移到能力预裁/可用态**之后**（见 run 循环）——不支持
            亮度的灯说「亮度调到200」，先播"这台不支持亮度"（真因），不再先播
            "只有0到100"（换个数照样不行＝误导）。本函数逻辑与闸位无关，两处
            各自独立成立。"""
        try:
            if name != "AdjustDeviceAttribute":
                return None
            attr = str((args or {}).get("attribute") or "").strip()
            raw = str((args or {}).get("delta") or "").strip().rstrip("%％")
            if not raw or raw in ("max", "min") or raw[0] in "+-":
                return None
            if attr in self._PERCENT_ATTRS:
                try:
                    val = float(raw)
                except ValueError:
                    return None
                if not 0.0 <= val <= 100.0:
                    zh = ATTR_CN.get(attr, attr)
                    return (f"抱歉，{zh}只有 0 到 100，「{raw}」这个数我做不到")
                return None
            # ── B4：非百分比族按实体注册表量程判 ──
            tgt = (args or {}).get("target")
            has_tgt = isinstance(tgt, list) and bool(tgt)
            raw_eid = (args or {}).get("entity_id")
            eids = ([raw_eid] if isinstance(raw_eid, str) and "." in raw_eid
                    else [e for e in (raw_eid or [])
                          if isinstance(e, str) and "." in e])
            if not has_tgt and not eids:
                return None                    # 无目标=批量/全屋语义，不判
            states = await self.ha.states()
            if not states:
                return None                    # 状态读空=放行（与能力预裁同纪律）
            if has_tgt:
                cands = capability.resolve_candidates(
                    states, getattr(self.ha, "_entity_area", {}) or {}, tgt)
            else:
                cands = [states[e] for e in eids if e in states]
            if not cands:
                return None
            ranges: list = []
            for c in cands:
                eid = str((c or {}).get("entity_id") or "")
                src = self._RANGE_SOURCES.get((eid.split(".", 1)[0], attr))
                if src is None:
                    return None                # 一台来源不明=整条不判（宁漏勿错）
                lo_k, hi_k, d_lo, d_hi = src
                a = (c.get("attributes") or {})
                lo, hi = a.get(lo_k, d_lo), a.get(hi_k, d_hi)
                try:
                    lo, hi = float(lo), float(hi)
                except (TypeError, ValueError):
                    return None
                ranges.append((lo, hi))
            if not ranges:
                return None
            val_s = raw.rstrip("度")
            try:
                val = float(val_s)
            except ValueError:
                return None
            if any(lo <= val <= hi for lo, hi in ranges):
                return None                    # 有台做得到=照常下发（集成逐台判）
            lo, hi = ranges[0]

            def _fmt(x: float) -> str:
                return str(int(x)) if float(x).is_integer() else str(x)
            zh = ATTR_CN.get(attr, attr)
            return (f"抱歉，{zh}的量程只有 {_fmt(lo)} 到 {_fmt(hi)}，"
                    f"「{val_s}」这个数我做不到")
        except Exception:  # noqa: BLE001 判据故障=放行（由集成兜量纲，绝不误拦合法句）
            logger.exception("[执行] 量程闸判据异常（放行）")
            return None

    async def run(self, plan: Plan) -> tuple[bool, str]:
        """执行 Plan（klar 多分句/复合链逐步顺序执行）。返回 (success, 中文播报)。永不抛。"""
        # 每一步带**自己的**来源（src）：一条链由 select_primary_plan 逐分句裁决，
        # 首腿是慧尖意图（窗户恒让字面表胜）、次腿就让给了 klar，两腿的参数形制
        # 天然不同。整链只认 plan.source（＝首分句来源）会把次腿的 Klar 直调权
        # 一并没收（2026-09-27 办公 .91 实锤 D6，见 _klar_direct 的取值处）。
        _extra = getattr(plan, "extra_steps", None) or []
        _plan_flags = getattr(plan, "flags", None) or ()
        steps = [(plan.intent, plan.args, plan.source)] + [
            (st.get("name"), st.get("args") or {}, st.get("source") or plan.source)
            for st in _extra]
        # H2（2026-12-29 深审）：旗标按**当前步**取——首步＝plan.flags，后续步＝
        # 该 step 自己的 flags（_chain_decide 逐腿搬运）。老调用方构造的
        # extra_steps 不带 flags 键时回落 plan.flags，逐字保持旧行为。
        step_flags = [_plan_flags]
        for st in _extra:
            sf = st.get("flags", _plan_flags) if isinstance(st, dict) else _plan_flags
            step_flags.append(_plan_flags if sf is None else sf)
        self.last_run = {"steps": len(steps), "applied": 0, "indeterminate": False}
        self._repointed = []                 # 本轮的"代打"留痕按轮复位（见 _named）
        _REPOINTED.set([])                   # 第四轮审计 P1：任务隔离桶（并发会话不串）
        results = []
        missing: list[str] = []              # 链中"这屋里查无此名"的分句（D2）
        noops: list[str] = []                # 链中"目标已在要求状态"的空操作分句（D2）
        no_receipt: list[str] = []           # 链中点了名、回执里却没有那台的分句（E3）
        offline: list[str] = []              # 标的确证离线（部分离线时点名，见 _offline_names）
        lock_notes: list[str] = []           # 锁后置确证未过（见 _lock_unconfirmed）
        anon_missing = 0                     # entity_id 形分句查无此台（E1，无名可点）
        skip_note = ""                       # 区域批量"没碰到的台"如实注（v1.2.10）
        for idx, (name, args, src) in enumerate(steps):
            flags = step_flags[idx] if idx < len(step_flags) else _plan_flags
            # v1.1.21：本步用**副本**——改指（_repoint_offline_twin）会就地写 args，
            # 旧实现把调用方 plan.args/extra_steps 里的同一份引用改掉（同轮二次 run
            # 会静默对改指后的目标执行、且丢"已改指"留痕）
            args = dict(args) if isinstance(args, dict) else args
            # v1.1.21：本步原话优先（链路逐腿带 utterance）；缺省回落整句原话
            # 第四轮审计 P1：首腿必须取**自己的分句原话**（first_utterance）——
            # 旧形 idx==0 吃整句，「打开客厅的灯然后关上推拉窗」的灯腿被窗腿的
            # 词误拒（v1.1.21 注释自述病灶只修了次腿）。空串仍回落整句（旧行为）。
            _utt = plan.utterance or ""
            if idx == 0:
                _utt = getattr(plan, "first_utterance", None) or _utt
            elif idx > 0:
                _es = getattr(plan, "extra_steps", None) or []
                if idx - 1 < len(_es):
                    _utt = str((_es[idx - 1] or {}).get("utterance") or _utt)
            gate = self._turn_gate(name, args, _utt)
            if gate is not None:
                # v1.0.69 根因②：宁可当场如实失败，绝不 area 扇出+谎报成功
                self.last_run = {"steps": len(steps), "applied": len(results),
                                 "indeterminate": False}
                logger.info("[执行] %s %s → 开关族能力闸拦下（防area扇出/假成功）",
                            name, args)
                return self._named(False, self._step_say(idx, steps, gate)
                                 + self._accum_notes(missing, noops, no_receipt,
                                                     offline, lock_notes, anon_missing,
                                                     skip_note))
            # v1.6.5（刀4·B3）：量程闸原闸位在能力预裁/可用态**之前**——不支持亮度
            # 的灯说「亮度调到200」先播"只有0到100"，把"这台根本不支持"的真因盖掉，
            # 用户换个数再试还是不行＝"换个数再试"式误导（工单 B3 实测）。
            # 真因先报：闸位后移到 cap/avail 两道之后（判据逻辑不变，见
            # _adjust_range_refuse）。
            cap = await self._capability_refuse(name, args)
            if cap is not None:
                # v1.1.3：网关侧按本家实体真实能力当场如实回话（带可选档位），
                # 不再白跑一趟 HA 换一个 unsupported 错误码。
                self.last_run = {"steps": len(steps), "applied": len(results),
                                 "indeterminate": False}
                logger.info("[执行] %s %s → 能力预裁拦下 | %s", name, args, cap)
                return self._named(False, self._step_say(idx, steps, cap)
                                 + self._accum_notes(missing, noops, no_receipt,
                                                     offline, lock_notes, anon_missing,
                                                     skip_note))
            await self._repoint_offline_twin(args)
            avail = await self._availability_refuse(name, args)
            if avail is not None:
                # v1.1.7：目标实体确证 offline → 如实失败，绝不发空操作再谎报成功
                self.last_run = {"steps": len(steps), "applied": len(results),
                                 "indeterminate": False}
                logger.info("[执行] %s %s → 目标不可用闸拦下（防谎报成功）| %s",
                            name, args, avail)
                return self._named(False, self._step_say(idx, steps, avail)
                                 + self._accum_notes(missing, noops, no_receipt,
                                                     offline, lock_notes, anon_missing,
                                                     skip_note))
            # v1.5.2（N2）＋v1.6.5（B3/B4）：越界绝对值分发前如实拦下——闸位经 B3
            # 从 gate 之后移到此处（真因先报：能力→可用性→量程）。
            rng = await self._adjust_range_refuse(name, args)
            if rng is not None:
                self.last_run = {"steps": len(steps), "applied": len(results),
                                 "indeterminate": False}
                logger.info("[执行] %s %s → 量程闸拦下（防越界谎报）| %s",
                            name, args, rng)
                return self._named(False, self._step_say(idx, steps, rng)
                                 + self._accum_notes(missing, noops, no_receipt,
                                                     offline, lock_notes, anon_missing,
                                                     skip_note))
            # v1.1.15(收口批)：单步计划同样逐台证伪——旧的 `len(steps) > 1` 栅栏
            # 让"电视声被听成单步 HassTurnOff 打在已关的灯上"永远回"关了"（审计实证：
            # 17:02/17:03 两轮）。判据本身早就对单步成立（resolve_candidates 与
            # _leg_truth_by_entity 都不依赖步数），栅栏只是话术侧的旧口径。
            kind, label = await self._leg_truth_confirmed(name, args)
            if kind == "missing":
                if label:
                    missing.append(label)
                else:
                    anon_missing += 1        # 只数不猜名：entity_id 念进播报是噪音
            elif kind == "noop" and label:
                noops.append(label)
            # 直调与否按**本步来源**判（不是整链首腿来源）：klar 引擎 full 模式已把
            # 「办公室射灯」grounded 成 entity_id，这类步骤的归宿是 /api/services/*；
            # 按 plan.source 判会让"慧尖首腿 + klar 次腿"的混形链把次腿原样丢进
            # /api/intent/handle——HassTurnOn/Off 不在慧尖集成注册面内（intent.py:27-44
            # 只登记 TurnDevice*/HassLock/HassUnlock/…），HA 内置 handler 又不认
            # 慧尖口径 ⇒ 第二腿发出去没人按，顶层照样回 success（2026-09-27 实锤）。
            # P4（2026-10-10）：HA **原生场景**必须走服务直调。集成侧
            # `HassTriggerVoiceScene` 只认自有场景库（`trigger_phrase` 记账），拿原生场景名
            # 去问它 = 它"成功"而场景什么都没发生——正是一整族假成功里最贵的那一类。
            # 带 entity_id 下发，二次按名字猜的余地都不留。
            # v1.7.5：区域级开关意图在**扇出之前**预演一次可开关性（词法闸治不了的那一类）。
            fan = await self._area_fanout_refuse(name, args)
            if fan is not None:
                self.last_run = {"steps": len(steps), "applied": len(results),
                                 "indeterminate": False}
                logger.info("[执行] %s %s → 区域扇出预演拦下（防整区冒按/谎报成功）| %s",
                            name, args, fan)
                return self._named(False, self._step_say(idx, steps, fan)
                                 + self._accum_notes(missing, noops, no_receipt,
                                                     offline, lock_notes, anon_missing,
                                                     skip_note))
            # v2.3.11/v1.7.5（场景首腿崩溃根修）：`direct` 过去**只在 else 支里赋值**，而循环尾的
            # 逐腿日志无条件读它 ⇒ 多步链以原生场景为首腿时（"观影场景然后关灯"）第二行
            # 就 UnboundLocalError：scene.turn_on 已经真执行了、异常被上层兜成"我还不会"、
            # 后续腿不执行——部分执行被藏起来，且违背本函数"永不抛"的契约。
            # 修法＝提到循环体顶部初始化，并让场景支**也走同一条 direct 形状**（它本来就是
            # 服务直调，日志标 intent 是第二处不实）。
            direct = None
            if name == "TriggerHaScene":
                _eid = str((args or {}).get("entity_id") or "")
                if not _eid.startswith("scene."):
                    result = {"success": False, "error": "native scene entity_id missing"}
                else:
                    direct = ("scene", "turn_on", {"entity_id": _eid})
                    domain, service, data = direct
                    result = await self.ha.call_service(domain, service, data)
            else:
                # 直调资格=本步来源 klar，或 P5.1 焦点继承旗（FLAG_CTX_RELAY，
                # pipeline 注入代词继承句时显式落旗）——其余来源逐字走 intent 通道
                # （t1/llm 的 entity_id 不得借此获得免确认可达路径，两条防回潮钉在
                # tests/test_chain_leg_channel.py::test_llm_channel_does_not_gain_direct_call
                # 与 tests/test_klar_nlu.py::test_non_klar_source_never_direct）。
                direct = None
                if src == "klar" or FLAG_CTX_RELAY in (flags or ()):
                    direct = self._klar_direct(name, args)
                if direct is not None:
                    domain, service, data = direct
                    result = await self.ha.call_service(domain, service, data)
                else:
                    result = await self.ha.handle_intent(name, wire_args(name, args))
            for _nm in await self._offline_names(name, args):
                if _nm not in offline:
                    offline.append(_nm)
            # v1.1.19 复审：按**目标域**判，不按意图名——klar 的 HassTurnOn/Off 落在
            # lock 域时走 _klar_direct → lock.lock/unlock，此前完全没被确证（D7 那条
            # 「打开门锁=上锁」正是这个形态）。
            _is_lock = (name in ("HassLock", "HassUnlock")
                        or _lock_domain_target(args))
            if _is_lock:
                lock_notes.extend(await self._lock_unconfirmed(name, args))
            if not result.get("success"):
                raw_err = str(result.get("error") or result.get("message") or "")
                # v1.1.17：逐台回执带原因且**全部失败**时，用逐台真原因——集成的顶层
                # `error` 常为空（AdjustDeviceAttribute 全失败只回 success=false），
                # 于是 v1.1.4 的动机案（"does not support set_cover_position"）被泛化
                # 成"换个说法再试"，用户永远不知道是设备能力不足。
                _ok, _bad, _errs = self._receipt([result])
                # v1.1.19 复审：逐台原因只用来**细化话术**，不能抹掉"结果不确定"
                # （超时/连接/5xx）——那会让 last_run.indeterminate 变 False，
                # 播报却说"我不自动再试"，下游复议/重试闸失去护栏。
                _top_err = raw_err
                # 第四轮审计 P2：加载项侧已判定的"结果不确定"（连接类异常/5xx，
                # HA 可能已执行、只是回执丢了）优先采纳——折叠后的 message 是
                # 中文短句，文本启发式认不出来（旧形当"确定没执行" ⇒ 播报假确定
                # + 降级重放闸打开，相对量会被做第二遍）。
                _indet = bool(result.get("indeterminate")) if isinstance(result, dict) else False
                _indet = _indet or is_indeterminate(_top_err)
                if _bad and not _ok and _errs and not _indet:
                    raw_err = _errs[0]
                self.last_run = {"steps": len(steps), "applied": len(results),
                                 "indeterminate": _indet}
                # v1.1.36（复核③）：判据算出来了就必须进话术——旧形只把 raw_err
                # 交给 zh_error，而"HA 通道异常"这类折叠短句认不出 hint ⇒ 播假确定。
                reply = zh_error(raw_err, klar=(src == "klar"),
                                 indeterminate=_indet)
                # P2-12 链失败定位：部分执行已成事实，如实说清第几步、还剩几步
                # （保留"抱歉"字头——话术层诚实失败纪律被测试钉死）
                detail = reply[3:] if reply.startswith("抱歉，") else reply
                reply = self._step_say(idx, steps, detail)
                logger.info("[执行] %s %s → 失败 | %s", name, args, reply)
                return self._named(False, reply)
            results.append(result)
            # 同栅栏收口：单步也要点名"点了名却没回执"的那台（此前只对链生效）。
            for nm in await self._unanswered(args, result):
                if nm not in no_receipt:
                    no_receipt.append(nm)
            # v1.2.10「(区域)所有设备」：只数**没碰**的台数，成功支与后继腿早退支
            # 共用同一条注（走 _accum_notes），不得因后面一腿被闸拦下而蒸发。
            if not skip_note and _area_bulk_slot(args) and \
                    _bulk_all_devices_slot(args, flags):
                # 旗标优先（B2）：旗标传不到（链里次腿不带 flags、旧回放）时
                # `_bulk_all_devices_slot` 内部退回集合+空名判据，逐字等于旧形。
                skip_note = await self._bulk_skipped_note(args, result)
            if len(steps) > 1:
                # 逐腿留痕（D2 旧病：整链只印首步的 intent/args，第二腿在账上不存在，
                # 现场无法对账"到底动了几台"）；通道名一并印——D6 的病灶正是"走了
                # intent 通道却没人解析 entity_id"，光看参数分不出两条外发路。
                logger.info("[执行] 第 %d/%d 步 %s %s → 成功（%s）",
                            idx + 1, len(steps), name, args,
                            "直调服务" if direct is not None else "intent")
        # v1.1.4 状态回执：顶层 success / success_count 是**集成自己的口径**，
        # 真机实锤会骗人——A 组里 `success:true, success_count:1` 却是我们点名的
        # 那台实体 per-entity 报 `does not support set_cover_position`，用户听到
        # "开到60%"而窗没动。因此成功与否改按**逐实体回执**判：全失败=如实失败，
        # 部分失败=播报里点名（不做静默"都办妥了"）。
        ok_n, bad_n, errs = self._receipt(results)
        if ok_n == 0 and bad_n > 0:
            why = errs[0] if errs else "设备没接受这条指令"
            # v1.1.27：applied 语义＝本次"已生效步数"（旧写法恒写 0）。多腿链前腿
            # 已真执行（它的回执没有 per-entity 行，`_receipt` 在 :944-945 跳过）
            # 而末腿逐台全败时，写 0 会让 pipeline._exec_risk 的 `applied>0` 判据
            # 失明 ⇒ 放行降级重放(:760)/LLM 复议(:807)，已执行的腿被再做一遍。
            # 这里**不**传 indeterminate（v1.1.36 复核批二：代理报"漏传旗两处"，我核
            # 语义后按现状保留）——走到本支说明每条动作的顶层回执都拿到了
            # （success=True）、只是**逐台**被设备拒绝 ⇒ 结果确定，不是"回执在路上丢了"。
            self.last_run = {"steps": len(steps),
                             "applied": self._applied_steps(results),
                             "indeterminate": False}
            # v1.1.17：zh_error 自带"抱歉，"字头，旧写法再拼一次 ⇒ 播报成「抱歉，抱歉，…」。
            reply = zh_error(why, klar=plan.source == "klar")
            # v1.1.19 复审：链里前面几步可能已真执行（本支在循环之后）——按 _step_say
            # 的同款口径带上步序，别把部分执行播成整句没做（用户会整句重说=重复动作）
            if len(steps) > 1 and len(results) > 1:
                # v1.1.38（外部审计 #12 复现成立）：`zh_error` **自带**「抱歉，」字头，
                # 而 `_step_say` 的模板也以「抱歉，」起句 ⇒ 全失败支播成
                # 「抱歉，前面 1 步已完成，但第 2 步没成功——**抱歉，**这一步没有执行成功…」。
                # 中腿失败支早就做了 `reply[3:]` 剥离，本支漏了＝同一模板两处口径不一致。
                reply = self._step_say(len(results) - 1, steps,
                                       reply[3:] if reply.startswith("抱歉，") else reply)
            elif not reply.startswith("抱歉"):
                reply = "抱歉，" + reply
            logger.info("[执行] %s %s → 逐实体全失败 | %s", plan.intent, plan.args, reply)
            return self._named(False, reply)
        partial = f"（另有 {bad_n} 台没成功）" if bad_n > 0 else ""
        klar_speech = (getattr(plan, "speech", "") or "").strip()
        # P1（2026-10-10 HomeKit 对齐）：**范围词只能来自回执，不能来自原话**。
        # 现场证据（出货 1.4.5 日志，10-10 用户贴回）：「关闭办公室所有设备」播成
        # 「办公室所有设备关了」，而实际只动了 `light.ban_gong_shi_she_deng` 一台——
        # 那句是 `_klar_echo` 用 `echo_target(原话)` 拼的（2026-09-14 为治"缺主语病句"
        # 加的，对**具名句**是对的：说「打开办公室射灯」→播「射灯开了」）。而"所有/全部"
        # 这类句子承诺的是一个集合，集合有多大只有回执知道。
        #
        # 判据刻意用 `is_whole_house`（只问"原话里有没有批量标记"），**不问形状**：
        # 对抗复核实锤（台账第二十四节）"子串面判据"会误杀合法句子，而话术这一侧的
        # 误判代价是**不对称的安全方向**——误判只会让播报更保守（改用回执派生台数），
        # 绝不会少动设备、也绝不会多动设备。所以这里宁可宽：`家里/全家/所有/全部…`
        # 命中即弃用"原话回显"与引擎泛化句，走 `self.speech()`（台数取回执里确证成功的
        # 行归并出的设备数，v1.2.10 口径），后面再追加 `partial`/`skip_note`。
        if plan.source == "klar" and is_whole_house(plan.utterance or ""):
            logger.info("[执行] 原话含批量标记 ⇒ 播报改走回执派生，弃用原话回显与引擎泛化句")
            klar_speech = ""
        elif plan.source == "klar" and len(results) == 1:
            # 标准开关族：引擎那句缺主语的话术让位给「原话目标词 + 方向动词」
            klar_speech = self._klar_echo(plan) or klar_speech
        if klar_speech:
            # klar 引擎自带的中文播报（zh_cn pack 产出）优于话术层泛化模板
            reply = klar_speech
        elif len(results) == 1:
            reply = self.speech(plan, results[0])
        elif plan.source == "klar":
            reply = "好的，都办妥了"
        else:
            # P2-12 复合链：逐步真话术串播（"好的，灯打开了，窗帘关了"），
            # 拿不准的一步退"都办妥了"，不硬拼英文意图名
            reply = self._chain_stepwise_reply(plan, steps, results) \
                or "好的，都办妥了"
        bits = [f"「{n}」我没找到" for n in missing] + \
               [f"「{n}」本来就在要求的状态上" for n in noops] + \
               [f"「{n}」没拿到执行回执" for n in no_receipt] + \
               [f"「{n}」现在离线、这条没执行" for n in offline] + lock_notes
        if anon_missing:
            # entity_id 形分句查无此台（E1）：没有中文名可点，按数量如实说，
            # 绝不把 entity_id 念进播报（「light.bedside_lamp」只会成噪音）。
            bits.append(f"另有 {anon_missing} 条找不到对应的设备")
        if bits:
            # 实测假形（「打开办公室射灯和打开床头灯」→"好的，都办妥了"而 HA 零变化）：
            # 只要有一条分句被证伪，就不允许再用笼统的"都办妥了"收口。
            if partial:
                # v1.1.22：分句判据（查无此名/空操作/离线点名/锁确证）与逐台失败计数
                # （逐实体行）是**两种事实**，不许互吞——旧式这里把 partial 置空，实测
                # 「另有 1 台没成功」静默消失（链里一腿查无此名 + 一腿部分失败）。
                bits.append(partial.strip("（）"))
            if skip_note:
                bits.append(skip_note)
                skip_note = ""
            joined = "；".join(bits)
            # v1.5.1（N1，1.5.0 线上复测实锤 18:48:47）：「打开办公室射灯，亮度调到80%」
            # 两腿都已发出、首腿直调成功，Adjust 腿撞上 mesh 瞬断读到 unavailable ⇒
            # 旧写法把 bits 整句**覆写**成「好的，『射灯』现在离线、这条没执行」——
            # 灯实际开着，播报却否定已完成事实；用户听"没执行"整句重说＝重复动作。
            # v1.1.19 立过的"部分执行不得播成整句没做"只配到全失败/中腿失败两支，
            # 本支漏配。修：链式且前面已有正面播报 ⇒ 证伪句降为尾注、不覆写；
            # 单步与"都办妥了"笼统形维持 v1.1.15 覆写纪律原样（分句被证伪禁止笼统收口）。
            if len(steps) > 1 and reply and not reply.startswith("好的，都办妥"):
                reply = reply.rstrip("。") + "；" + joined
            elif len(steps) > 1:
                # v1.6.0（A2，审计 2026-10-17 发布树实锤 + C4 对抗定案）：klar 首腿链
                # 在 :1389 先产笼统"都办妥了"，被上一条 N1 条件 `not startswith`
                # 恰好踢回覆写支 ⇒ 首腿已完成的事实被嘴上否认（现网 18:48:47 原案
                # 在 klar 档位仍未修；部署版级联日志逐字在案：标准开关句恒让 klar 胜）。
                # 修：笼统形不是终点——用与 else 支**同源**的 _chain_stepwise_reply
                # 重建逐腿真话术再降尾注（"逐腿 segs"正是复核定罪给出的正解）。
                # 重建失败（异常退 None／无可播退 ""）才维持 v1.1.15 覆写纪律原样，
                # 绝不拿"拼装可能出问题"当借口回到谎报。
                rebuilt = self._chain_stepwise_reply(plan, steps, results)
                if rebuilt and not rebuilt.startswith("好的，都办妥"):
                    reply = rebuilt.rstrip("。") + "；" + joined
                else:
                    reply = "好的，" + joined
            else:
                reply = "好的，" + joined
            partial = ""
        tag = f"(+%d步)" % (len(steps) - 1) if len(steps) > 1 else ""
        if partial and not reply.endswith(partial):
            reply = reply.rstrip("。") + partial      # 部分失败点名，不静默全绿
        if skip_note and skip_note not in reply:
            # 区域批量"没碰的台"注：与部分失败点名同一并入位（bits 支已消费掉时
            # skip_note 已置空，这里不会重复）。
            reply = reply.rstrip("。") + "（" + skip_note + "）"
        # v1.1.27-r2（金标复测）：集成侧把窗侧失败折进 `partial_error` 返回；core
        # 旧无消费者 ⇒ 用户只听「好的，…关了」（金标复测 V1-项3 实锤）。按"部分
        # 失败点名"同口径并入话术：去重、不改成功口径（顶层仍如实 True）。
        _extra_partials: list = []
        for _r in (results or []):
            if isinstance(_r, dict):
                _pe = str(_r.get("partial_error") or "").strip()
                if _pe and _pe not in _extra_partials:
                    _extra_partials.append(_pe)
        for _pe in _extra_partials:
            if _pe and _pe not in reply:
                reply = reply.rstrip("。") + "（" + _pe.strip("（）") + "）"
        # P1 收尾（2026-10-10 对抗复核 A2/B2 那半）：用户明确说的是**全部**，而这一支
        # 执行的并不是集合形计划（既没 `area_bulk` 也没 `whole_house` 扇出）⇒ 设备名与
        # 台数都是真话，但"其余没动"必须说出来，不能让用户以为整批都办了。
        # 方向安全性：只加限定语，**不改执行面、不拒答**——拒答那版已被证伪（会误杀
        # 「关闭展厅所有窗帘」这类合法具名类别批量，见台账二十四节）。
        # 整句口径限定语按**所有步**的旗标判：FLAG_AREA_BULK 可能只在链中某条
        # 后腿（旧形只读顶层 plan.flags ＝ 只看首腿）。
        _scope_flags: set = set()
        for _sf in step_flags:
            try:
                _scope_flags.update(_sf or ())
            except TypeError:
                pass
        reply = self._scope_underdelivered(reply, plan, results,
                                           flags=_scope_flags)
        self.last_run = {"steps": len(steps), "applied": len(steps),
                         "indeterminate": False}
        logger.info("[执行] %s %s%s → 成功 | %s", plan.intent, plan.args, tag, reply)
        return self._named(True, reply)

    @staticmethod
    def _accum_notes(missing, noops, no_receipt, offline, lock_notes,
                     anon_missing: int = 0, skip_note: str = "") -> str:
        """早退路径的“已攒判据”尾注（第四轮审计 ①）。

        前几腿已证伪的事实（查无此名/空操作/离线/无回执/锁确证未过）不得因
        后继腿在三道前置闸前早退而蒸发——与成功收口的 bits 同源同序。"""
        bits = [f"「{n}」我没找到" for n in missing] + \
               [f"「{n}」本来就在要求的状态上" for n in noops] + \
               [f"「{n}」没拿到执行回执" for n in no_receipt] + \
               [f"「{n}」现在离线、这条没执行" for n in offline] + list(lock_notes)
        if anon_missing:
            bits.append(f"另有 {anon_missing} 条找不到对应的设备")
        if skip_note:
            bits.append(skip_note)
        return ("（" + "；".join(bits) + "）") if bits else ""
    def _chain_stepwise_reply(self, plan: "Plan", steps: list,
                              results: list) -> str | None:
        """链式逐腿真话术串播（P2-12 原 run() 内联逻辑，v1.6.0 A2 批提成单点）。

        提成方法的原因：bits 证伪支对 **klar 首腿链**（:1389 先产笼统形）需要
        以同一口径重建逐腿形再拼尾注——两处口径必须同源，复制一份＝表间漂移
        老病根（2026-10-08 声学链同族教训）。
        返回 ""＝无可播内容；None＝拼装异常（调用方退笼统回执并留痕，
        行为与原内联块逐字等价）。永不抛。
        """
        try:
            segs = []
            for i, ((n, a, step_src), r) in enumerate(zip(steps, results)):
                s = self.speech(Plan(intent=n, args=a, source=step_src,
                                     utterance=plan.utterance), r)
                if i > 0:
                    s = s.removeprefix("好的，")
                segs.append(s)
            # v1.5.1（N1 姊妹小修）：某腿回执是裸 {"success":true}（无逐台行）时
            # speech() 模板退化成裸"好的"——两腿 bare success 拼出「好的，好的」
            # 复读机（1.5.0 复测回放同分支亲见）。相邻裸"好的"去重，有内容的腿不动。
            segs2 = []
            for s in segs:
                if s in ("好的", "好的。") and segs2 and segs2[-1] in ("好的", "好的。"):
                    continue
                segs2.append(s)
            reply = "，".join(x for x in segs2 if x)
            if not reply:
                return ""
            if not reply.startswith("好的"):
                reply = "好的，" + reply
            return reply
        except Exception:
            # 话术拼装自身出问题不改成败（各腿都已如实返回 success），但必须留痕：
            # 这一支会把播报退成笼统的"都办妥了"，2026-09-27 14:04 那条现场签名
            # 就是从这儿出来的——不留痕则下一次仍然无从归因（同 D2 的教训）。
            logger.exception("[执行] 复合链逐腿话术拼装异常 → 退笼统回执")
            return None

    @staticmethod
    def _step_say(idx: int, steps: list, reason: str) -> str:
        """整链中断时的定句模板：已经动了几步必须说清（v1.1.15 E2）。

        P2-12 的步序定位原先只挂在"执行失败"这一支上，三道**前置闸**
        （开关族能力闸 / 能力预裁 / 可用态闸）命中时首腿往往已经真落地了，播报却
        只剩"没有把握找到要开关的设备"——用户听不出窗已经开过，等于把部分执行
        说成整句没做（下一次他再补一句，就变成重复动作）。四支共用同一文案。

        v1.5.3（N-M1，1.5.2 线上复验实锤 09:2x LAN）：**reason 自带「抱歉」时不得再叠字头**
        ——N2 百分比量程闸话术自起「抱歉，亮度只有 0 到 100…」，旧式盲加字头播成
        「抱歉，抱歉，…」复读机（与 v1.1.38 修的 zh_error 字头冲突同族，那次只剥了
        全失败支没动本模板；1.5.1 才修过"好的，好的"同族——失败支这次补上）。
        四道前置闸（开关族能力/能力预裁/可用态/百分比量程）共用本模板，单点修全族受益。
        """
        _r = (reason or "").strip()
        _pre = "" if _r.startswith("抱歉") else "抱歉，"
        if len(steps) <= 1:
            return _pre + _r
        if idx == 0:
            return f"{_pre}第 1 步没成功，后面的步骤先不执行了（{_r}）"
        return f"{_pre}前面 {idx} 步已完成，但第 {idx + 1} 步没成功——{_r}"

    async def _unanswered(self, args: dict, result: dict) -> list[str]:
        """本腿点名的设备里，回执没提到哪几台（v1.1.15 E3，只读、永不抛）。

        为什么不走 `_receipt`：慧尖意图的返回形制里根本没有逐实体 `states`
        （`custom_components/huijian_ai/intent_turn.py:184-187` 只回
        `{success, control_targets}`），而集成侧的成败口径是"control_targets 非空即
        成功"（同文件 :179-183）⇒ 点名三台、只落地两台，从任何通道都看不出来
        （`_receipt` 对这两族恒 0/0）。改内置集成＝全客户群的爆炸半径，故在加载项侧
        把**我们点过的名**与**回执里的名**对一遍。

        判据保守：只比带名字的 target 槽（泛称/区域-only 没有可比对象，跳过）；命中
        按互相包含判（集成回的是解析后的实体名，可能比请求名更长如「平开窗 开窗器」
        或更短），全都对不上才算没回执——宁漏报一次，绝不在真执行了的时候喊没执行。
        **HA 别名**：用户可能说别名（v1.1.4 支持），集成回的是实体本名 ⇒ 比对前先把
        别名翻成本名（注册表 `_entity_alias` + states 的 friendly_name）；翻不出来的
        不判（名称比对法在别名在场时不可信）。
        """
        try:
            tgt = (args or {}).get("target")
            if not isinstance(result, dict) or "control_targets" not in result \
                    or not isinstance(tgt, list):
                return []                       # 不吃这套方言的返回（直调/内置意图）无判据
            got = [str((t or {}).get("name") or "").strip()
                   for t in (result.get("control_targets") or [])]
            got = [g for g in got if g]
            spoken = [str((d or {}).get("name") or "").strip()
                      for slot in tgt for d in ((slot or {}).get("devices") or [])]
            spoken = [n for n in spoken if n]
            alias_map = {eid: {str(x).strip() for x in (als or []) if str(x).strip()}
                         for eid, als
                         in (getattr(self.ha, "_entity_alias", {}) or {}).items()}
            states: dict = {}
            if alias_map and any(nm in als for nm in spoken
                                 for als in alias_map.values()):
                # 仅当真的说了别名才读快照（常见无别名路径零新增开销）
                states = await self.ha.states()
            out = []
            for nm in spoken:
                cand = {nm}
                for eid, als in alias_map.items():
                    if nm in als:
                        ent = states.get(eid) or {}
                        fn = str(((ent.get("attributes") or {}).get("friendly_name"))
                                 or "").strip()
                        if fn:
                            cand.add(fn)         # 别名 → 本名，纳入同一比对
                if not any(n == g or n in g or g in n
                           for n in cand for g in got):
                    out.append(nm)
            return out
        except Exception:  # noqa: BLE001 比对故障=不判（退回既有回执口径）
            logger.exception("[执行] 逐台点名回执比对异常（不判）")
            return []

    @staticmethod
    def _receipt(results: list) -> tuple:
        """逐实体回执：(成功行数, **失败台数**, 去重失败原因)。

        只在 result 真带了 per-entity `states`/`results` 时才计数——没有该键（HA 内置
        意图通道、老返回形态）就退回原有顶层 success 判定，不凭空判失败。永不抛。

        失败按**台**去重（v1.1.17）：行是实体级、一台设备可能占多行，旧口径把行数直接
        念成"另有 N 台没成功"。键取 (area,name)（SetDeviceMode 形带 area，最精确）或
        name（AdjustDeviceAttribute 形只有 name，同名跨区会并成一台——已知近似，
        比把行当台更贴近事实）；两键皆缺的行各自独立计数。
        """
        ok_n = bad_n = 0
        errs: list[str] = []
        bad_keys: list[str] = []
        anon = 0
        for r in results or []:
            if not isinstance(r, dict):
                continue
            # 三族逐台结果键名（v1.1.15 收口批）：`states`＝AdjustDeviceAttribute/
            # Lock 族（intent_adjust_attribute.py 返回），`results`＝SetDeviceMode 族
            # （intent_set_mode.py 只回这个键）。此前漏读 `results` ⇒ mode 族部分失败
            # 永远不被点名，播报只剩裸「好的」。两形行内都用 `success` 键，同口径计数。
            rows = r.get("states")
            if not isinstance(rows, list) or not rows:
                rows = r.get("results")
            if not isinstance(rows, list) or not rows:
                continue
            for st in rows:
                if not isinstance(st, dict):
                    continue
                if st.get("success"):
                    ok_n += 1
                else:
                    nm = str(st.get("name") or "").strip()
                    ar = str(st.get("area") or "").strip()
                    if nm:
                        bad_keys.append(f"{ar}|{nm}" if ar else nm)
                    else:
                        anon += 1
                        bad_keys.append(f"#{anon}")
                    e = str(st.get("error") or "").strip()
                    if e and e not in errs:
                        errs.append(e)
        bad_n = len(dict.fromkeys(bad_keys))
        return ok_n, bad_n, errs

    @classmethod
    def _applied_steps(cls, results: list) -> int:
        """本次**已生效步数**（v1.1.27 收口，`last_run["applied"]` 的唯一真源）。

        逐腿过 `_receipt`：有逐实体行且**全失败**的腿不算（它确实没生效）；
        其余腿都算——能走到 `results.append` 说明顶层 success 为真，而
        `_receipt`（:944-945）对无逐实体行的腿（HA 内置意图通道/klar 直调服务、
        老返回形态）本就跳过不该凭空判失败。下游 `pipeline._exec_risk` 按
        `applied>0` 判"这一轮可能已经生效"，据此禁降级重放/LLM 复议重做——
        宁可多拦一次重做，绝不把已执行的动作再做一遍。永不抛（判不了＝计入，
        与"结果不确定"同向保守）。"""
        n = 0
        for r in results or []:
            try:
                ok, bad, _ = cls._receipt([r])
            except Exception:  # noqa: BLE001 判不了=按已生效（保守，见 docstring）
                n += 1
                continue
            if ok > 0 or bad == 0:
                n += 1
        return n

    # ── klar grounded 步骤 → 直调服务映射 ────────────────────────
    # 引擎 full 模式已把"办公室射灯"解析成 entity_id；这类步骤绕开 intent
    # handler 直调服务（klar 自家集成同款路线），每个 intent 只带该服务
    # 合法的数据键（多余键会被 HA 服务 schema 拒）。纯 area/domain 未解析
    # 步骤返回 None → 走 /api/intent/handle 由 HA 内置解析。
    _KLAR_SERVICE = {
        "HassTurnOn": ("homeassistant", "turn_on"),
        "HassTurnOff": ("homeassistant", "turn_off"),
        "HassToggle": ("homeassistant", "toggle"),
        "HassLock": ("lock", "lock"),
        "HassUnlock": ("lock", "unlock"),
        "HassClimateSetTemperature": ("climate", "set_temperature"),
        "HassClimateSetHumidity": ("humidifier", "set_humidity"),
        # 服务名按 HA core 实源核验：cover 域只有 set_cover_position
        # （homeassistant.const.SERVICE_SET_COVER_POSITION），**没有**
        # set_position——旧值会让 klar grounded 的开窗器/窗帘定位步骤
        # 必败 "Service cover.set_position not found"（tests/
        # test_window_position.py 钉桩，防漂移）。
        "HassSetPosition": ("cover", "set_cover_position"),
        "HassFanSetSpeed": ("fan", "set_percentage"),
        "HassFanSetPresetMode": ("fan", "set_preset_mode"),
        "HassVacuumStart": ("vacuum", "start"),
        "HassVacuumPause": ("vacuum", "pause"),
        "HassVacuumReturnToBase": ("vacuum", "return_to_base"),
    }
    # intent → 允许携带的数据键（entity_id 恒带，不单列）
    _KLAR_KEYS = {
        "HassLightSet": ("brightness", "color_name", "color_temp"),
        "HassClimateSetTemperature": ("temperature",),
        "HassClimateSetHumidity": ("humidity",),
        "HassSetPosition": ("position",),
        "HassFanSetSpeed": ("percentage",),
        "HassFanSetPresetMode": ("preset_mode",),
    }

    def _klar_direct(self, name: str, args: dict):
        """返回 (domain, service, data)；None = 交给 intent 通道。永不抛。"""
        try:
            raw = args.get("entity_id")
            eids = [raw] if isinstance(raw, str) and "." in raw else [
                e for e in (raw or []) if isinstance(e, str) and "." in e]
            if not eids:
                return None
            edomain = eids[0].split(".", 1)[0]
            # D7 语义一致性：锁的"打开"=上锁、"关闭"=解锁（与 _targets_speech 同向）
            if edomain == "lock" and name in ("HassTurnOn", "HassTurnOff"):
                svc = "lock" if name == "HassTurnOn" else "unlock"
                return "lock", svc, {"entity_id": raw}
            if name == "HassLightSet":
                # v1.0.55 双闸（2026-09-12 窗案次生缺陷）：
                # ① 意图说灯、grounded 目标却不是 light 域 → 不直调，交回
                #   intent 通道由 HA 自己解析（防"亮度"打到别的域实体）。
                # ② 引擎亮度槽是 0–100 百分数（常为字符串），而 light.turn_on
                #   的 brightness 是 0–255 刻度——"30" 透传实亮 ≈12%，差 3 倍
                #   量纲；改用官方百分比键 brightness_pct，语义与话术一致。
                if edomain != "light":
                    return None
                data = {"entity_id": raw}
                for k in self._KLAR_KEYS["HassLightSet"]:
                    v = args.get(k if k != "color_name" else "color")
                    if v is None and k == "color_name":
                        v = args.get("color")
                    if v is not None:
                        data[k] = v
                b = data.get("brightness")
                try:
                    pct = float(str(b).strip().rstrip("%"))
                    if 0.0 <= pct <= 100.0:
                        data["brightness_pct"] = pct
                        del data["brightness"]
                except (TypeError, ValueError):
                    pass                       # 非数值/越界（如已是 0-255）维持原样透传
                return "light", "turn_on", data
            if name == "HassClimateSetHumidity":
                # v1.7.5：`_KLAR_SERVICE` 把这颗意图钉死在 humidifier.set_humidity，
                # 而 HA 里 `set_humidity` **两个域都有**（climate.set_humidity /
                # humidifier.set_humidity）。klar 把湿度落到空调上时旧值必败
                # "Service humidifier.set_humidity does not support entity climate.x"——
                # 与 HassLightSet 那条"意图说灯、落点不是 light 域"同一个形状的漏判。
                # 按 grounded 实体的**域**选服务，两域都是官方合法目标。
                dom = "climate" if edomain == "climate" else "humidifier"
                return dom, "set_humidity", {
                    "entity_id": raw, "humidity": args.get("humidity")}
            if name == "HassSetPosition" and edomain == "fan":
                return "fan", "set_percentage", {
                    "entity_id": raw, "percentage": args.get("position")}
            if name == "HassFanSetSpeed" and args.get("percentage") is None \
                    and args.get("speed") is not None:
                return "fan", "set_percentage", {
                    "entity_id": raw, "percentage": args.get("speed")}
            svc = self._KLAR_SERVICE.get(name)
            if svc is None:
                return None
            data = {"entity_id": raw}
            for k in self._KLAR_KEYS.get(name, ()):
                if args.get(k) is not None:
                    data[k] = args[k]
            return svc[0], svc[1], data
        except Exception:
            logger.exception("[执行] klar 直调映射异常 → 回落 intent 通道")
            return None

    # ── v1.0.69 根因②：开关族能力闸（2026-09-14 现场 11:27:12 十二条
    # "Service call failed / does not support entity" 错误风暴 + 谎报
    # 「展厅推拉开了」的根治）。窗户句漏进通用开关意图的两种灾难形态：
    #   ① args 无 entity_id → /api/intent/handle HassTurnOn{area} 由 core
    #     把全区域 exposed 实体展开逐个 turn_on——开窗器的 sensor(电压/状态)/
    #     number(力度/速度)/button、media_player、remote 全被硬喂（错误风暴），
    #     窗一律没动，播报却按 success 谎称「开了」；
    #   ② grounded 给到设备内部混合实体（button/sensor/number）→ 直调
    #     homeassistant.turn_on 同样逐实体 ServiceNotSupported。
    # 窗户执行器真实驱动是集成 ControlWindow 的 button.press，喂 turn_on 恒
    # 假动作。本闸只做保守拦截、不改道猜测（触发句形态不坐实的用户定案）：
    # 命中即如实失败并给出正确句式引导——宁如实失败，绝不谎报。永不抛。
    _TURN_FAMILY = frozenset({
        "HassTurnOn", "HassTurnOff", "HassToggle",
        # v1.0.90（现场 18:09:11 / 10:26 两案根修）：慧尖**自有**开关意图族。
        # 旧集合只认 Hass* 三名 ⇒ klar 主计划被本闸拦下后，**降级/备用通道**改投
        # TurnDeviceOn/TurnDeviceOff（args 形如 target:[{devices:[{name:'展厅'}]}]）
        # 就不再复检，同一句话先"能力闸拦下"再"成功 | 好的，展厅的展厅关了"——
        # 现场那条假成功 + media_player ServiceNotSupported 风暴正是从这里漏的。
        # 判据文字完全复用（宁如实失败，绝不 area 扇出谎报），只补覆盖面。
        "TurnDeviceOn", "TurnDeviceOff", "ToggleDevice",
    })
    # 非"可开关设备"域（HA core 语义：这些域的实体没有 turn_on 动作）
    # v1.1.27 收口：本表**必须**与 capability.UNTOGGLEABLE_DOMAINS（单一来源，
    # 读只域 ∪ 无开关域，并集更严）逐位一致——两处手抄的结果是 executor 少抄了
    # weather/person/calendar…、capability 少抄了 number/select/button…，
    # `_turn_gate` 的域预检实际只覆盖半张表（另半张域的实体照样被喂 turn_on）。
    # 一致性由 tests/test_v1127_core_ops.py 钉死（字面镜像的原因见该文件：既有
    # tests/test_v1090_executor_gate_coverage 用 AST literal_eval 直读本属性）。
    _UNTOGGLEABLE_DOMAINS = frozenset({
        "sensor", "binary_sensor", "weather", "update", "person", "image",
        "calendar", "zha", "system_log", "provisioning", "stt", "tts", "notify",
        "conversation", "scene_config", "sun", "zone", "geo_location", "backup",
        "hassio", "config", "diagnostics", "analytics",
        "number", "select", "text", "button", "datetime", "date", "time", "event",
    })
    # 窗族设备词：先剔除 窗帘/纱窗（合法 cover，开关路正常）再查
    _WINDOW_HINT_WORDS = ("窗", "开合器", "内倒", "推拉", "平开")

    def _turn_gate(self, name: str, args: dict, utterance: str):
        """None=放行；str=必须如实失败的播报正文（不含「抱歉」字头）。"""
        try:
            if name not in self._TURN_FAMILY:
                return None
            raw = (args or {}).get("entity_id")
            eids = ([raw] if isinstance(raw, str) else
                    [e for e in (raw or []) if isinstance(e, str)])
            eids = [e for e in eids if "." in e]
            if eids:
                if any(e.split(".", 1)[0] in self._UNTOGGLEABLE_DOMAINS
                       for e in eids):
                    return ("这个设备不支持直接开关；是窗户的话，"
                            "请说打开或关闭完整的窗型名称")
                return None
            t = (utterance or "").replace("窗帘", "").replace("纱窗", "")
            if any(w in t for w in self._WINDOW_HINT_WORDS):
                return ("没有把握找到要开关的设备，不敢把整屋设备冒按；"
                        "是窗户的话请带上完整窗型名称")
            # 已知残留缺口（v1.0.90 有意**不**在本批补，理由见 CHANGELOG 未收口）：
            # ASR 把「推拉窗」听成「推纱窗」时，上面的"先剔纱窗再找窗型词"会把
            # 窗型句洗成无窗句，于是 HassTurnOn{area} 仍会整区冒按并谎称"开了"
            # （现场 10:26 复现）。纯词法判据修不了它——「纱窗」本身是合法 cover
            # 词，一律按"含窗字"拦会误杀「打开客厅的窗帘」这类正常句。
            # 正解＝扇出前用状态缓存**预演**该 area 实体可开关性（存在 sensor/
            # number/button/media_player 等不支持 turn_on 的实体，或可开关实体
            # 不唯一 ⇒ 如实失败并要求指名），属下一批（需 ha_client 暴露按区
            # 域枚举 + 新行为钉），不在这里夹带半修。
            return None
        except Exception:
            return None

    # ── 话术生成 ────────────────────────────────────────────────
    def _klar_echo(self, plan: Plan) -> str:
        """klar 单步标准开关族 → 「原话目标词 + 方向动词」。不适用返回 ""（沿用
        引擎话术）：①意图不在开关族（亮度/温度/开合度等带数值的留引擎那句）；
        ②目标词拿不准（代词、复合残留、空）。永不抛。"""
        try:
            verb = _KLAR_ECHO_VERB.get(plan.intent)
            if not verb:
                return ""
            args = plan.args or {}
            raw = args.get("entity_id")
            eids = ([raw] if isinstance(raw, str) else
                    [e for e in (raw or []) if isinstance(e, str)])
            if eids and eids[0].split(".", 1)[0] == "lock":
                verb = _KLAR_ECHO_LOCK.get(plan.intent, verb)   # D7 锁语义反转
            word = echo_target(plan.utterance or "", str(args.get("area") or ""))
            # v1.5.8（问题2 工单）：词与实际执行设备真名不符 ⇒ 改播真名。
            # 改指轮让路（v1.1.15 D4 契约）：本轮发生过"离线→同名改指"时，word 与
            # 真名不符是**目标被替换**造成的，不是听岔，本闸"设备挑对了"的前提不
            # 成立；那条链的如实机制＝"原话术＋改指注"（test_offline_twin_repoint
            # 收口批钉着原话术不被吞）。桶读取与 _named() 同形：ContextVar 优先、
            # None 才回落共享表——直接读 self._repointed 会踩第四轮审计 P1 记过的
            # 同款病灶（真链路写的是任务桶，共享表恒空＝让路永不生效）。
            _rep = _REPOINTED.get()
            if _rep is None:
                _rep = self._repointed
            if word and len(eids) == 1 and not _rep:
                truth = self._echo_truth_word(word, eids[0], str(args.get("area") or ""))
                if truth:
                    logger.info("[执行] 回显词「%s」与实际设备真名不符 → 改播真名「%s」",
                                word, truth)
                    word = truth
            return f"{word}{verb}" if word else ""
        except Exception:  # noqa: BLE001
            logger.exception("[执行] 目标词回显异常 → 沿用引擎话术")
            return ""

    def _echo_truth_word(self, word: str, eid: str, area: str) -> str:
        """回显词与"实际执行的那台"对不上时给出真名替换词；**该不改就返回 ""**。

        现场形态（2026-10-15 现网日志）：说「打开办公室射灯」，STT 把「射灯」听成
        「设置」——klar 靠拼音模糊**仍把设备挑对了**（`light.ban_gong_shi_she_deng`，
        灯真开了），但 `_klar_echo` 按 2026-09-14 的设计"回显用户原话的词"，于是把
        听岔词原样念出＝「办公室设置开了」。播报对用户必须真实（v1.5.5 同一条原则），
        所以修在回显层：不动转写、不动裁决（裁决已对，动文本会污染 homophone 先验
        与审计取证），只让**播报落到真名**。

        判据保守到不发虚（宁漏不误改，方向与本仓"绝不凭空猜目标"一致）：
        · 只在**单 entity_id** 形进闸（多目标/域形/纯 area 形不动——批量承诺归 P1
          回执派生支 :1377 管，此处不重复）；
        · 真名只认 `ha._states` 快照的 friendly_name，**与 speech() 平铺支 :1921
        同一取法**（快照缺失/无 friendly_name ⇒ 返回 ""＝现行为逐字不变）；
        · 相容＝用户说的确是这台：全等 / word 是真名子串 / 真名剥区域后的设备段落进
          原话 / word 命中该 eid 的注册表别名（`_entity_alias`，:862 同形）⇒ 不改；
        · 不相容 ⇒ 播真名设备段（去掉英文型号后缀首段，与 query.say_name 同族口径）；
          真名不自带区域时补回区域，但**绝不重念**（v1.1.28「办公室的办公室空调」
          那条钉的同一规矩）。
        永不抛。
        """
        try:
            word = str(word or "").strip()
            if not word:
                return ""
            states = getattr(self.ha, "_states", None) or {}
            ent = states.get(eid)
            if not isinstance(ent, dict):
                return ""
            fn = str(((ent.get("attributes") or {}).get("friendly_name")) or "").strip()
            if not fn:
                return ""
            # ① 相容：照原样播（听对时的行为逐字不变）
            if word == fn or word in fn:
                return ""
            amap = getattr(self.ha, "_entity_alias", None) or {}
            if any(str(a).strip() == word for a in (amap.get(eid) or [])):
                return ""
            # v1.6.5（刀4·B1 根修）：旧取法 `core.split(" ")[0]` 在现网真形制上两头都错——
            # ①「客厅 吸顶灯」这类区域前缀名取到**区域段**（播「客厅开了」）；②「新 麦克风
            # 开关」父设备+子功能名取到**父设备首段**（播「新」），英文型号尾（办公室空调
            # Indicator Light）也会整段留场。现网 34 台里 32 台含空格名，9 条旧钉夹具全是
            # 不带空格名＝零覆盖（C 组假绿同族）。改取**最后一个含中文段**：区域/型号/英文
            # 尾天然被"最后+含中文"双判据滤掉，与 query.say_name 剥尾同族但更强；单段名
            # （「办公室射灯」）与剥区域后剩单段的旧行为逐字等价（stem=core），不引入漂移。
            core = fn.replace(area, "", 1).strip() if area else fn
            segs = [s for s in core.split(" ") if s]
            cn_segs = [s for s in segs
                       if any("一" <= c <= "鿿" for c in s)]
            stem = (cn_segs[-1] if cn_segs else core) or fn
            if stem and (stem in word or word in stem):
                return ""
            # ② 不相容：改播真名；真名不含区域时把区域补回（信息不减），含则不叠加
            if area and area not in fn:
                return f"{area}的{stem}" if stem != fn else f"{area}的{fn}"
            return stem
        except Exception:  # noqa: BLE001 —— 话术层任何意外都不该伤语音链，也不该改动作
            logger.exception("[执行] 回显真名闸异常 → 沿用原回显词")
            return ""

    def speech(self, plan: Plan, result: dict) -> str:
        args = plan.args
        intent = plan.intent
        # P4（2026-10-10）HA 原生场景：话术只说"已执行"，且这支只在回执成功时到达
        # （失败支在 run() 里走 zh_error，不会走到这里）——不写"观影模式已开启"这种
        # 我们并不知道的话（scene.turn_on 的 HA 应答本来就没有内容）。
        if intent == "TriggerHaScene":
            nm = str(args.get("name") or "").strip() or "场景"
            msg = result.get("message")
            if isinstance(msg, str) and msg.strip() \
                    and any("\u4e00" <= c <= "\u9fff" for c in msg):
                return msg if msg.endswith(("。", "！", "!", "了")) else msg + "了"
            return f"好的，{nm}已执行"
        # 场景
        if intent == "HassTriggerVoiceScene":
            msg = result.get("message")
            if msg and any("\u4e00" <= c <= "\u9fff" for c in msg):
                return msg if msg.endswith(("。", "！", "!", "了")) else msg + "了"
            name = getattr(plan, "scene_name", None) or args.get("trigger_phrase", "场景")
            return f"好的，{name}场景已执行"
        if intent == "HassCreateVoiceScene":
            x = str(args.get("trigger_phrase") or "").strip()
            return f"好的，场景已创建，说「{x}」就能触发" if x else "好的，场景已创建"
        if intent == "HassDeleteVoiceScene":
            return "好的，场景已删除"
        if intent == "HassListVoiceScenes":
            scenes = result.get("scenes") or []
            if not scenes:
                return "你还没有创建过语音场景"
            def _scene_name(s):
                # v1.1.38（外部审计 #7 复现成立）：本函数契约是"callers 永不炸"，
                # 而这三支对行内形态零守卫——`scenes` 条目是 str（存量脏数据/LLM 通道
                # 回的是名字串）时 `s.get` 直接 AttributeError，单腿计划经 :915 出口
                # 调 speech() 时**不在任何 try 内** ⇒ 异常直穿 run()、整轮播报哑。
                if isinstance(s, dict):
                    return str(s.get("name") or s.get("trigger_phrase") or "")
                return str(s or "") if not isinstance(s, (list, tuple, dict)) else ""

            names = "、".join(n for n in (_scene_name(s) for s in scenes[:6]) if n)
            return f"目前有这些场景：{names}"
        # 语音自动化（060401 集成引擎，v1.0.30 补 addon 话术；本地创建路径由
        # pipeline 出富回显，这里兜 LLM 工具通道）
        if intent == "HassCreateAutomation":
            return "好的，自动化已创建，条件满足就会执行"
        if intent == "HassDeleteAutomation":
            return "好的，自动化已删除"
        if intent == "HassUpdateAutomation":
            return "好的，自动化已更新"
        if intent == "HassListAutomations":
            autos = result.get("automations") or []
            if not autos:
                return "你还没有创建过语音自动化"
            return f"目前有 {len(autos)} 条语音自动化"
        # 空调温度直改（HA 内置意图改道）
        if intent == "HassClimateSetTemperature":
            t = args.get("temperature")
            area = args.get("area") or ""
            return f"好的，{area}空调已调到{t}度"
        if intent == "HassGetCurrentTime":
            return result.get("speech", {}).get("plain", {}).get("output", "") or "好的"
        # 解锁/上锁（v1.0.20 车道；真机名实相符话术，集成 intent_lock 返回 states 带 name）
        if intent in ("HassUnlock", "HassLock"):
            names = [s.get("name", "") for s in (result.get("states") or [])
                     if isinstance(s, dict) and s.get("success") and s.get("name")]
            who = "、".join(names[:3])
            verb = "已解锁" if intent == "HassUnlock" else "已上锁"
            return f"好的，{who}{verb}" if who else \
                ("好的，锁已打开" if intent == "HassUnlock" else "好的，已上锁")
        # control_targets 族（TurnDeviceOn/Off、ControlWindow、AdjustDeviceAttribute、SetDeviceMode）
        # 第四轮审计 C2：内层行守卫——{"control_targets":[None]} 旧形会在
        # _targets_speech 里 AttributeError，违本方法"callers 永不炸"的约定。
        targets = [t for t in (result.get("control_targets") or [])
                   if isinstance(t, dict)]
        if targets:
            return self._targets_speech(plan, targets)
        # v1.1.38（外部审计 #7）：条件本身就是崩点——HA 原生意图应答里 message 可能是
        # **dict**（`_normalize_result` 末支把 IntentResponse.speech 折成 message），
        # `(dict or "").strip()` → AttributeError 直穿 run()。非 str 一律**不当话术用**
        # （`str(dict)` 会播出去「{'plain': …}」噪音），继续往下走逐台真值支。
        _msg = result.get("message")
        if isinstance(_msg, str) and _msg.strip():
            msg = _msg.strip()
            return msg if any("\u4e00" <= c <= "\u9fff" for c in msg) else zh_error(msg)
        # P5.1（10-11 线上复测配套）：entity_id 平铺形的服务直调回执常是裸 success
        # （/api/services/* 应答没有文本）——话术按「动作 + 快照友好名」派生，点名实动
        # 设备，绝不只剩「好的」（P1 纪律：播报只来自执行回执，且不得把单台含糊掉）。
        # 只在无 control_targets/无 message 时进入；既有话术路径零改动。
        eid_raw = (args or {}).get("entity_id")
        eids = ([eid_raw] if isinstance(eid_raw, str) and "." in str(eid_raw)
                else [e for e in (eid_raw or []) if isinstance(e, str) and "." in str(e)])
        if eids and intent in ("HassTurnOn", "HassTurnOff", "HassToggle"):
            snapshot = getattr(self.ha, "_states", None) or {}
            names = []
            for eid in eids[:3]:
                ent = snapshot.get(str(eid)) or {}
                fn = str(((ent.get("attributes") or {}).get("friendly_name")) or "").strip()
                if fn and fn not in names:
                    names.append(fn)
            if names:
                _v = {"HassTurnOn": "开了", "HassTurnOff": "关了",
                      "HassToggle": "切换了"}[intent]
                return f"好的，{'、'.join(names)}{_v}"
        if result.get("states"):
            names = [s.get("name", "") for s in (result.get("states") or [])
                     if isinstance(s, dict) and s.get("success")]
            if plan.intent == "AdjustDeviceAttribute" and names:
                # v1.0.34：属性调节族不回 control_targets，旧话术只剩"已处理"
                # 丢数值（甚至因 raw 折叠只剩裸「好的」）——借 control_targets
                # 族同一模板按 state 名+slots 拼整句（如"射灯的亮度已设为10%"）。
                return self._targets_speech(plan, [{"name": n} for n in names])
            return f"好的，{'、'.join(names) if names else '设备'}已处理"
        if "success_count" in result:
            return "好的，已执行"
        return "好的"

    # 口径不足限定语的触发词：**只认显式"全部"词汇**。
    # 刻意不含 `is_whole_house` 那张表里的「家里/全家/整个家」——它们经常只是定语或名字
    # 的一部分（「把**家里**的小爱同学关掉」「打开**全家福**」），拿它们点亮限定语会
    # 硬说用户"要的是全部"，那是**新的不实陈述**。复核推翻的第一版正是栽在这类宽判据上。
    _SCOPE_WORDS_RE = re.compile(r"所有|全部|全都|统统|每个|各个|全屋|整屋|一率")

    def _scope_underdelivered(self, reply: str, plan: Plan, results=None,
                              flags=None) -> str:
        """说的是"全部"、执行的却是点形（没按区域/全屋扇出）⇒ 在句尾加一句如实限定。

        还要**把真办成的台补回播报**：P1 把 klar 那句按原话拼的话术置空后，回执派生路径
        在"单步＋点形"形态下只剩「好的」（本轮实测钉抓到的），光说"好的；这句要的是全部…"
        等于把办了哪台藏起来——用户最需要的那一半也不能丢。

        永不抛、永不改动作：这里只动话术。已有分因交代（离线/没成功/没动/不支持/查无）
        时不重复叠加——两种事实各说一次是本仓的铁律（见 bits 支）。
        """
        try:
            utt = plan.utterance or ""
            if not self._SCOPE_WORDS_RE.search(utt):
                return reply
            _flags = (flags if flags is not None
                      else (getattr(plan, "flags", None) or ()))
            if getattr(plan, "whole_house", False) or \
                    FLAG_AREA_BULK in (_flags or ()):
                return reply          # 确实按集合扇出过，无须限定
            text = reply or ""
            if any(k in text for k in ("没能确定", "没动", "没成功", "离线",
                                       "不支持", "没有找到", "本来就在")):
                return text
            # 真办成的台名。**两个来源，按可靠度排序**：① 本步回执的 control_targets
            # （集成侧回的行）；② 计划里的 entity_id 去 states 快照查友好名。
            # 为什么必须有②：P1 把 klar 的"原话回显"置空是对的（那句把整批承诺成已办），
            # 但标准 `HassTurnOff` 走 HA core 通道时回执常是折叠过的 `{"success": true}`
            # （本文件 1828 行的"raw 折叠"注释记过同族现象）⇒ 光弃用回显会把
            # "到底动了哪台"一起丢掉，诚实变成含糊（本轮实测钉抓到的正是这个）。
            proven: list = []

            def _push(nm):
                nm = str(nm or "").strip()
                if nm and nm not in proven:
                    proven.append(nm)

            for r in (results or []):
                if isinstance(r, dict):
                    for ct in (r.get("control_targets") or []):
                        if isinstance(ct, dict):
                            _push(ct.get("name"))
            if not proven:
                snapshot = getattr(self.ha, "_states", None) or {}
                raw = (plan.args or {}).get("entity_id")
                eids = [raw] if isinstance(raw, str) else list(raw or [])
                for eid in eids[:3]:
                    ent = snapshot.get(str(eid))
                    if isinstance(ent, dict):
                        _push(((ent.get("attributes") or {}).get("friendly_name")))
            done_part = ""
            named = [n for n in proven[:3] if n not in text]
            if named:
                done_part = ("「" + named[0] + "」这台办了" if len(named) == 1
                             else "「" + "、".join(named) + "」这几台办了")
            tail = "这句要的是全部，其余该动哪几台我没能确定，没敢代做"
            base = (text or "").rstrip("。")
            if done_part:
                if base in ("好的", ""):
                    # 别留「好的；」这种空壳字头：无主语时直接把办成的台接上去
                    base = "好的，" + done_part
                else:
                    base = base + "；" + done_part
            return base + "；" + tail
        except Exception:  # noqa: BLE001 话术层故障=原样播报
            logger.exception("[执行] 口径限定语异常（原样播报）")
            return reply

    def _targets_speech(self, plan: Plan, targets: list) -> str:
        names = "、".join([t.get("name", "") for t in targets if t.get("name")]) or "设备"
        areas = [t.get("area", "") for t in targets if t.get("area")]
        area = areas[0] if areas else ""
        # v1.1.28：区域继承补好后，friendly_name 自带房间名的实体（「办公室空调 Air
        # Conditioner」）会被拼成「办公室的办公室空调 …」——念出来是重复房间名。名字
        # 已经以该区域名开头时不再补前缀（只改播报，不改成败、不改目标）。
        head = f"{area}的" if area and not str(names).startswith(area) else ""
        args = plan.args
        intent = plan.intent
        # 锁语义反转（D7 兜底）。v1.7.5：判据与**执行侧**对齐——`_lock_domain_target(args)`
        # 就是 run() 里判"这一步是不是锁"用的那一个函数，名字含「锁」只留作兜底。
        # 旧形单靠字面 ⇒ 实体名叫"大门"的锁：动作按 D7 真去 lock/unlock，话却播成
        # "大门关了/大门打开了"＝与动作相反（用户以为门关上了，实际刚解锁）。
        # 同一条语义两处两套判据＝本仓反复记过的"两处各写一份就总有一处漏"。
        lockish = bool(_lock_domain_target(args)) or any(
            "锁" in (t.get("name") or "") for t in targets)
        if lockish:
            if intent == "TurnDeviceOn":
                return f"好的，{head}{names}已上锁"
            if intent == "TurnDeviceOff":
                return f"好的，{head}{names}已解锁"
        # v1.2.10 区域批量（「关闭展厅所有设备」一次真动好几台）：逐台念名会播成
        # 半分钟（.91 展厅一个区就 31 个实体），改按台数收口。台数取**回执里确证
        # 成功的那些行归并出的设备数**而不是请求数——宁少报不多报（与 `_receipt` 同一口径）；
        # ≤2 台仍逐台点名，两台设备靠名字分得清，念数反而丢信息。放在锁语义之后：
        # 计数形没有名字可判，门锁批量得先按 D7 反转口径念出来。
        if _area_bulk_slot(args):
            # 按**设备**数，不按回执行数：集成侧 `control_targets` 是去重后的**实体**行，
            # 一台三路开关模块会念成"3 台都关了"（v1.2.10 对抗复核 A3）。
            # 拿不到 entity_id（旧集成/窗侧形制）时 `_bulk_dev_count` 回 0 ⇒ 退回行数，
            # 与现版一致，绝不因为"数不出设备"就把 3 台念成 1 台。
            n_bulk = self._bulk_dev_count(targets) or len(targets)
            _bulk_verb = {"TurnDeviceOn": "打开了", "TurnDeviceOff": "关了",
                          "PauseDevice": "暂停了"}.get(intent)
            if n_bulk > 2 and _bulk_verb:
                # 「展厅 5 台都关了」——不复用 head（head 是「展厅的」，接数字会念成
                # "展厅的5 台"），区域名后带一个空格；无区域时不编区域。
                who = f"{area} " if area else ""
                return f"好的，{who}{n_bulk} 台都{_bulk_verb}"
        if intent == "TurnDeviceOn":
            return f"好的，{head}{names}打开了"
        if intent == "TurnDeviceOff":
            return f"好的，{head}{names}关了"
        if intent == "PauseDevice":            # v1.0.42 家电族（扫地机器人/电视/窗帘）
            return f"好的，{head}{names}暂停了"
        if intent == "ControlWindow":
            if args.get("speed") is not None:
                # 开窗器速度/力度参数（网关 v1.4.3+ number 滑动条）：集成端
                # 正常回中文 message，此分支兜 message 缺失
                return f"好的，{head}{names}速度已设为{args['speed']}%"
            if args.get("strength") is not None:
                return f"好的，{head}{names}力度已设为{args['strength']}%"
            if args.get("position") is not None:
                # 百分比开度（集成端正常会带中文 message 直播；此分支兜底）
                return f"好的，{head}{names}开到{args['position']}%"
            act = ACT_CN.get(str(args.get("action", "")).lower(), "调节")
            return f"好的，{head}{names}已{act}"
        if intent == "AdjustDeviceAttribute":
            attr = ATTR_CN.get(args.get("attribute", ""), args.get("attribute", ""))
            delta = str(args.get("delta", ""))
            if args.get("attribute") == "color":
                delta = color_word(delta) or delta   # #RRGGBB 念进 TTS 是噪音
            if delta.startswith("+") or delta.startswith("-"):
                up = delta.startswith("+")
                verb = {"brightness": ("调亮", "调暗"), "fan_speed": ("调大", "调小"),
                        "temperature": ("调高", "调低"), "position": ("开大", "关小"),
                        "color_temperature": ("调冷", "调暖")}.get(args.get("attribute"), ("调高", "调低"))
                return f"好的，{head}{names}的{attr}{verb[0] if up else verb[1]}了" if attr else f"好的，已调节{names}"
            if args.get("attribute") == "temperature":
                return f"好的，{head}{names}温度调到{delta}度了"
            # 第四轮审计 P2：湿度同属百分比量纲（humidifier 域只认 %）——旧表漏它，
            # 播成"湿度已设为 60 档"；极值档（max/min，LLM 通道声明可用）同样不得
            # 念英文，按 admin_api 的中文映射播"最大/最小"。
            _sp_cn = {"max": "最大", "min": "最小", "high": "最大", "low": "最小"}.get(delta)
            if _sp_cn:
                return f"好的，{head}{names}的{attr}已设为{_sp_cn}"
            unit = ("%" if args.get("attribute") in ("brightness", "position", "humidity")
                    # 色温/颜色无量纲可播：K 与 # 念出来只是噪音（「色温已设为
                    # 4000」「颜色已设为暖白」），v1.1.1 把原 `attr != '色温'`
                    # 单点判断扩成集合，颜色族加入后不再漏。
                    else "" if args.get("attribute") in ("color_temperature", "color")
                    else "档")
            return f"好的，{head}{names}的{attr}已设为{delta}{unit}".replace("档档", "档")
        if intent == "SetDeviceMode":
            mode = MODE_CN.get(args.get("mode", ""), args.get("mode", ""))
            return f"好的，{head}{names}已切到{mode}模式"
        # 未知成功
        return f"好的，{head}{names}已处理"
