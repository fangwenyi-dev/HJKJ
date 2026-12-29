# -*- coding: utf-8 -*-
"""v1.7.19 语音加载项核心修复回归钉（R1/R2/R3/R4，2026-12-29 深审复核批）。

本文件自包含（不依赖其它测试文件的桩件），独立可跑：
  R3  LLM 写场景/自动化嵌套动作绕过目标闸 → 逐 action 过过宽/点名查无/歧义闸；
  R4  模型整树替换丢 extras → 删旧树备份前迁移校验通过的附属，坏文件不迁；
  R1  裸空调澄清读陈旧/空快照 → 改 async 经 states() 取数，不可达/失效如实降级；
  R2  裸空调澄清话术失真 → 过滤聚合实体、同区域多台列可区分友好名、设备词随原句。

纪律：所有断言只钉行为，零执行/零外呼的反向臂与正向臂成对；不削弱任何安全断言。
"""
import asyncio
import hashlib
import io
import json
import sys
import tarfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.agent import Agent                       # noqa: E402
from core.model_store import ModelStore            # noqa: E402
from core.nlu import targets as _T                 # noqa: E402
from core.nlu.fast_path import Plan                # noqa: E402
from core.pipeline import Pipeline                 # noqa: E402


@pytest.fixture(autouse=True)
def _isolate_dynamic_vocab():
    """动态词表是模块级态：单测隔离，防跨文件顺序污染（同 test_pipeline_creation）。"""
    _T.clear_vocab()
    yield
    _T.clear_vocab()


# ── 自包含桩件 ──────────────────────────────────────────────────────
class _S:
    def __init__(self, **kw):
        self.d = {"nlu.textcnn_enabled": False, "llm.enabled": False, **kw}

    def get(self, k, default=None):
        if k in self.d:
            return self.d[k]
        cur = self.d
        for part in k.split("."):
            if not isinstance(cur, dict) or part not in cur:
                return default
            cur = cur[part]
        return cur


class _Recorder:
    """执行桩：记录 Plan，恒定成功（不真动设备）。"""

    def __init__(self, ok=True):
        self.calls = []
        self.ok = ok

    async def run(self, plan):
        self.calls.append(plan)
        return self.ok, "办了"

    async def run_raw(self, plan):
        self.calls.append(plan)
        return self.ok, {"success": self.ok}


class _FakeAgent:
    """LLM 桩：任何 answer 调用都计数（验证零外呼）。"""

    def __init__(self):
        self.enabled = True
        self.calls = 0

    async def answer(self, text, history):
        self.calls += 1
        yield "这是大模型的回答"


class _StubKlar:
    async def match(self, text, origin=""):
        return None


class _FakeScenes:
    def __init__(self, triggers=()):
        self._t = list(triggers)

    @property
    def triggers(self):
        return self._t

    def all(self):
        return []

    def check(self, text):
        return text if text in self._t else None

    def needs_blocking(self):
        return False

    def refresh_soon(self):
        pass

    async def refresh(self, force=False):
        pass

    async def verify_or_refresh(self, phrase):
        return True


class _HA:
    """HA 替身：states 快照 + 区域注册表 + async states()（计调用次数）。

    `states_stale()` 返回 `_stale`（默认 ""＝新鲜）；`_boom=True` 时 states()
    抛错模拟 HA 不可达。与真客户端「states() 自带 TTL 刷新 + states_stale 口径」同形。
    """

    def __init__(self, states=None, areas=None, entity_area=None,
                 stale="", boom=False):
        self._states = states or {}
        self._areas = areas or {}
        self._entity_area = entity_area or {}
        self._entity_alias = {}
        self._stale = stale
        self._boom = boom
        self.states_calls = 0

    async def states(self):
        self.states_calls += 1
        if self._boom:
            raise RuntimeError("HA unreachable")
        return dict(self._states)

    async def refresh_states(self, force=False):
        return None

    def states_stale(self):
        return self._stale

    async def handle_intent(self, name, data, timeout=10.0):
        return {"success": True, "message": "好"}

    async def call_service(self, domain, service, data, timeout=10.0):
        return {"success": True}


