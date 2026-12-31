"""HA Core 桥：意图执行（/api/intent/handle）+ 状态缓存 + 事件旁路。

凭证与端点（网关 discovery_proxy.py:44-46 同款定式）：
  base  = env HUIJIAN_HA_API  或 http://supervisor/core/api（homeassistant_api:true 注入）
  token = env HUIJIAN_HA_TOKEN 或 SUPERVISOR_TOKEN
执行通道实证：《语音集成源码盘点》§3.1——huijian_ai 的 14 个 handler 返回裸 dict，
async_handle 原样透传，因此本桥拿到的是结构化 {success, message/control_targets/actions…}
（非语句文本）。REST 端点按项目定案 POST /api/intent/handle {name,data}；若目标 HA 不
提供该形式（版本差异），自动回落 POST /api/intent/{name}（slots 平铺）。两式响应都
做防御式归一（_normalize_result）。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from typing import Any, Optional

import aiohttp

from . import const

logger = logging.getLogger("huijian.ha")

# v1.0.41 安全（审查 S2）：意图名合法形态（HA 意图均为 CamelCase 标识符）。
# 一切含 `.`/`/`/空格/控制字符的名字在入口即拒——封死 legacy 回落的
# /api/intent/<name> 拼接被 dot-segment 归一化穿越的路径。
_INTENT_NAME_RE = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,63}")


def _indeterminate_exc(e: BaseException) -> bool:
    """异常是否属"HA 可能已执行、只是回执丢了"（第四轮审计 P2）。

    连接类（断连/半途丢包/超时）之下，服务端可能已落动作——不确定就必须如实
    标记：既不许播成确定失败（播报假确定），也不许让下游降级重放闸放行
    （相对量动作会被做第二遍）。折叠后的 message 是中文短句，文本启发式认不出来。
    """
    if isinstance(e, asyncio.TimeoutError):
        return True
    try:
        import aiohttp as _ah
        return isinstance(e, (_ah.ClientConnectionError, _ah.ClientPayloadError,
                              _ah.ServerDisconnectedError))
    except Exception:  # noqa: BLE001
        return False


class HAClient:
    def __init__(self, session: Optional[aiohttp.ClientSession] = None):
        self._session = session
        self._owns_session = session is None
        self.base = os.environ.get("HUIJIAN_HA_API", const.HA_API_DEFAULT).rstrip("/")
        self.token = os.environ.get(const.HA_TOKEN_ENV) or os.environ.get("SUPERVISOR_TOKEN", "")
        # 状态缓存
        self._states: dict[str, dict] = {}
        self._areas: dict[str, str] = {}          # area_id → 名称
        self._entity_area: dict[str, str] = {}    # entity_id → area 名
        # entity_id → 所属集成（注册表 platform）。批量口令要把"语音卫星自己"
        # 摘出去（见 core/capability.BULK_SELF_PLATFORM 与 executor._bulk_skipped_note）。
        self._entity_platform: dict[str, str] = {}
        # entity_id → 所属 device_id。批量播报要说"几台设备"，而注册表里一台设备
        # 名下常挂十几条实体（办公室空调：本体 + 7 个功能位 + 指示灯 + 信息按钮）。
        # 没有这张表就只能按实体数数，"2 台都关了，另有 16 台没动"会念成 18 台。
        self._entity_device: dict[str, str] = {}
        # v3.0.6（v1.7.28）：设备注册表 via_device 连通簇里含 assist_satellite
        # 实体的整棵树 = 语音卫星自己。Music Assistant 给卫星另建的播放器设备
        # 通过 via_device 挂进这棵树，批量“关闭所有设备”必须把它一并摘除。
        self._satellite_device_ids: set[str] = set()
        self._cache_ts = 0.0
        self._CACHE_TTL = 5.0
        self._REG_TTL = 300.0
        self._reg_ts = 0.0
        self._lock = asyncio.Lock()
        self.last_error = ""
        self._reachable = False   # 真连通判据（区别于 ok=已配置；UI/状态面用这个）
        self._states_warned = False  # states 刷新失败的分因闩锁（见 _refresh_states）
        # 第四轮审计 P2（历史遗留②/⑤）：快照新鲜度——失败/过期必须可判，
        # 不许让查询族静默拿旧值作答。
        self._states_ts = 0.0        # 最近一次成功刷新的时刻
        self._states_ok = False      # 最近一次刷新是否成功

    # ── URL 拼接唯一真源 ────────────────────────────────────────
    def _url(self, path: str) -> str:
        """base + path 恒一个 /api（网关 gateway_discovery_proxy.ha_api 同款定式）。

        2026-09-11 真机实锤：默认 base=http://supervisor/core/api 本身就是 API 根，
        此前 7 处调用点又各拼 `/api/...` → 每个请求都变 /api/api/... → HA 404
        → 话术层把 "Not Found" 翻成「抱歉，没找到这个设备」，状态页/区域列表同灭，
        且 status<500 判据还把 404 点亮成"已连通"。此处把 base 尾部 /api 剥掉、
        由 path 统一带上：supervisor 形态（…/core/api）与直连形态（http://h:8123，
        HUIJIAN_HA_API 旧配置不设防）都恰好落一个 /api。
        """
        base = self.base[:-4] if self.base.endswith("/api") else self.base
        return f"{base}{path}"

    # ── 基础设施 ────────────────────────────────────────────────
    async def start(self) -> None:
        if self._session is None:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=15, connect=5),
                headers={"Authorization": f"Bearer {self.token}",
                         "Content-Type": "application/json"},
            )
        await self.refresh_states(force=True)

    async def close(self) -> None:
        if self._owns_session and self._session:
            await self._session.close()
            self._session = None

    @property
    def ok(self) -> bool:
        """凭证已配置（调用前置条件；不代表可达——可达看 .reachable）。"""
        return bool(self.token)

    @property
    def reachable(self) -> bool:
        """最近一次 HA REST 是否有响应。初值 False，任何成功调用点亮（自愈式）。"""
        return self._reachable

    # ── 意图执行 ────────────────────────────────────────────────
    async def handle_intent(self, name: str, data: dict, timeout: float = 10.0) -> dict:
        """执行一个慧尖意图。返回归一化 dict：{success, message?, data?, raw}。
        永不抛异常——失败折叠成 {success:False, message:...}（供话术层用）。"""
        # v1.0.41 安全（审查 S2 第二层，全调用方兜底）：意图名必须是纯标识符。
        # legacy 回落把名字**裸拼进 URL 路径**（_url 是字符串拼接，yarl 会归一化
        # dot-segment），携 Supervisor 全权 token 即可被诱导打任意 HA REST 写端点
        # （实测 `x/../../services/light/turn_on` → /api/services/light/turn_on）。
        # 第一层在 agent._tool 白名单；这里覆盖 executor/管理页等一切直呼路径。
        if not isinstance(name, str) or not _INTENT_NAME_RE.fullmatch(name):
            logger.warning("[HA] 非法意图名已拒绝: %r", str(name)[:80])
            return {"success": False, "message": "意图名不合法", "raw": None}
        if not self.ok or self._session is None:
            return {"success": False, "message": "HA 通道未就绪", "raw": None}
        body = {"name": name, "data": data}
        try:
            async with self._session.post(
                    self._url("/api/intent/handle"), json=body,
                    timeout=aiohttp.ClientTimeout(total=timeout)) as r:
                if r.status == 404:
                    return await self._handle_intent_legacy(name, data, timeout)
                self._reachable = r.status < 500
                payload = await r.text()
                return self._normalize_result(r.status, payload, name)
        except asyncio.TimeoutError:
            self.last_error = f"{name} 执行超时"
            return {"success": False, "message": "执行超时", "raw": None}
        except Exception as e:
            self._reachable = False
            self.last_error = str(e)
            logger.warning("[HA] intent %s 调用异常: %s", name, e)
            return {"success": False, "message": "HA 通道异常", "raw": None,
                    "indeterminate": _indeterminate_exc(e)}

    async def _handle_intent_legacy(self, name: str, data: dict, timeout: float) -> dict:
        """回落形态：POST /api/intent/<name>，body=slots 平铺（HA REST 传统式）。"""
        try:
            async with self._session.post(
                    self._url(f"/api/intent/{name}"), json=data,
                    timeout=aiohttp.ClientTimeout(total=timeout)) as r:
                payload = await r.text()
                return self._normalize_result(r.status, payload, name)
        except Exception as e:
            self.last_error = str(e)
            return {"success": False, "message": "HA 通道异常", "raw": None,
                    "indeterminate": _indeterminate_exc(e)}

    async def call_service(self, domain: str, service: str, data: dict,
                           timeout: float = 10.0) -> dict:
        """POST /api/services/<domain>/<service>。klar grounded 步骤（引擎已把
        名称解析成 entity_id）绕开 intent handler 直调服务——与 klar 自家集成
        dispatch.py 同路线。永不抛：失败折叠 {success:False, message}。"""
        if not self.ok or self._session is None:
            return {"success": False, "message": "HA 通道未就绪", "raw": None}
        try:
            async with self._session.post(
                    self._url(f"/api/services/{domain}/{service}"), json=data,
                    timeout=aiohttp.ClientTimeout(total=timeout)) as r:
                self._reachable = r.status < 500
                payload = await r.text()
                if r.status in (200, 201):
                    # 10-10 实测（探针 _probe_service_body_semantics.py，射灯在 .91 上来回四次）：
                    # /api/services/* 的 200 body 是**本轮状态已发生变化的实体列表**——
                    #   off→turn_on ⇒ [{entity_id, state:"on", …}]；on→turn_on（本来就在）⇒ **[]**
                    #   on→turn_off ⇒ [{…state:"off"}]；off→turn_off ⇒ []
                    # ⚠ 上面这条**只对同步实体（light 一族）成立**。10-10 追加实测：对 cover
                    #   这类**异步**实体，在 open 态下发 close_cover 也回 []，而 30 s 后才真到位
                    #   ⇒ 那里的 [] 还含"已接受、待变化"，**不能用来判成没成**；判只能轮询终态。
                    # 旧写法把 payload 整个丢掉（只看状态码）⇒ 分不清"我打开了"与"它本来就开着"。
                    # 方向定死：**空列表不是失败**（目标状态已满足，判失败会把"本来就在要求的
                    # 状态"播成没办好＝误杀），但它是 `changed=False` 的确证，不许当
                    # "我做了件事"用。（v1.4.5：归位守卫已整支移除，`changed` 的现存消费者
                    #  只有这里的 noop 判定与话术，别再把它接到任何"过一会儿替你关设备"的逻辑上。）
                    obj = None
                    if payload:
                        try:
                            obj = json.loads(payload)
                        except Exception:                    # noqa: BLE001
                            obj = None
                    ids = [str(x.get("entity_id")) for x in obj
                           if isinstance(x, dict) and x.get("entity_id")] \
                        if isinstance(obj, list) else []
                    out = {"success": True, "message": "", "raw": payload}
                    if isinstance(obj, list):
                        out["changed"] = bool(ids)
                        out["entities"] = ids
                    return out
                try:
                    msg = (json.loads(payload) or {}).get("message", "") \
                        if payload else ""
                except Exception:
                    msg = payload[:200]
                return {"success": False,
                        "message": msg or f"HA 拒绝({r.status})", "raw": payload}
        except asyncio.TimeoutError:
            self.last_error = f"{domain}.{service} 执行超时"
            return {"success": False, "message": "执行超时", "raw": None}
        except Exception as e:
            self._reachable = False
            self.last_error = str(e)
            logger.warning("[HA] service %s.%s 调用异常: %s", domain, service, e)
            return {"success": False, "message": "HA 通道异常", "raw": None,
                    "indeterminate": _indeterminate_exc(e)}

    # HA 意图框架"没办事"的机器码。列进来的只可能是**明确没执行**的形状；
    # 未知 code 一律不降级（宁可漏杀也不误杀真执行成功的回执——误杀会把已动的设备
    # 说成没动，用户反而去重按，比漏杀更坏）。
    _INTENT_FAIL_CODES = ("failed_to_handle", "no_intent_match", "not_supported", "not_found")

    @staticmethod
    def _intent_error(obj: dict) -> Optional[str]:
        """回执里"HA 明确没执行"的证据 ⇒ 返回给用户的中文/原文话术；无证据返回 None。

        出处（10-10 真机实锤，探针 _dbg_intent_path.py，射灯在 .91 上跑出来的原样回执）：
        HassTurnOn 带 entity_id 时 HA 回 **HTTP 200** +
          {"response_type":"error","data":{"code":"failed_to_handle"},
           "speech":{"plain":{"speech":"Service handler cannot target all devices"}}}
        旧归一兜底 `success = status < 300` 把它点亮成成功 ⇒ 话术播「好的」而 HA 侧
        零状态变化（v1.0.21 / v1.0.34 / v1.0.39 假成功家族再来一枚）。
        判据：**response_type / data.code 才证明"有没有办事"，HTTP 码只证明"有没有回"**。
        """
        rtype = str(obj.get("response_type") or "")
        data_v = obj.get("data")
        dcode = str(data_v.get("code") or "") if isinstance(data_v, dict) else ""
        if rtype != "error" and dcode not in HAClient._INTENT_FAIL_CODES:
            return None
        sp = obj.get("speech") or obj.get("speech_result") or ""
        if isinstance(sp, dict):
            sp = (sp.get("plain") or {}).get("speech") or json.dumps(sp, ensure_ascii=False)[:120]
        elif isinstance(sp, list) and sp:
            sp = sp[0]
        return str(sp or f"HA 意图未执行（{dcode or rtype}）")

    @staticmethod
    def _normalize_result(status: int, payload: str, name: str) -> dict:
        """防御式归一。可能的响应形制：
        A) handler 裸 dict（定案实证）: {"success":true,"control_targets":[...]}
        B) IntentResponse 包裹: {"name":..,"response":{"success":..}} 或 {"speech_result":..}
        C) REST 错误: {"message":"..."} / 非 JSON
        """
        try:
            obj = json.loads(payload) if payload else {}
        except json.JSONDecodeError:
            obj = {"message": payload[:200]}
        if status >= 500:
            # 5xx body 多为 aiohttp 纯文本网页（无信息量）——统一给结构化中文
            # 错误；2026-09-11 事故：500 洗成空 message 让话术只剩空括号。
            # （staticmethod 不碰 self.last_error——由调用方语义承载）
            return {"success": False, "message": f"HA 内部错误({status})", "raw": obj,
                    "indeterminate": True}
        if status in (400, 401, 403, 404):
            msg = obj.get("message") if isinstance(obj, dict) else str(obj)
            return {"success": False, "message": msg or f"HA 拒绝({status})", "raw": obj}
        if isinstance(obj, dict):
            # 这道闸**先于所有早退出口**（含下面 `if "success" in obj`）：真机实锤过的
            # "HTTP 200 + response_type=error" 形状若哪天同时带顶层 success，
            # 挂在兜底里就白挂。判据与出处见 _intent_error。
            err_msg = HAClient._intent_error(obj)
            if err_msg is not None:
                return {"success": False, "message": err_msg, "raw": obj}
            if "success" in obj:
                return {**obj, "raw": obj}
            # v1.0.34（2026-09-10 实发）：旧版集成 AdjustDeviceAttribute 返回无
            # 顶层 success（只有 success_count/states）→ 此前被当"非载荷"整体
            # 折进 raw，话术层全空、只剩裸「好的」。无 success 键也认载荷，
            # 成败按 success_count/states 实体判定折算，不掩盖失败。
            # v1.0.39（2026-09-10 跨版本 sweep 实锤）：SetDeviceMode 同型——只回
            # {"results":[逐实体 success]}（intent_set_mode:208），此前整单失败也会
            # 被折成 success=True（假成功）。同一折算口径覆盖三族。
            if "success_count" in obj or "states" in obj or "results" in obj:
                ok = obj.get("success_count")
                if ok is None:
                    items = [x for x in (obj.get("states") or obj.get("results") or [])
                             if isinstance(x, dict)]
                    # 第四轮审计 C4：缺 success 键的行按**失败**计（与集成侧单点
                    # fold_action_ok 同向；旧形默认 True 与那边相反）。三族真实行
                    # 都显式带 success，本改动只影响未知形态，方向取保守。
                    ok = any(x.get("success") for x in items) if items else False
                return {"success": bool(ok), **obj, "raw": obj}
            for key in ("response", "data", "result"):
                inner = obj.get(key)
                if isinstance(inner, dict) and ("success" in inner or "message" in inner):
                    return {**inner, "raw": obj}
            speech = obj.get("speech_result") or obj.get("speech")
            if isinstance(speech, list) and speech:
                speech = speech[0]
            return {"success": status < 300, "message": speech or "", "raw": obj}
        return {"success": status < 300, "message": str(obj), "raw": obj}

    # ── 状态缓存（查询族/LLM 设备表用）───────────────────────────
    async def refresh_states(self, force: bool = False) -> None:
        now = time.time()
        if not force and now - self._cache_ts < self._CACHE_TTL:
            return
        async with self._lock:
            if not force and time.time() - self._cache_ts < self._CACHE_TTL:
                return
            if self._session is None:
                return
            try:
                async with self._session.get(self._url("/api/states")) as r:
                    # 404=路径/部署错误（states 端点恒存在），不得点亮连通；
                    # 401/403=URL 对而鉴权失败，算可达。此前 <500 把双重
                    # /api 的 404 也点亮成已连通，状态灯失明整整一个版本。
                    self._reachable = r.status in (200, 401, 403)
                    if r.status == 200:
                        states = await r.json()
                        self._states = {e["entity_id"]: e for e in states}
                        self._cache_ts = time.time()
                        self._states_warned = False   # 恢复即重新武装分因
                        self._states_ts = time.time()
                        self._states_ok = True
                    else:
                        self.last_error = f"states {r.status}"
                        # v1.1.36（发布后方差复核②）：非 200 **同样是读取失败**。
                        # 旧形只在 except 支置否 ⇒ 令牌过期(401/403)、Supervisor
                        # 抖(500/502)、路径错(404) 这些"有响应但没拿到数据"的形态
                        # 一律留着 _states_ok=True + 旧 _states_ts ⇒ states_stale()
                        # 的具名原因"上次状态读取失败"永不出现，只剩 90s 后才来的
                        # 含糊"已 N 秒未更新"——用户拿无注旧数当现行。
                        # 可达判据不动（401/403=URL 对而鉴权失败，仍算可达，
                        # 见 test_ha_client_urls 的 404 事故定案）：可达≠快照可用。
                        self._states_ok = False
                        # 2026-10-08 P2：失败也推进重试窗口（退避）。`_cache_ts` 此前
                        # 只在 200 支写 ⇒ TTL 一到每个调用点都重新打网络，而整段刷新
                        # 持 `_lock`。一轮语音有 6-8 个取快照点（能力预检/可用性/离线名/
                        # 逐腿真值/未应答 + capability.registry_areas + agent._device_brief），
                        # HA"连着但不回包"时每点最坏 15s 串行累加 ⇒ 越过设备 20s 与
                        # LLM_TURN_BUDGET，整轮无响应且同机其他卫星一起堵。
                        # 与同文件 v1.1.21 注册表侧 `_reg_ts` 那条**完全同型**的修法对齐；
                        # `_states_ts` 不动（陈旧度证据必须留在真上一次成功那刻）。
                        self._cache_ts = time.time()
                        if not self._states_warned:
                            self._states_warned = True
                            logger.warning("[HA] states 返回非 200（status=%s），状态快照"
                                           "不可用（本条闩锁至下次成功）", r.status)
            except Exception as e:
                self._reachable = False
                self.last_error = str(e)
                # 每次刷新只留一条具名分因（闩锁），成功刷新即重新武装。不用
                # "由通转不通"的下降沿判据：_reachable 初值 False，全新安装把
                # URL 配错会一次都不触发——那条恰恰最需要日志。
                self._states_ok = False
                self._cache_ts = time.time()   # 退避同非 200 支（一轮 6-8 个点各打一次网络）
                if not self._states_warned:
                    self._states_warned = True
                    logger.warning("[HA] states 刷新失败，此后能力预检失效、状态查询"
                                   "读空（本条闩锁至下次成功）: %s", e)
                else:
                    logger.debug("[HA] states 刷新失败: %s", e)
            # v1.1.21：去掉 `or not self._areas`——空注册表正是"加载失败"的形态，
            # 无条件重试等于把上一条的退避抹掉（每轮语音都再拉一次）
            if time.time() - self._reg_ts > self._REG_TTL:
                await self._load_registries()

    @staticmethod
    def _device_area_map(rows, areas: dict) -> dict:
        """设备注册表行 → {device_id: 区域名}（只收本家已注册的区域）。

        区域挂在**设备**上时，实体自身的 area_id 为空，须由这里提供继承源。
        areas 里没有的区域 id（已删/未同步）一律丢弃——区域名缺席时不得拿原始
        uuid 顶替（下游按名比对，uuid 会造成"永远比对不上"的假失配）。
        """
        out: dict[str, str] = {}
        for d in rows or []:
            if not isinstance(d, dict):
                continue
            did = d.get("id")
            aid = d.get("area_id")
            if not did or not aid:
                continue
            nm = (areas or {}).get(aid)
            if nm:
                out[str(did)] = nm
        return out

    @staticmethod
    def _needs_device_area(rows) -> bool:
        """实体表里是否存在"自身无区域、但挂着设备"的行。

        决定要不要补拉设备注册表：真客户端多一条 WS 命令开销很小，但对**不发
        device_id 的替身/极老 HA**（以及自家 test_v1044 的 WS 假服务器）而言，
        拉了就是一次 10s 命令级超时。这里按"确实有人需要继承"才拉——零候选
        时一次网络往返都不浪费。"""
        for e in rows or []:
            if not isinstance(e, dict):
                continue
            if e.get("disabled_by") or e.get("hidden_by"):
                continue
            if not e.get("entity_id") or e.get("area_id"):
                continue
            if e.get("device_id"):
                return True
        return False

    @staticmethod
    def _parse_registry(rows, areas: dict,
                        device_area: dict | None = None) -> tuple[dict, dict, dict]:
        """实体注册表行 → (entity→区域名, entity→语音别名列表, entity→device_class)。

        别名两形态都认：新版 HA 是字符串列表，老版是 {alias: {...}} dict；
        `name`（用户改名）本身就是最高优先级的"别名"，一并收。

        v1.1.28 **区域继承**：实体自身 `area_id` 为空时，按本行 `device_id` 到
        设备注册表查所属设备的区域（device_area 来自 _device_area_map）。实锤
        动机：本机（192.168.1.91）`config/entity_registry/list` 的 `area_id`
        **全为 null**、区域只挂在设备上 ⇒ 只读实体表时 `_entity_area` 恒空，
        一切按区域收窄的逻辑（歧义闸/能力预裁/过宽目标闸/查询族区域过滤）
        全部退化。**实体自带的区域恒优先**（用户在 HA 里给单颗实体挪了房间，
        那就是它的房间；设备级只是它的缺省）。
        """
        ent_map: dict[str, str] = {}
        alias_map: dict[str, list[str]] = {}
        dc_map: dict[str, str] = {}
        for e in rows:
            if not isinstance(e, dict):
                continue
            eid = e.get("entity_id")
            if not eid:
                continue
            if e.get("disabled_by") or e.get("hidden_by"):
                continue            # 停用/隐藏实体不进词表（真机护栏）
            aid = e.get("area_id")
            if aid:
                # 第四轮审计 C3：区域已删（注册表里查无）时**不得拿 uuid 顶替**
                # ——与 _device_area_map『已删区域一律丢弃』同纪律；宁可无区域，
                # 下游按无元数据处理，也绝不把 uuid 当区域名念给用户。
                _an = areas.get(aid)
                if _an:
                    ent_map[eid] = _an
            elif device_area:
                # 区域继承（实体未自带时取设备所属区域；见本函数 docstring）
                inherited = device_area.get(str(e.get("device_id") or ""))
                if inherited:
                    ent_map[eid] = inherited
            names: list[str] = []
            for key in ("name", "original_name"):
                v = e.get(key)
                if isinstance(v, str) and v.strip():
                    names.append(v.strip())
            al = e.get("aliases")
            if isinstance(al, dict):
                al = list(al.keys())
            for v in (al or []):
                if isinstance(v, str) and v.strip():
                    names.append(v.strip())
            seen: set[str] = set()
            uniq = [x for x in names if not (x in seen or seen.add(x))]
            if uniq:
                alias_map[eid] = uniq
            dcv = e.get("device_class")
            if isinstance(dcv, str) and dcv:
                dc_map[eid] = dcv
        return ent_map, alias_map, dc_map

    @staticmethod
    def _parse_platforms(rows) -> dict[str, str]:
        """实体注册表行 → {entity_id: 所属集成(platform)}。

        单独一张表、不改 `_parse_registry` 的三元组返回——那函数被 5 处测试直调，
        加返回值等于把它们的解包全撞坏（ additive 才是这条链该有的改法）。
        停用/隐藏实体照旧不进表（与 `_parse_registry` 同判据，否则词表与真机不一致）。
        """
        out: dict[str, str] = {}
        for e in (rows or []):
            if not isinstance(e, dict):
                continue
            eid = e.get("entity_id")
            if not eid or e.get("disabled_by") or e.get("hidden_by"):
                continue
            plat = e.get("platform")
            if isinstance(plat, str) and plat.strip():
                out[eid] = plat.strip()
        return out

    @staticmethod
    def _parse_devices(rows) -> dict[str, str]:
        """实体注册表行 → {entity_id: device_id}（批量播报按"台"数数要用）。

        与 `_parse_platforms` 同判据、同改法：单独一张表，不碰 `_parse_registry`
        的三元组。**没有 device_id 的实体不进表**——调用方按"每台一条"归堆时，
        查不到就各自成组（与集成侧 `_bulk_one_per_device` 同口径，宁多不少）。
        """
        out: dict[str, str] = {}
        for e in (rows or []):
            if not isinstance(e, dict):
                continue
            eid = e.get("entity_id")
            if not eid or e.get("disabled_by") or e.get("hidden_by"):
                continue
            dev = e.get("device_id")
            if isinstance(dev, str) and dev.strip():
                out[eid] = dev.strip()
        return out

    @staticmethod
    def _has_satellite_rows(rows) -> bool:
        """实体注册表里是否有 assist_satellite.*（决定要不要补拉设备树）。"""
        for e in rows or []:
            if not isinstance(e, dict):
                continue
            if str(e.get("entity_id") or "").startswith("assist_satellite."):
                return True
        return False

    @staticmethod
    def _satellite_device_closure(ent_rows, device_rows) -> set:
        """assist_satellite 所在设备 + 设备 via_device 连通簇 → 卫星自有设备集。

        为什么取整棵连通树：MA 给卫星创建的播放器是**另一台 device**，只有
        via_device 链把它和卫星硬件连在一起；只看 platform/config_entry 或
        只看同一 device_id 都抓不到它。按无向连通分量收口（父子都覆盖）；没有
        via_device 关系或设备表缺失时，至少保留直接承载 assist_satellite 的设备。
        永不抛：坏行直接跳过。
        """
        try:
            direct = {
                str(e.get("device_id") or "").strip()
                for e in (ent_rows or [])
                if isinstance(e, dict)
                and str(e.get("entity_id") or "").startswith("assist_satellite.")
                and e.get("device_id")
            }
            direct.discard("")
            if not direct:
                return set()
            adj: dict[str, set] = {}
            for d in device_rows or []:
                if not isinstance(d, dict):
                    continue
                did = str(d.get("id") or "").strip()
                if not did:
                    continue
                parent = d.get("via_device_id")
                if isinstance(parent, (tuple, list)):
                    parent = parent[-1] if parent else None
                parent = str(parent or "").strip()
                if parent:
                    adj.setdefault(did, set()).add(parent)
                    adj.setdefault(parent, set()).add(did)
            seen = set(direct)
            stack = list(direct)
            while stack:
                cur = stack.pop()
                for nxt in adj.get(cur, ()):
                    if nxt not in seen:
                        seen.add(nxt)
                        stack.append(nxt)
            return seen
        except Exception:  # noqa: BLE001
            return set()

    async def _load_registries(self) -> None:
        # v1.0.44 根治：现代 HA（2024.4 起）已**删除** /api/config/* REST——区域/
        # 实体注册表只剩 WebSocket 通道。旧实现 `if r.status == 200` 静默吞 404，
        # _areas 恒空 → 查询族永远走「还没同步到房间信息」降级（多颗温度传感器
        # 拒答，且用户绑定区域也无效——现场 2026-09-11 15:10 实证，klar 同机
        # 走 WS 读到 7 个房间为对照）。新次序：WS 主通道（Bearer header /
        # auth_required 消息双形态）→ REST 兼容老 HA；双双失败不再静默：
        # WARN + last_error（状态页可见），杜绝"恒空但看似正常"。
        try:
            areas, ent_map, alias_map, dc_map, plat, devs = await self._ws_registries()
            self._apply_registries(areas, ent_map, alias_map, dc_map, plat, devs)
            return
        except Exception as e:
            logger.warning("[HA] 注册表 WebSocket 拉取失败，回落 REST（老 HA 形态）: %s", e)
        areas, ent_map, alias_map, dc_map, plat, devs, err = await self._rest_registries()
        if areas is None:
            self.last_error = f"registry: ws+rest 均失败（rest: {err}）"
            # v1.1.21：失败也推进窗口（退避）——旧式不写 _reg_ts ⇒ TTL 一到立刻重试，
            # 而整段注册表加载持 _lock（最坏 ~110s），每轮语音都会被拖过设备 20s 超时
            self._reg_ts = time.time()
            return
        self._apply_registries(areas, ent_map, alias_map, dc_map, plat, devs)

    def _apply_registries(self, areas: dict, ent_map: dict,
                          alias_map: dict | None = None,
                          dc_map: dict | None = None,
                          platform_map: dict | None = None,
                          device_map: dict | None = None) -> None:
        self._areas = areas
        self._entity_area = ent_map
        # v1.2.10：实体→所属集成表（批量口令据此把"语音卫星自己"摘出去；
        # 老 HA/拉取失败时为空表 ⇒ 判据按"认不出＝不排除"放行，绝不瞎摘客户的设备）
        self._entity_platform = platform_map or {}
        # v1.2.10：实体→设备表（批量播报按"台"数数用；空表 ⇒ 每条实体自成一摊，
        # 只会把"2 台"报成"2 摊"，绝不凭空少报客户能点名的设备）
        self._entity_device = device_map or {}
        # v1.1.4 第 2 步补口：实体注册表里**已经在 HA 侧填好的语音别名**与
        # device_class 一并接住。别名是最省钱的覆盖面来源——用户自己在 HA
        # 「设备与服务→实体→别名」里写的叫法，过去我们完全没读，等于把已经
        # 拿到的语料丢掉，反过来要求用户按我们的手抄词表说话。
        self._entity_alias = alias_map or {}
        self._entity_device_class = dc_map or {}
        self._reg_ts = time.time()

    def _ws_endpoints(self) -> list[str]:
        """由 base 派生 WS 端点候选（_url 唯一真源同款定式）。官方实证两形态
        （developers.home-assistant.io/docs/add-ons/communication/）：
        supervisor http://supervisor/core/api → http://supervisor/core/websocket
          （专用代理，SUPERVISOR_TOKEN 走 auth_required 消息认证）；
        直连     http://h:8123(/api)          → http://h:8123/api/websocket。
        多候选顺序试探，端点差异不赌形态。
        """
        b = self.base[:-4] if self.base.endswith("/api") else self.base.rstrip("/")
        eps = []
        if "supervisor" in b:
            eps.append(f"{b}/websocket")          # 官方 supervisor WS 代理（实证形态）
        eps.append(f"{b}/api/websocket")          # 直连 HA core 形态
        return eps

    _WS_CMD_TIMEOUT_S = 10.0   # M1（2026-09-23 深审）：注册表命令级悬挂枪
    # 2026-12-23 金标复测：``config/entity_registry/list`` 在 400+ 实体、
    # 走 Tailscale 远端 HA 时实测 8~15s 才回（本地 supervisor 代理则毫秒级）。
    # 注册表读取只在 300s TTL 到期时发生；沿用 10s 命令枪会把「慢但正常」判成
    # WS 通道失败 → 退到现代 HA 已删除的 REST → _entity_area 恒空 → 区域类口令
    # 全灭（金标 #14/#15/#16/#18/#23 实录）。注册表读取用单独的 30s 上限；
    # 普通命令仍是 10s，不把悬挂枪整体放宽。
    _WS_REGISTRY_CMD_TIMEOUT_S = 30.0

    async def _ws_cmd(self, ws, mtype: str, timeout: Optional[float] = None) -> Any:
        self._ws_id = getattr(self, "_ws_id", 0) + 1
        mid = self._ws_id
        cmd_timeout = self._WS_CMD_TIMEOUT_S if timeout is None else timeout
        # M1：半开 TCP（NAT 静默丢会话，对端不再回帧）时 receive 永挂，调用方
        # 挂在管线 await 点=整轮语音无响应且零报错。TTS v1.0.45 同律：
        # wait_for 让悬挂可失败，异常沿 _ws_registries 端点循环换候选/降级。
        await asyncio.wait_for(ws.send_json({"id": mid, "type": mtype}),
                               timeout=cmd_timeout)
        while True:
            m = await asyncio.wait_for(ws.receive_json(),
                                       timeout=cmd_timeout)
            if m.get("id") == mid:
                if m.get("type") == "result" and m.get("success"):
                    return m.get("result")
                raise RuntimeError(f"{mtype} → {str(m)[:200]}")
            # 其余帧为 event 推送（订阅制下不该出现），忽略继续等本命令结果

    async def _ws_registries(self) -> tuple[dict, dict, dict, dict, dict, dict]:
        """一次连接拉区域+实体注册表。auth 双形态：新版 HA 接受 ws 请求携带
        Authorization header（服务端静默不发首帧）；老式连接首帧 auth_required →
        消息认证。首帧 1s 探测区分两态。
        """
        last_err: Optional[Exception] = None
        for url in self._ws_endpoints():
            try:
                async with self._session.ws_connect(url, timeout=10) as ws:
                    try:
                        first = await asyncio.wait_for(ws.receive_json(), timeout=1.0)
                    except asyncio.TimeoutError:
                        first = {}
                    if first.get("type") == "auth_required":
                        await ws.send_json({"type": "auth", "access_token": self.token})
                        # M1 同病灶：auth 回帧同属可悬挂点（发完 token 永等）
                        a = await asyncio.wait_for(ws.receive_json(),
                                                   timeout=self._WS_CMD_TIMEOUT_S)
                        if a.get("type") != "auth_ok":
                            raise RuntimeError(f"WS 认证失败: {str(a)[:120]}")
                    elif first.get("type") in ("auth_invalid", "auth_error"):
                        raise RuntimeError(f"WS 认证被拒: {str(first)[:120]}")
                    reg_timeout = self._WS_REGISTRY_CMD_TIMEOUT_S
                    areas = {a["area_id"]: (a.get("name") or a["area_id"])
                             for a in (await self._ws_cmd(
                                 ws, "config/area_registry/list", timeout=reg_timeout) or [])}
                    ent_rows = await self._ws_cmd(
                        ws, "config/entity_registry/list", timeout=reg_timeout) or []
                    # v1.1.28：设备注册表只做**区域继承增强**——拉失败/该老 HA 没有
                    # 这条命令时随即降级到“只看实体自带区域”，绝不让整份注册表加载
                    # 失败——区域是**增强项**，实体/别名/device_class 才是主数据；
                    # 因增强项失败把主数据一起丢掉，等于重演 v1.0.44 那次"区域恒空
                    # 但看似正常"的静默失误。
                    dev_area: dict = {}
                    device_rows = []
                    # v3.0.6：除区域继承外，存在 assist_satellite 实体时也必须拉
                    # 设备表——用于 via_device 树识别 MA 给卫星另建的播放器设备。
                    if (areas and self._needs_device_area(ent_rows)) \
                            or self._has_satellite_rows(ent_rows):
                        try:
                            device_rows = await self._ws_cmd(
                                ws, "config/device_registry/list",
                                timeout=reg_timeout) or []
                            dev_area = self._device_area_map(device_rows, areas)
                        except Exception as de:
                            logger.warning("[HA] 设备注册表拉取失败（区域继承/卫星"
                                           "设备树降级）: %s", de)
                            device_rows = []
                    self._satellite_device_ids = self._satellite_device_closure(
                        ent_rows, device_rows)
                    ent_map, alias_map, dc_map = self._parse_registry(
                        ent_rows, areas, dev_area)
                    return (areas, ent_map, alias_map, dc_map,
                            self._parse_platforms(ent_rows),
                            self._parse_devices(ent_rows))
            except Exception as e:  # 端点形态差异：换下一个候选
                last_err = e
                continue
        raise last_err or RuntimeError("无可用 WS 端点")

    async def _rest_registries(self) -> tuple[Optional[dict], Optional[dict], dict,
                                              dict, dict, dict, str]:
        """老 HA（<2024.4）REST 兼容通道。非 200 不再静默——回传原因入 last_error。"""
        try:
            async with self._session.get(self._url("/api/config/area_registry/list")) as r:
                if r.status != 200:
                    return None, None, {}, {}, {}, {}, f"areas {r.status}"
                areas = {a["area_id"]: a.get("name", a["area_id"]) for a in await r.json()}
            async with self._session.get(self._url("/api/config/entity_registry/list")) as r:
                rows = await r.json() if r.status == 200 else []
            # 同 WS 通道口径：设备注册表只补区域继承，失败即降级（见 _ws_registries）
            dev_area: dict = {}
            device_rows = []
            if (areas and self._needs_device_area(rows or [])) \
                    or self._has_satellite_rows(rows or []):
                try:
                    async with self._session.get(
                            self._url("/api/config/device_registry/list")) as r:
                        if r.status == 200:
                            device_rows = await r.json()
                        dev_area = self._device_area_map(device_rows, areas)
                except Exception as de:
                    logger.debug("[HA] REST 设备注册表读取失败（区域继承降级）: %s", de)
                    device_rows = []
            self._satellite_device_ids = self._satellite_device_closure(
                rows or [], device_rows)
            ent_map, alias_map, dc_map = self._parse_registry(rows or [], areas, dev_area)
            return (areas, ent_map, alias_map, dc_map,
                    self._parse_platforms(rows), self._parse_devices(rows), "")
        except Exception as e:
            return None, None, {}, {}, {}, {}, str(e)

    async def states(self) -> dict[str, dict]:
        await self.refresh_states()
        return dict(self._states)

    _STATES_STALE_S = 90.0   # 超过 5s TTL 的 18 倍仍未成功刷新＝明确陈旧

    def states_stale(self) -> str:
        """快照是否可能陈旧/失效：返回 "" 或具名原因（第四轮审计 P2 ②/⑤）。

        查询族据此在应答里如实加注——旧形 refresh 失败只写 last_error 并保留旧
        快照，用户听到的是过期数字且毫无提示。永不抛。
        """
        try:
            if self._states_ts <= 0:
                return "HA 状态尚未取到"
            age = time.time() - self._states_ts
            if not self._states_ok:
                return f"上次状态读取失败（快照约 {int(age)} 秒前）"
            if age > self._STATES_STALE_S:
                return f"状态快照已 {int(age)} 秒未更新"
        except Exception:  # noqa: BLE001
            return ""
        return ""

    async def get_state(self, entity_id: str) -> Optional[dict]:
        """单实体状态（P1 音乐「正在播放」查询用）。走 TTL 缓存 + WS 增量回灌，
        不打网络单查；一切失败折叠 None，永不抛（查询失败绝不影响主链）。"""
        if not entity_id:
            return None
        try:
            await self.refresh_states()
            return self._states.get(str(entity_id))
        except Exception:
            return None

    def apply_state_event(self, event: dict) -> None:
        """WS 订阅回灌（state_changed）。"""
        if not event:
            return
        new = event.get("data", {}).get("new_state")
        eid = event.get("data", {}).get("entity_id")
        if eid:
            if new:
                self._states[eid] = new
            else:
                self._states.pop(eid, None)

    # ── 查询族支撑：按区域/域找实体 ──────────────────────────────
    async def find_entities(self, area: str = "", domains: tuple = (), name_contains: str = "") -> list[dict]:
        states = await self.states()
        out = []
        for eid, ent in states.items():
            dom = eid.split(".", 1)[0]
            if domains and dom not in domains:
                continue
            if area and self._entity_area.get(eid) != area and area not in (ent.get("attributes", {}) or {}).get("friendly_name", ""):
                continue
            if name_contains and name_contains not in (ent.get("attributes", {}) or {}).get("friendly_name", ""):
                continue
            out.append(ent)
        return out


    async def area_names(self) -> list[str]:
        await self.refresh_states()
        return sorted(set(self._areas.values()))

    async def get_config(self) -> dict:
        """/api/config（time_zone、version 等；失败返回 {}）。"""
        if not self.ok or self._session is None:
            return {}
        try:
            async with self._session.get(self._url("/api/config")) as r:
                if r.status == 200:
                    return await r.json()
        except Exception as e:
            logger.debug("[HA] config 读取失败: %s", e)
        return {}

    async def rest_get(self, path: str, timeout: float = 6.0,
                       headers: dict | None = None):
        """通用带鉴权 GET（Web 场景页数据源；path 自带 /api 前缀，同 _url 纪律）。
        一切失败折叠 None，永不抛。"""
        if not self.ok or self._session is None:
            return None
        try:
            kwargs = {"timeout": aiohttp.ClientTimeout(total=timeout)}
            if headers:
                kwargs["headers"] = headers
            async with self._session.get(
                    self._url(path),
                    **kwargs) as r:
                if r.status == 200:
                    return await r.json(content_type=None)
                logger.debug("[HA] GET %s → HTTP %s", path, r.status)
        except Exception as e:
            logger.debug("[HA] GET %s 失败: %s", path, e)
        return None

    async def rest_get_status(self, path: str, timeout: float = 6.0,
                              headers: dict | None = None) -> dict:
        """带鉴权 GET 的状态保留版（配置流程轮询等需区分 404 与 HA 故障的场景）。

        与 `rest_get` 的兼容契约不同：本方法恒返回结构化结果、永不抛：
          {"ok": True, "status": 200, "data": <JSON>}
          {"ok": False, "status": <HTTP 状态；传输失败为 None>, "error": "..."}
        `error` 只用固定短文案，不携带请求头/令牌/内部异常文本。
        headers 与 `rest_get` 同式：仅传入时交给 aiohttp，由 session 默认头
        （如 Authorization）自动合并；不传时不注入空头。
        """
        if not self.ok or self._session is None:
            return {"ok": False, "status": None, "error": "HA 通道未就绪"}
        try:
            kwargs = {"timeout": aiohttp.ClientTimeout(total=timeout)}
            if headers:
                kwargs["headers"] = headers
            async with self._session.get(self._url(path), **kwargs) as r:
                if r.status != 200:
                    logger.debug("[HA] GET %s → HTTP %s", path, r.status)
                    return {"ok": False, "status": r.status,
                            "error": f"HA 返回 HTTP {r.status}"}
                try:
                    data = await r.json(content_type=None)
                except asyncio.TimeoutError:
                    raise
                except Exception as e:  # noqa: BLE001
                    logger.debug("[HA] GET %s 响应不是有效 JSON: %s", path, e)
                    return {"ok": False, "status": 200,
                            "error": "HA 返回内容无法解析"}
                return {"ok": True, "status": 200, "data": data}
        except asyncio.TimeoutError:
            logger.debug("[HA] GET %s 超时", path)
            return {"ok": False, "status": None, "error": "HA 请求超时"}
        except Exception as e:  # noqa: BLE001
            logger.debug("[HA] GET %s 失败: %s", path, e)
            return {"ok": False, "status": None, "error": "HA 连接失败"}

    async def rest_write(self, method: str, path: str, body: dict | None = None,
                         timeout: float = 8.0, headers: dict | None = None) -> dict:
        """带鉴权写通道（v1.0.34 场景/自动化页内操作：测试/改名/编辑）。
        恒返回结构化 dict（失败折叠 {"success": False, "error": …}），永不抛。"""
        if not self.ok or self._session is None:
            return {"success": False, "error": "HA 连接不可用"}
        try:
            kwargs = {"json": body or {}, "timeout": aiohttp.ClientTimeout(total=timeout)}
            if headers:
                kwargs["headers"] = headers
            async with self._session.request(
                    method, self._url(path), **kwargs) as r:
                try:
                    j = await r.json(content_type=None)
                except Exception:
                    j = None
                if isinstance(j, dict):
                    if r.status >= 400 and "success" not in j:
                        j["success"] = False
                    j.setdefault("success", r.status < 400)
                    return j
                if r.status < 400:
                    return {"success": True}
                return {"success": False, "error": f"HTTP {r.status}"}
        except Exception as e:
            logger.debug("[HA] %s %s 失败: %s", method, path, e)
            return {"success": False, "error": str(e)[:120]}

    async def rest_write_status(self, method: str, path: str,
                                body: dict | None = None, timeout: float = 8.0,
                                headers: dict | None = None) -> dict:
        """带鉴权写请求的状态保留版（配置流程需要区分 404 与瞬时故障）。

        返回 `{"ok": bool, "status": int|None, "data": <JSON|None>, "error": str}`；
        不抛异常、错误文案不回显内部异常/令牌。与 `rest_get_status` 同形，供
        Music Assistant 表单推进/取消遇 HA 404（流程已结束）时精确收口。
        """
        if not self.ok or self._session is None:
            return {"ok": False, "status": None, "data": None,
                    "error": "HA 通道未就绪"}
        try:
            kwargs = {"json": body or {},
                      "timeout": aiohttp.ClientTimeout(total=timeout)}
            if headers:
                kwargs["headers"] = headers
            async with self._session.request(
                    method, self._url(path), **kwargs) as r:
                try:
                    data = await r.json(content_type=None)
                except asyncio.TimeoutError:
                    raise
                except Exception:
                    data = None
                if r.status < 400:
                    return {"ok": True, "status": r.status, "data": data,
                            "error": ""}
                return {"ok": False, "status": r.status, "data": data,
                        "error": f"HA 返回 HTTP {r.status}"}
        except asyncio.TimeoutError:
            logger.debug("[HA] %s %s 超时", method, path)
            return {"ok": False, "status": None, "data": None,
                    "error": "HA 请求超时"}
        except Exception as e:
            logger.debug("[HA] %s %s 失败: %s", method, path, e)
            return {"ok": False, "status": None, "data": None,
                    "error": "HA 连接失败"}

    # ── 事件旁路（v4 §2 旁路：回合留痕）──────────────────────────
    async def fire_event(self, event_type: str, data: dict) -> None:
        if not self.ok or self._session is None:
            return
        try:
            async with self._session.post(self._url(f"/api/events/{event_type}"),
                                          json={"event_data": data}) as r:
                await r.read()
        except Exception as e:
            logger.debug("[HA] 事件 %s 发送失败: %s", event_type, e)
