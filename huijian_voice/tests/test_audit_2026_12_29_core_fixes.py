# -*- coding: utf-8 -*-
"""2026-12-29 语音加载项深度审计：核心修复钉（H1/H2/H3/M6/M7/L14）。

本文件只钉本次 core 修复的行为，不改既有测试：
  · H1 `_build_actions` 接入「点名设备查无」闸（创建/修改场景与自动化共用）；
  · H2 复合链逐步携带 Plan.flags，执行器按当前步旗标选直调/批量路径；
  · H3 风险确认环按实体族分域（锁 / 安防），安防话术用撤防/布防；
  · M6 列自动化失败清掉旧清单回指锚点（防止「删第1条」跨类删场景）；
  · M7 LLM 工具通道复用流水线过宽/查无/歧义闸；
  · L14 `_spec_of`/`_note_target` 记录 args → extra_steps 的**最后一个**具名目标。
"""
import asyncio
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.agent import Agent                                    # noqa: E402
from core.executor import Executor                              # noqa: E402
from core.nlu.fast_path import (FLAG_AREA_BULK, FLAG_CTX_RELAY,  # noqa: E402
                                FLAG_PRONOUN_TARGET, Plan)
from core.nlu import targets as _T                              # noqa: E402
from tests.test_experience_batch import Lane, PSettings, _pipe   # noqa: E402
from tests.test_pipeline_creation import (FakeScenes, Recorder,  # noqa: E402
                                          _RegHa, _casc,
                                          _pipe as _creation_pipe,
                                          _pipe_reg)


@pytest.fixture(autouse=True)
def _isolate_dynamic_vocab():
    """动态词表是模块级态：单测隔离，防止跨文件顺序污染（同 test_pipeline_creation）。"""
    _T.clear_vocab()
    yield
    _T.clear_vocab()


class _SvcHA:
    """执行/管家夹具：states 快照 + 两条外发通道都记账（直调 vs intent）。"""

    def __init__(self, states=None, areas=None):
        self._states = states or {}
        self._areas = areas or {}
        self._entity_area = {}
        self._entity_alias = {}
        self.svc_calls = []
        self.intent_calls = []

    async def states(self):
        return self._states

    async def refresh_states(self, force=False):
        return None

    async def handle_intent(self, name, data, timeout=10.0):
        self.intent_calls.append((name, dict(data or {})))
        return {"success": True, "message": "好"}

    async def call_service(self, domain, service, data, timeout=10.0):
        self.svc_calls.append((domain, service, dict(data or {})))
        return {"success": True}

    async def fire_event(self, name, data):
        return None

    def states_stale(self):
        return ""


class _RecExec(Executor):
    """真执行器 + 记录每次 run 的 plan（要同时看执行通道与 merged 装配）。"""

    def __init__(self, ha):
        super().__init__(ha)
        self.plans = []

    async def run(self, plan):
        self.plans.append(plan)
        return await super().run(plan)


class _Recorder:
    """LLM 工具通道的执行器替身：只记 plan，不真动设备。"""

    def __init__(self):
        self.plans = []

    async def run(self, plan):
        self.plans.append(plan)
        return True, "办了"


class _ListFailRecorder(Recorder):
    """列出自动化固定失败；其余照常成功（M6 复现：场景已列、自动化读不到）。"""

    async def run_raw(self, plan):
        self.calls.append(plan)
        if plan.intent == "HassListAutomations":
            return False, {"success": False, "message": "boom"}
        return True, {"success": True}


# ══ H1：创建/修改动作构造器接入「点名设备查无」闸 ═════════════════════
_HOME_LIGHT_LOCK = {
    "light.ke_ting_she_deng": {
        "entity_id": "light.ke_ting_she_deng", "state": "off",
        "attributes": {"friendly_name": "客厅射灯"}},
    "light.tai_deng": {
        "entity_id": "light.tai_deng", "state": "off",
        "attributes": {"friendly_name": "台灯"}},
    "lock.ru_hu_men_suo": {
        "entity_id": "lock.ru_hu_men_suo", "state": "locked",
        "attributes": {"friendly_name": "入户门锁"}},
}


def test_h1_creation_rejects_absent_lamp_name():
    ex = Recorder()
    r = _casc(_pipe_reg(_RegHa(states=_HOME_LIGHT_LOCK), ex),
              "当我说回家就关掉会飞的灯")
    assert r.ok is False and r.source == "no_such_device", (r.ok, r.source, r.text)
    assert "没有找到对应的设备" in r.text and "会飞的灯" in r.text, r.text
    assert ex.calls == [], f"不存在的设备名仍被入库成泛称：{ex.calls}"