def _mk_pipe(ha, ex=None, ag=None, **set_kw):
    return Pipeline(_S(**set_kw), ha=ha, scenes=_FakeScenes(), textcnn=None,
                    executor=ex or _Recorder(), agent=ag, klar=_StubKlar())


def _casc(pipe, text, origin="test"):
    return asyncio.run(pipe._cascade(text, origin))


def _ent(eid, name, state="off"):
    return {eid: {"entity_id": eid, "state": state,
                  "attributes": {"friendly_name": name}}}


# ══ R3：LLM 写场景/自动化嵌套动作过目标闸 ═════════════════════════════
_R3_STATES = {
    "light.ke_ting_she_deng": {
        "entity_id": "light.ke_ting_she_deng", "state": "off",
        "attributes": {"friendly_name": "客厅射灯"}},
}
_R3_AREAS = {"a1": "客厅", "a2": "卧室"}
_R3_EAREA = {"light.ke_ting_she_deng": "a1"}


def _llm_env(states=None, areas=None, entity_area=None, **set_kw):
    ha = _HA(states if states is not None else _R3_STATES,
             areas if areas is not None else _R3_AREAS,
             entity_area if entity_area is not None else _R3_EAREA)
    pipe = _mk_pipe(ha, **set_kw)
    rec = _Recorder()
    pipe.executor = rec
    agent = Agent(pipe.settings, ha, rec, pipeline=pipe)
    return agent, pipe, rec, ha


def _scene(actions, trigger="回家"):
    return {"trigger_phrase": trigger, "actions": actions}


def test_r3_scene_overbroad_area_name_refused():
    """场景动作里 name=客厅（区域当设备名、空 domains）必须拒收整单，零入库。"""
    agent, _p, rec, _ha = _llm_env()
    args = _scene([{"intent": "TurnDeviceOn",
                    "params": {"target": [{"devices": [{"name": "客厅"}]}]}}])
    ok, say = asyncio.run(agent._tool("HassCreateVoiceScene", args,
                                      "当我说回家就打开客厅"))
    assert ok is False, (ok, say)
    assert "客厅" in say and "不止一台" in say, say
    assert rec.calls == [], f"过宽嵌套目标仍入库：{rec.calls}"


def test_r3_scene_absent_named_device_refused_creation_utterance():
    """创建句式原话（当我说X就…）里的查无设备名同样拒——前缀不得让闸空转。"""
    agent, _p, rec, _ha = _llm_env()
    args = _scene([{"intent": "TurnDeviceOff",
                    "params": {"target": [{"devices": [
                        {"name": "会飞的灯", "domains": ["light"]}]}]}}])
    ok, say = asyncio.run(agent._tool("HassCreateVoiceScene", args,
                                      "当我说回家就关掉会飞的灯"))
    assert ok is False, (ok, say)
    assert "没有找到对应的设备" in say and "会飞的灯" in say, say
    assert rec.calls == [], f"查无嵌套目标仍入库：{rec.calls}"


def test_r3_scene_absent_refused_even_when_utterance_differs():
    """复现原形：原话与动作名不一致时，动作里点名的查无设备仍须拒（名字补证）。"""
    agent, _p, rec, _ha = _llm_env()
    args = _scene([{"intent": "TurnDeviceOff",
                    "params": {"target": [{"devices": [
                        {"name": "会飞的灯", "domains": ["light"]}]}]}}])
    ok, say = asyncio.run(agent._tool("HassCreateVoiceScene", args,
                                      "当我说回家就打开客厅"))
    assert ok is False, (ok, say)
    assert "没有找到对应的设备" in say and "会飞的灯" in say, say
    assert rec.calls == []


def test_r3_scene_absent_imperative_utterance_refused():
    """祈使句原话形态：点名查无闸经原话即命中（与本地即时路径同话术）。"""
    agent, _p, rec, _ha = _llm_env()
    args = _scene([{"intent": "TurnDeviceOff",
                    "params": {"target": [{"devices": [
                        {"name": "会飞的灯", "domains": ["light"]}]}]}}])
    ok, say = asyncio.run(agent._tool("HassCreateVoiceScene", args, "关掉会飞的灯"))
    assert ok is False and "会飞的灯" in say, say
    assert rec.calls == []


def test_r3_scene_valid_named_device_passes():
    """合法具名设备（在装清单里有）照常入库——闸拦的是歧义/查无，不是功能。"""
    agent, _p, rec, _ha = _llm_env()
    args = _scene([{"intent": "TurnDeviceOn",
                    "params": {"target": [{"area": "客厅", "devices": [
                        {"name": "客厅射灯", "domains": ["light"]}]}]}}])
    ok, say = asyncio.run(agent._tool("HassCreateVoiceScene", args,
                                      "当我说回家就打开客厅射灯"))
    assert ok is True, (ok, say)
    assert rec.calls and rec.calls[-1].intent == "HassCreateVoiceScene", rec.calls
    assert rec.calls[-1].args["actions"][0]["intent"] == "TurnDeviceOn"


def test_r3_scene_lock_action_still_refused():
    """锁动作仍被既有嵌套锁闸拒（本批不得放松任何既有闸）。"""
    agent, _p, rec, _ha = _llm_env()
    args = _scene([{"intent": "TurnDeviceOff",
                    "params": {"target": [{"devices": [
                        {"name": "大门", "domains": ["lock"]}]}]}}])
    ok, say = asyncio.run(agent._tool("HassCreateVoiceScene", args,
                                      "当我说回家就关闭大门"))
    assert ok is False, (ok, say)
    assert "确认" in say, say
    assert rec.calls == []


def test_r3_automation_create_overbroad_refused():
    """HassCreateAutomation 的嵌套过宽目标同样拒（写权限开启时）。"""
    agent, _p, rec, _ha = _llm_env(**{"llm.allow_automation_write": True})
    args = {"trigger": {"at": "07:00"},
            "actions": [{"intent": "TurnDeviceOn",
                         "params": {"target": [{"devices": [{"name": "客厅"}]}]}}]}
    ok, say = asyncio.run(agent._tool("HassCreateAutomation", args,
                                      "每天早上7点打开客厅"))
    assert ok is False and "不止一台" in say, say
    assert rec.calls == []


def test_r3_update_automation_overbroad_refused():
    """修改类工具 HassUpdateAutomation 同样覆盖嵌套过宽闸。"""
    agent, _p, rec, _ha = _llm_env(**{"llm.allow_automation_write": True})
    args = {"automation_id": "a1",
            "actions": [{"intent": "TurnDeviceOn",
                         "params": {"target": [{"devices": [{"name": "客厅"}]}]}}]}
    ok, say = asyncio.run(agent._tool("HassUpdateAutomation", args,
                                      "把自动化1的动作改成打开客厅"))
    assert ok is False and "不止一台" in say, say
    assert rec.calls == []


def test_r3_update_automation_absent_refused():
    """修改类工具的嵌套点名查无同样拒收整单。"""
    agent, _p, rec, _ha = _llm_env(**{"llm.allow_automation_write": True})
    args = {"automation_id": "a1",
            "actions": [{"intent": "TurnDeviceOff",
                         "params": {"target": [{"devices": [
                             {"name": "会飞的灯", "domains": ["light"]}]}]}}]}
    ok, say = asyncio.run(agent._tool("HassUpdateAutomation", args,
                                      "把自动化1的动作改成关掉会飞的灯"))
    assert ok is False and "会飞的灯" in say, say
    assert rec.calls == []


def test_r3_nested_ambiguity_refused_without_polluting_confirm():
    """嵌套动作歧义（多台名字相近）拒收，且临时 origin 不污染真人确认环。"""
    states = {
        "light.a": {"entity_id": "light.a", "state": "off",
                    "attributes": {"friendly_name": "射灯"}},
        "light.b": {"entity_id": "light.b", "state": "off",
                    "attributes": {"friendly_name": "台灯"}},
    }
    agent, pipe, rec, _ha = _llm_env(states=states, areas={}, entity_area={})
    args = _scene([{"intent": "TurnDeviceOn",
                    "params": {"target": [{"devices": [
                        {"name": "灯", "domains": ["light"]}]}]}}])
    ok, say = asyncio.run(agent._tool("HassCreateVoiceScene", args, "打开灯"))
    assert ok is False, (ok, say)
    assert "名字相近" in say, say
    assert "__llm_tool__" not in pipe._confirm, pipe._confirm
    assert rec.calls == []