def test_h1_creation_rejects_absent_lock_name():
    """锁类同样必须在创建时拒收——「关闭会飞的门锁」绝不能入库等触发时解锁。"""
    ex = Recorder()
    r = _casc(_pipe_reg(_RegHa(states=_HOME_LIGHT_LOCK), ex),
              "当我说回家就关闭会飞的门锁")
    assert r.ok is False and r.source == "no_such_device", (r.ok, r.source, r.text)
    assert "没有找到对应的设备" in r.text and "会飞的门锁" in r.text, r.text
    assert ex.calls == [], f"不存在的锁名仍被入库：{ex.calls}"


def test_h1_scene_modify_rejects_absent_named_device():
    """修改场景共用 `_build_actions`：新动作查无 ⇒ 整单拒收，旧场景零改动。"""
    ex = Recorder()
    p = _creation_pipe(scenes=FakeScenes(("晚安",)), executor=ex)
    p.ha = _RegHa(states=_HOME_LIGHT_LOCK)
    r = _casc(p, "把场景晚安改成关掉会飞的灯")
    assert r.ok is False and r.source == "no_such_device", (r.ok, r.source, r.text)
    assert "会飞的灯" in r.text, r.text
    assert ex.calls == [], f"旧场景被删/新动作被写入：{ex.calls}"


def test_h1_valid_target_still_creates():
    """防止把正常设备名/泛称误拒：闸本身回空即照常创建。"""
    ex = Recorder()
    ha = _RegHa(areas={"a1": "办公室", "a2": "客厅"},
                states=_HOME_LIGHT_LOCK)
    r = _casc(_pipe_reg(ha, ex),
              "当我说回家就关闭客厅射灯")
    assert r.ok is True, r.text
    made = [p for p in ex.calls if p.intent == "HassCreateVoiceScene"]
    assert made and made[-1].args["actions"][0]["intent"] == "TurnDeviceOff", ex.calls


# ══ H2：复合链每条腿携带 flags，执行器按当前步旗标判定 ═══════════════════
def _states_two_lights():
    return {
        "light.a": {"entity_id": "light.a", "state": "on",
                    "attributes": {"friendly_name": "办公室射灯"}},
        "light.b": {"entity_id": "light.b", "state": "on",
                    "attributes": {"friendly_name": "台灯"}},
    }


def _pronoun_plan():
    return Plan(intent="TurnDeviceOff", args={}, source="t0",
                utterance="关掉它", trace=["代词目标:它→待上下文注入"])


def test_h2_pronoun_first_leg_uses_plan_flags_for_direct_call():
    """代词继承腿在链首：merged.flags 必须带上 FLAG_CTX_RELAY ⇒ 直调服务。"""
    async def go():
        ha = _SvcHA(_states_two_lights())
        ex = _RecExec(ha)
        fp = Lane(table={
            "关掉它": _pronoun_plan(),
            "关掉台灯": Plan(
                intent="TurnDeviceOff",
                args={"target": [{"devices": [{"name": "台灯",
                                                "domains": ["light"]}]}]},
                source="t0", utterance="关掉台灯"),
        })
        kl = Lane(table={
            "打开办公室射灯": Plan(
                intent="HassTurnOn", args={"entity_id": "light.a"},
                source="klar", utterance="打开办公室射灯"),
        })
        p = _pipe(fp=fp, kl=kl, ex=ex, ha=ha)
        r1 = await p.handle("打开办公室射灯", origin="o")
        assert r1.ok and p._last_target["o"]["kind"] == "entity_id"
        ha._states["light.a"]["state"] = "on"
        ex.plans.clear()
        ha.svc_calls.clear()
        ha.intent_calls.clear()
        r2 = await p.handle("关掉它，然后关掉台灯", origin="o")
        assert r2.ok, r2.text
        merged = ex.plans[0]
        assert FLAG_CTX_RELAY in merged.flags, merged.flags
        assert isinstance(merged.extra_steps[0]["flags"], list), merged.extra_steps
        assert ("homeassistant", "turn_off",
                {"entity_id": "light.a"}) in ha.svc_calls, ha.svc_calls
        assert not [n for n, _ in ha.intent_calls
                    if n in ("HassTurnOff", "HassTurnOn")], ha.intent_calls

    asyncio.run(go())