def test_r3_no_pipeline_backward_compatible():
    """无 pipeline 回指的老调用方零改动：嵌套闸不启用，旧形照常执行。"""
    ha = _HA(_R3_STATES, areas=_R3_AREAS, entity_area=_R3_EAREA)
    rec = _Recorder()
    agent = Agent(_S(), ha, rec)          # 不传 pipeline
    assert agent.pipeline is None
    args = _scene([{"intent": "TurnDeviceOn",
                    "params": {"target": [{"devices": [{"name": "客厅"}]}]}}])
    ok, _say = asyncio.run(agent._tool("HassCreateVoiceScene", args, "打开客厅"))
    assert ok is True and rec.calls[-1].intent == "HassCreateVoiceScene"


# ══ R4：模型整树替换保留 extras ═══════════════════════════════════════
class _MS:
    def __init__(self, d=None):
        self.d = {"power.auto_download": True}
        self.d.update(d or {})

    def get(self, k, default=None):
        return self.d.get(k, default)


def _mk_tar(path: Path, files: dict) -> None:
    with tarfile.open(path, "w:gz") as tf:
        for name, data in files.items():
            ti = tarfile.TarInfo(name)
            ti.size = len(data)
            tf.addfile(ti, io.BytesIO(data))


def _extra_store(tmp_path, *, extra_bytes, extra_sha, auto=False,
                 new_model=b"NEW-MODEL", tar_has_extra=False):
    """旧树带 extras + 新 sha 主包（import/ 投放）→ 离线重解包夹具。"""
    models = tmp_path / "models"
    (models / "import").mkdir(parents=True)
    old = models / "k" / "pkg"
    old.mkdir(parents=True)
    (old / "model.onnx").write_bytes(b"OLD-MODEL")
    (old / "vocos.onnx").write_bytes(extra_bytes)
    (models / "k" / ".extracted_ok").write_text("old.tar.gz|OLDSHA",
                                                encoding="utf-8")
    new_files = {"pkg/model.onnx": new_model}
    if tar_has_extra:
        new_files["pkg/vocos.onnx"] = b"VOCOS-FROM-TAR"
    new_tar = tmp_path / "new.tar.gz"
    _mk_tar(new_tar, new_files)
    (models / "import" / "new.tar.gz").write_bytes(new_tar.read_bytes())
    lock = tmp_path / "lock.json"
    lock.write_text(json.dumps({"k": {
        "tarball": "new.tar.gz", "sha256": "NEWSHA", "top_dir": "pkg",
        "required_files": ["model.onnx", "vocos.onnx"], "size_mb": 0, "urls": [],
        "extra_files": [{"file": "vocos.onnx", "sha256": extra_sha, "urls": []}],
    }}), encoding="utf-8")
    st = ModelStore(_MS({"power.auto_download": auto}), lock_path=lock,
                    models_dir=models, status_file=tmp_path / "status.json")
    return st, models, old


def test_r4_extras_preserved_on_offline_reextract(tmp_path):
    """旧树带校验通过的 extras + 新 sha 离线重解包 → extras 保留、is_ready=true。"""
    good = b"VOCOS-GOOD-BYTES"
    sha = hashlib.sha256(good).hexdigest()
    st, models, old = _extra_store(tmp_path, extra_bytes=good, extra_sha=sha,
                                   auto=False)
    assert st.is_ready("k") is False        # 旧章与 lock 身份不符
    assert st.ensure("k") is True
    assert (old / "model.onnx").read_bytes() == b"NEW-MODEL"
    assert (old / "vocos.onnx").read_bytes() == good, "附属随旧树被删 ⇒ TTS 坏掉"
    assert st.is_ready("k") is True