def test_h2_pronoun_later_leg_uses_step_flags_for_direct_call():
    """代词继承腿在链中/链后：执行器必须读该 step 自己的 flags（不是只看顶层）。"""
    async def go():
        ha = _SvcHA(_states_two_lights())
        ex = _RecExec(ha)
        fp = Lane(table={"关掉它": _pronoun_plan()})
        kl = Lane(table={
            "打开办公室射灯": Plan(
                intent="HassTurnOn", args={"entity_id": "light.a"},
                source="klar", utterance="打开办公室射灯"),
        })
        p = _pipe(fp=fp, kl=kl, ex=ex, ha=ha)
        r = await p.handle("打开办公室射灯然后关掉它", origin="o2")
        assert r.ok, r.text
        merged = ex.plans[0]
        assert FLAG_CTX_RELAY in merged.extra_steps[0]["flags"], merged.extra_steps
        assert ("homeassistant", "turn_off",
                {"entity_id": "light.a"}) in ha.svc_calls, ha.svc_calls
        assert not [n for n, _ in ha.intent_calls
                    if n in ("HassTurnOff", "HassTurnOn")], ha.intent_calls

    asyncio.run(go())


def test_h2_legacy_extra_steps_without_flags_fall_back_to_plan_flags():
    """兼容老调用方：extra_steps 项不带 flags 键 ⇒ 沿用 plan.flags（旧行为）。"""
    ha = _SvcHA({"light.a": {
        "entity_id": "light.a", "state": "on",
        "attributes": {"friendly_name": "办公室射灯"}}})
    plan = Plan(
        intent="HassTurnOn", args={"entity_id": "light.a"}, source="t0",
        utterance="打开办公室射灯", flags={FLAG_CTX_RELAY},
        extra_steps=[{"name": "HassTurnOff",
                      "args": {"entity_id": "light.a"}, "source": "t0"}])
    ok, _ = asyncio.run(Executor(ha).run(plan))
    assert ok
    assert ("homeassistant", "turn_off",
            {"entity_id": "light.a"}) in ha.svc_calls, ha.svc_calls


def test_h2_chain_steps_carry_area_bulk_flag():
    """FLAG_AREA_BULK 同样随腿搬运（链首旗标留在 merged，不混入后腿）。"""
    fp = Lane(table={
        "打开台灯": Plan(
            intent="TurnDeviceOn",
            args={"target": [{"devices": [{"name": "台灯",
                                            "domains": ["light"]}]}]},
            source="t0", utterance="打开台灯"),
        "关闭办公室所有灯": Plan(
            intent="TurnDeviceOff",
            args={"target": [{"area": "办公室",
                              "devices": [{"name": "",
                                           "domains": ["light"]}]}]},
            source="t0", utterance="关闭办公室所有灯",
            flags={FLAG_AREA_BULK}),
    })
    ha = _SvcHA({"light.a": {
        "entity_id": "light.a", "state": "on",
        "attributes": {"friendly_name": "台灯"}}},
        areas={"a1": "办公室"})
    p = _pipe(fp=fp, kl=Lane(table={}), ha=ha)
    _reply, merged, _plans, _end = asyncio.run(
        p._chain_decide("打开台灯然后关闭办公室所有灯", "o3"))
    assert merged is not None
    assert FLAG_AREA_BULK not in merged.flags, merged.flags
    assert merged.extra_steps[0]["flags"] == [FLAG_AREA_BULK], merged.extra_steps


# ══ H3：风险确认环按实体族分流（锁 / 安防） ═══════════════════════════
def _alarm_state():
    return {
        "alarm_control_panel.home": {
            "entity_id": "alarm_control_panel.home", "state": "armed_away",
            "attributes": {"friendly_name": "安防主机"}},
        "light.x": {"entity_id": "light.x", "state": "off",
                    "attributes": {"friendly_name": "射灯"}},
    }


def _alarm_plan(intent="HassTurnOff", eid="alarm_control_panel.home"):
    return Plan(intent=intent, args={"entity_id": eid}, source="klar",
                utterance="撤防", trace=[intent])


def test_h3_alarm_only_disarm_hangs_confirm_ring_with_correct_wording():
    p = _pipe(ha=_SvcHA(_alarm_state()))
    r = p._confirm_ask(_alarm_plan(), "Oalarm")
    assert r is not None and r.source == "confirm" and r.ok, (r and r.source, r and r.text)
    assert "撤防" in r.text and "解锁" not in r.text and "上锁" not in r.text, r.text
    assert p._confirm.get("Oalarm"), "只有安防、没有锁的家必须照常挂确认环"


def test_h3_alarm_only_arm_hangs_ring_with_arm_wording():
    p = _pipe(ha=_SvcHA(_alarm_state()))
    r = p._confirm_ask(_alarm_plan("HassLock"), "Oarm")
    assert r is not None and r.source == "confirm", (r and r.source, r and r.text)
    assert "布防" in r.text and "解锁" not in r.text and "上锁" not in r.text, r.text
    assert p._confirm.get("Oarm")


def test_h3_no_alarm_replies_truthfully_no_alarm_device():
    p = _pipe(ha=_SvcHA({
        "light.x": {"entity_id": "light.x", "state": "off",
                    "attributes": {"friendly_name": "射灯"}}}))
    r = p._confirm_ask(_alarm_plan(), "Onoalarm")
    assert r is not None and r.source == "no_such_device" and r.ok is False
    assert "安防" in r.text and "撤防" in r.text and "没执行" in r.text, r.text
    assert "锁" not in r.text, r.text
    assert "Onoalarm" not in p._confirm
    # 反向动词同理：HassLock→布防，不得念成上锁/解锁
    r2 = p._confirm_ask(_alarm_plan("HassLock"), "Onoalarm2")
    assert r2 is not None and r2.source == "no_such_device"
    assert "布防" in r2.text and "安防" in r2.text and "锁" not in r2.text, r2.text
    assert "Onoalarm2" not in p._confirm


def test_h3_lock_and_alarm_each_keep_their_own_family_and_wording():
    states = _alarm_state()
    states["lock.front_door"] = {
        "entity_id": "lock.front_door", "state": "locked",
        "attributes": {"friendly_name": "大门锁"}}
    p = _pipe(ha=_SvcHA(states))
    r_alarm = p._confirm_ask(_alarm_plan(), "Oalarm")
    assert r_alarm is not None and r_alarm.source == "confirm"
    assert "撤防" in r_alarm.text and "解锁" not in r_alarm.text, r_alarm.text
    lock_plan = Plan(intent="HassUnlock",
                     args={"entity_id": "lock.front_door"}, source="klar",
                     utterance="解锁大门", trace=["HassUnlock"])
    r_lock = p._confirm_ask(lock_plan, "Olock")
    assert r_lock is not None and r_lock.source == "confirm"
    assert "解锁" in r_lock.text and "撤防" not in r_lock.text, r_lock.text


def test_h3_alarm_target_shape_uses_alarm_domain_not_lock():
    """慧尖 target 形态（name/domains）同样按安防域分流。"""
    states = _alarm_state()
    p = _pipe(ha=_SvcHA(states))
    plan = Plan(
        intent="TurnDeviceOff",
        args={"target": [{"devices": [{"name": "家庭安防系统",
                                        "domains": ["alarm_control_panel"]}]}]},
        source="t0", utterance="关闭家庭安防")
    r = p._confirm_ask(plan, "Oshape")
    assert r is not None and r.source == "confirm", (r and r.source, r and r.text)
    assert "撤防" in r.text and "家庭安防系统" in r.text, r.text
    assert "解锁" not in r.text and "上锁" not in r.text, r.text


# ══ M6：列自动化失败清掉旧场景锚点（删第1条不得跨类删） ═════════════════
def test_m6_failed_automation_list_clears_stale_scene_anchor():
    ex = _ListFailRecorder()
    pipe = _creation_pipe(scenes=FakeScenes(("晚安", "午休")), executor=ex)
    r1 = _casc(pipe, "有哪些场景")
    assert r1.ok and pipe._peek_last_list("test") == "scene"
    r2 = _casc(pipe, "列出自动化")
    assert r2.ok is False and "读不到自动化列表" in r2.text, r2.text
    assert pipe._peek_last_list("test") is None, "列自动化失败后旧场景锚点仍在"
    r3 = _casc(pipe, "删第1条")
    assert r3.ok is False and "先说" in r3.text, r3.text
    assert not [p for p in ex.calls if p.intent == "HassDeleteVoiceScene"], \
        f"旧场景被跨类删除：{[(p.intent, p.args) for p in ex.calls]}"


# ══ M7：LLM 工具通道复用流水线级目标闸 ═════════════════════════════════
def _llm_env(states=None, areas=None):
    ha = _SvcHA(states or {}, areas=areas)
    pipe = _pipe(ha=ha)
    rec = _Recorder()
    agent = Agent(pipe.settings, ha, rec, pipeline=pipe)
    return agent, pipe, rec, ha