def test_r4_extras_preserved_without_registered_sha(tmp_path):
    """lock 未登记 sha（无从判）→ 视同可迁（与 _ensure_extra_files 同纪律）。"""
    st, models, old = _extra_store(tmp_path, extra_bytes=b"VOCOS-NO-SHA",
                                   extra_sha="", auto=False)
    assert st.ensure("k") is True
    assert (old / "vocos.onnx").read_bytes() == b"VOCOS-NO-SHA"
    assert st.is_ready("k") is True


def test_r4_bad_extra_not_migrated(tmp_path):
    """extras 校验失败时不迁移坏文件：新树不得出现坏副本，回落重取（离线⇒不就绪）。"""
    sha_good = hashlib.sha256(b"VOCOS-GOOD-BYTES").hexdigest()
    st, models, old = _extra_store(tmp_path, extra_bytes=b"VOCOS-BAD-BYTES",
                                   extra_sha=sha_good, auto=False)
    assert st.ensure("k") is False          # 离线 + 无 import 附属 + urls 空 ⇒ 重取失败
    assert (old / "model.onnx").read_bytes() == b"NEW-MODEL"   # 主包仍替换
    assert not (old / "vocos.onnx").exists(), "坏字节被迁进新树（隐身坏副本）"
    assert st.is_ready("k") is False


def test_r4_new_tar_own_extra_not_overwritten(tmp_path):
    """新主包自带同名附属时不覆盖（主包副本优先，交 _ensure_extra_files 校验）。"""
    st, models, old = _extra_store(tmp_path, extra_bytes=b"OLD-VOCOS",
                                   extra_sha="", auto=False, tar_has_extra=True)
    assert st.ensure("k") is True
    assert (old / "vocos.onnx").read_bytes() == b"VOCOS-FROM-TAR"


def test_r4_extract_failure_preserves_old_tree_with_extras(tmp_path):
    """解包校验失败仍保留旧树（含 extras）——既有回滚语义不变。"""
    models = tmp_path / "models"
    (models / "import").mkdir(parents=True)
    old = models / "k" / "pkg"
    old.mkdir(parents=True)
    (old / "model.onnx").write_bytes(b"OLD-MODEL")
    (old / "vocos.onnx").write_bytes(b"OLD-VOCOS")
    (models / "k" / ".extracted_ok").write_text("old.tar.gz|OLDSHA",
                                                encoding="utf-8")
    new_tar = tmp_path / "new.tar.gz"
    _mk_tar(new_tar, {"pkg/WRONG.onnx": b"NOPE"})    # 缺 required model.onnx
    (models / "import" / "new.tar.gz").write_bytes(new_tar.read_bytes())
    lock = tmp_path / "lock.json"
    lock.write_text(json.dumps({"k": {
        "tarball": "new.tar.gz", "sha256": "NEWSHA", "top_dir": "pkg",
        "required_files": ["model.onnx", "vocos.onnx"], "size_mb": 0, "urls": [],
        "extra_files": [{"file": "vocos.onnx", "sha256": "", "urls": []}],
    }}), encoding="utf-8")
    st = ModelStore(_MS({"power.auto_download": False}), lock_path=lock,
                    models_dir=models, status_file=tmp_path / "status.json")
    assert st.ensure("k") is False
    assert (old / "model.onnx").read_bytes() == b"OLD-MODEL"
    assert (old / "vocos.onnx").read_bytes() == b"OLD-VOCOS"
    assert (models / "k" / ".extracted_ok").read_text(encoding="utf-8") == \
        "old.tar.gz|OLDSHA"
    assert not list(models.glob(".k.staging-*"))


# ══ R1：裸空调澄清 async 取数 + 不可达/失效降级 ═══════════════════════
def test_r1_empty_cache_uses_states_api():
    """空裸缓存但 states() 有数据 → 用新鲜清单澄清，states() 至少被调一次。"""
    fresh = {**_ent("climate.ac_0", "客厅空调"), **_ent("climate.ac_1", "卧室空调")}
    ha = _HA(states={}, areas={"a1": "客厅", "a2": "卧室"})
    ha._states = {}                       # 裸缓存空
    async def _states():
        ha.states_calls += 1
        return dict(fresh)
    ha.states = _states
    pipe = _mk_pipe(ha, ag=_FakeAgent())
    r = asyncio.run(pipe._bare_ac_clarify("打开空调"))
    assert r is not None and r.source == "clarify"
    assert ha.states_calls >= 1, "仍同步读裸缓存（states() 调用次数 0）"
    assert "客厅空调" in r.text and "卧室空调" in r.text, r.text
    assert "没有找到" not in r.text, r.text


def test_r1_ha_unreachable_degrades_no_llm_no_exec():
    """HA 不可达（states() 抛错）→ 如实降级，零外呼零执行。"""
    ha = _HA(states={**_ent("climate.ac_0", "客厅空调")}, boom=True)
    ex, ag = _Recorder(), _FakeAgent()
    pipe = _mk_pipe(ha, ex=ex, ag=ag)
    r = asyncio.run(pipe._bare_ac_clarify("打开空调"))
    assert r is not None and r.source == "clarify" and not r.ok
    assert "现在拿不到设备清单" in r.text, r.text
    assert ag.calls == 0 and ex.calls == []


def test_r1_stale_snapshot_degrades():
    """快照明确失效（states_stale 非空）→ 不拿陈旧清单冒充现行，如实降级。"""
    ha = _HA(states={**_ent("climate.ac_0", "旧空调")},
             stale="上次状态读取失败（快照约 120 秒前）")
    ex, ag = _Recorder(), _FakeAgent()
    pipe = _mk_pipe(ha, ex=ex, ag=ag)
    r = asyncio.run(pipe._bare_ac_clarify("打开空调"))
    assert r is not None and r.source == "clarify"
    assert "现在拿不到设备清单" in r.text, r.text
    assert "旧空调" not in r.text, r.text
    assert ag.calls == 0 and ex.calls == []


def test_r1_cascade_empty_cache_zero_llm_zero_exec():
    """级联集成：空裸缓存 + states() 供数 → clarify 收口，零外呼零执行。"""
    fresh = {**_ent("climate.ac_0", "客厅空调"), **_ent("climate.ac_1", "卧室空调")}
    ha = _HA(states={}, areas={"a1": "客厅", "a2": "卧室"})
    async def _states():
        ha.states_calls += 1
        return dict(fresh)
    ha.states = _states
    ex, ag = _Recorder(), _FakeAgent()
    pipe = _mk_pipe(ha, ex=ex, ag=ag, **{"llm.enabled": True,
                                         "llm.base_url": "http://x/v1"})
    r = _casc(pipe, "打开空调")
    assert r.source == "clarify" and not r.ok, (r.source, r.text)
    assert ha.states_calls >= 1
    assert ag.calls == 0 and ex.calls == []
    assert "跳过LLM" in " ".join(r.trace), r.trace


# ══ R2：裸空调澄清话术修正 ═══════════════════════════════════════════
def test_r2_aggregate_entities_filtered():
    """dashboard 聚合实体（eid 前缀 + 友好名标记）不得被列成可选空调。"""
    states = {
        **_ent("climate.ac_0", "客厅空调"),
        **_ent("climate.linus_dashboard_all_climates_area_living",
               "客厅 All Climates", "heat"),
        **_ent("climate.agg_all", "All Thermostats", "off"),
    }
    ha = _HA(states=states, areas={"a1": "客厅"},
             entity_area={"climate.ac_0": "a1"})
    pipe = _mk_pipe(ha, ag=_FakeAgent())
    r = asyncio.run(pipe._bare_ac_clarify("打开空调"))
    assert r is not None and r.source == "clarify"
    assert "All Thermostats" not in r.text and "All Climates" not in r.text, r.text
    assert "linus_dashboard" not in r.text, r.text
    assert "客厅" in r.text, r.text