def test_m7_llm_overbroad_area_plan_refused_before_executor():
    agent, _pipe_, rec, _ha = _llm_env({
        "light.ke_ting_she_deng": {
            "entity_id": "light.ke_ting_she_deng", "state": "off",
            "attributes": {"friendly_name": "客厅射灯"}},
        "climate.ke_ting_kong_tiao": {
            "entity_id": "climate.ke_ting_kong_tiao", "state": "off",
            "attributes": {"friendly_name": "客厅空调"}},
    }, areas={"a1": "客厅"})
    ok, say = asyncio.run(agent._tool(
        "TurnDeviceOn", {"target": [{"devices": [{"name": "客厅"}]}]}, "打开客厅"))
    assert ok is False, (ok, say)
    assert "客厅" in say and "不止一台" in say, say
    assert rec.plans == [], f"过宽目标仍下发到执行器：{rec.plans}"


def test_m7_llm_named_absent_plan_refused():
    agent, _pipe_, rec, _ha = _llm_env({
        "light.she_deng": {
            "entity_id": "light.she_deng", "state": "off",
            "attributes": {"friendly_name": "射灯"}},
    })
    ok, say = asyncio.run(agent._tool(
        "TurnDeviceOn",
        {"target": [{"devices": [{"name": "灯", "domains": ["light"]}]}]},
        "打开会飞的灯"))
    assert ok is False, (ok, say)
    assert "没有找到对应的设备" in say and "会飞的灯" in say, say
    assert rec.plans == [], f"点名查无仍下发到执行器：{rec.plans}"


def test_m7_llm_ambiguous_plan_refused_without_polluting_confirm_state():
    agent, pipe, rec, _ha = _llm_env({
        "light.a": {"entity_id": "light.a", "state": "off",
                    "attributes": {"friendly_name": "射灯"}},
        "light.b": {"entity_id": "light.b", "state": "off",
                    "attributes": {"friendly_name": "台灯"}},
    })
    ok, say = asyncio.run(agent._tool(
        "TurnDeviceOn",
        {"target": [{"devices": [{"name": "灯", "domains": ["light"]}]}]},
        "打开灯"))
    assert ok is False, (ok, say)
    assert "射灯" in say and "台灯" in say and "名字相近" in say, say
    assert pipe._confirm == {}, f"LLM 工具通道污染了真人确认环：{pipe._confirm}"
    assert rec.plans == []


def test_m7_llm_valid_plan_still_executes():
    agent, _pipe_, rec, _ha = _llm_env({
        "light.she_deng": {
            "entity_id": "light.she_deng", "state": "off",
            "attributes": {"friendly_name": "射灯"}},
    })
    ok, say = asyncio.run(agent._tool(
        "TurnDeviceOn",
        {"target": [{"devices": [{"name": "射灯", "domains": ["light"]}]}]},
        "打开射灯"))
    assert ok is True and say == "办了", (ok, say)
    assert [p.intent for p in rec.plans] == ["TurnDeviceOn"], rec.plans


def test_m7_agent_constructor_stays_backwards_compatible():
    ha = _SvcHA({})
    rec = _Recorder()
    assert Agent(PSettings({"llm.enabled": True}), ha, rec).pipeline is None
    assert Agent(PSettings({"llm.enabled": True}), ha, rec,
                 pipeline=object()).pipeline is not None


# ══ L14：一步多目标 klar 计划焦点记末个具名目标 ═════════════════════
def test_l14_spec_of_and_note_target_use_last_extra_step_target():
    first = {"devices": [{"name": "客厅射灯", "domains": ["light"]}]}
    second = {"devices": [{"name": "卧室灯", "domains": ["light"]}]}
    plan = Plan(
        intent="TurnDeviceOn", args={"target": [first]}, source="klar",
        utterance="打开客厅射灯和卧室灯",
        extra_steps=[{"name": "TurnDeviceOn",
                      "args": {"target": [second]}, "source": "klar"}])
    p = _pipe()
    spec = p._spec_of(plan)
    assert spec and spec["kind"] == "target" and spec["target"] == [second], spec
    p._note_target("o", plan)
    assert p._last_target["o"]["target"] == [second], p._last_target
    pron = Plan(intent="TurnDeviceOff", args={}, source="t0",
                utterance="关掉它", flags={FLAG_PRONOUN_TARGET})
    out = p._apply_context(pron, "关掉它", "o")
    assert out is not None and out.args.get("target") == [second], out and out.args


def test_l14_scene_entity_exclusion_still_holds():
    p = _pipe()
    scene_plan = Plan(intent="TriggerHaScene",
                      args={"entity_id": "scene.guan_ying", "name": "观影"},
                      source="scene", utterance="观影场景")
    assert p._spec_of(scene_plan) is None