def test_r2_same_area_two_distinct_names_listed():
    """同区域两台真实空调（不同友好名）→ 列出可区分名字，示例能区分两台。"""
    states = {**_ent("climate.ac_0", "客厅空调"),
              **_ent("climate.ac_1", "客厅立式空调")}
    ha = _HA(states=states, areas={"a1": "客厅"},
             entity_area={"climate.ac_0": "a1", "climate.ac_1": "a1"})
    pipe = _mk_pipe(ha, ag=_FakeAgent())
    r = asyncio.run(pipe._bare_ac_clarify("打开空调"))
    assert r is not None
    assert "客厅空调" in r.text and "客厅立式空调" in r.text, r.text
    assert "2 台" in r.text, r.text
    assert "打开客厅立式空调" in r.text, r.text   # 示例≠泛称「打开客厅空调」


def test_r2_same_area_identical_names_honest():
    """同区域两台同名空调：去重后如实报名字与台数，不假装示例能区分。"""
    states = {**_ent("climate.ac_0", "客厅空调"),
              **_ent("climate.ac_1", "客厅空调")}
    ha = _HA(states=states, areas={"a1": "客厅"},
             entity_area={"climate.ac_0": "a1", "climate.ac_1": "a1"})
    pipe = _mk_pipe(ha, ag=_FakeAgent())
    r = asyncio.run(pipe._bare_ac_clarify("打开空调"))
    assert r is not None
    assert "2 台" in r.text and "客厅空调" in r.text, r.text
    assert "名字都叫" in r.text, r.text


def test_r2_heater_word_follows_utterance():
    """纯暖气设备 + 用户说「打开暖气」→ 话术说暖气，不把暖气叫成空调。"""
    ha = _HA(states={**_ent("climate.ac_0", "客厅暖气")},
             areas={"a1": "客厅"}, entity_area={"climate.ac_0": "a1"})
    pipe = _mk_pipe(ha, ag=_FakeAgent())
    r = asyncio.run(pipe._bare_ac_clarify("打开暖气"))
    assert r is not None
    assert "暖气" in r.text and "空调" not in r.text, r.text
    assert "打开客厅暖气" in r.text, r.text


def test_r2_single_device_semantics_unchanged():
    """单台语义不变：只有一台 + 名字出现≥2 次 + 零外呼零执行。"""
    ha = _HA(states={**_ent("climate.ac_0", "办公室空调")})
    ex, ag = _Recorder(), _FakeAgent()
    r = _casc(_mk_pipe(ha, ex=ex, ag=ag), "打开空调")
    assert r.source == "clarify" and "只有一台空调" in r.text
    assert r.text.count("办公室空调") >= 2, r.text
    assert ag.calls == 0 and ex.calls == []


def test_r2_no_device_semantics_unchanged():
    """无设备语义不变：如实说没有找到，零外呼零执行。"""
    ha = _HA(states={})
    ex, ag = _Recorder(), _FakeAgent()
    r = _casc(_mk_pipe(ha, ex=ex, ag=ag), "关闭空调")
    assert r.source == "clarify" and "没有找到可控制的空调设备" in r.text
    assert ag.calls == 0 and ex.calls == []


def test_r2_all_unavailable_semantics_unchanged():
    """全不可用语义不变：如实说当前都不可用，零外呼。"""
    ha = _HA(states={**_ent("climate.ac_0", "办公室空调", "unavailable")})
    ag = _FakeAgent()
    r = _casc(_mk_pipe(ha, ag=ag), "打开空调")
    assert r.source == "clarify" and "当前都不可用" in r.text, r.text
    assert ag.calls == 0


def test_r2_satellite_narrowing_still_t0():
    """卫星区域收窄仍走 t0（fast_path 守卫不动）：登记房间的裸空调句直接执行，
    不落澄清。"""
    ha = _HA(states={}, areas={"a1": "客厅"})
    ex, ag = _Recorder(), _FakeAgent()
    pipe = _mk_pipe(ha, ex=ex, ag=ag,
                    **{"spatial.satellite_areas": {"sat1": "客厅"}})
    r = asyncio.run(pipe._cascade("打开空调", "sat1"))
    assert r.source == "t0" and r.ok, (r.source, r.text)
    assert ex.calls and ex.calls[-1].intent == "TurnDeviceOn", ex.calls
    assert ex.calls[-1].args["target"][0]["area"] == "客厅"
    assert ag.calls == 0