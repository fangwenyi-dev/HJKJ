# -*- coding: utf-8 -*-
"""2026-12-28 WebUI 审计 Apple Home 页修复回归。

覆盖：
* HA EntityFilter 六键语义（含 glob、4a/4b 优先级、显式 include 优先）；
* HomeKit 对 hidden_by / entity_category 的可见性过滤；
* covers_included（全部品牌 cover）与 openers_*（慧尖开窗器）的语义分离；
* 选项保存后的配对通知检查（已配对/无通知/读取失败/未知/未 reload）；
* 前端 request() 严格 JSON 解析与卡片/警告的新字段。

全部使用临时目录 + FakeHA；不发真实 HA 请求。
"""
from __future__ import annotations

import copy
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

import apple_home_agent as agent_mod
import test_apple_home_agent as base
import test_apple_home_fixes_v273 as fx


OTHER_COVER = "cover.other_brand_window"
OTHER_COVER_ENTITY = {
    "entity_id": OTHER_COVER,
    "platform": "demo",
    "unique_id": "other_brand_window",
    "name": None,
    "disabled_by": None,
}


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat()


def _write_entries(config: Path, entries: list[dict]) -> None:
    (config / ".storage" / "core.config_entries").write_text(
        json.dumps({"version": 1, "data": {"entries": entries}}),
        encoding="utf-8",
    )


def _registry_items(config: Path):
    path = config / ".storage" / "core.entity_registry"
    return json.loads(path.read_text(encoding="utf-8"))


def _write_registry(config: Path, data) -> None:
    (config / ".storage" / "core.entity_registry").write_text(
        json.dumps(data, ensure_ascii=False), encoding="utf-8"
    )


def _runtime(entry: dict, *, modified_at: float | None = None) -> list[dict]:
    item = {
        "entry_id": base.ENTRY_ID,
        "domain": "homekit",
        "title": entry["title"],
        "state": "loaded",
        "source": entry.get("source", "user"),
    }
    if modified_at is not None:
        item["modified_at"] = modified_at
    return [item]


def _status_entry(tmp_path, filter_data, *, source="import", registry_extra=None):
    entry = copy.deepcopy(base._existing_entry())
    entry["source"] = source
    entry["data"]["filter"] = filter_data
    agent, ha, config = base.build_env(tmp_path, entries=[entry])
    if registry_extra:
        registry = _registry_items(config)
        registry["data"]["entities"].extend(registry_extra)
        _write_registry(config, registry)
    ha.runtime_entries = _runtime(entry)
    agent._notifications = lambda: []
    return agent.status()["entries"][0], agent, config


# ---------------------------------------------------------------------------
# 1. EntityFilter 六键语义
# ---------------------------------------------------------------------------


def test_entity_filter_matches_ha_six_keys_4a_4b_and_globs():
    F = agent_mod.HomeKitEntityFilter
    cover = base.COVER_ID
    other = OTHER_COVER
    light = "light.kitchen"

    # 无过滤 / 只有 include / 只有 exclude
    assert F({})(cover) is True
    assert F({"include_domains": ["cover"]})(cover) is True
    assert F({"include_domains": ["cover"]})(light) is False
    assert F({"include_entities": [cover]})(cover) is True
    assert F({"include_entities": [cover]})(other) is False
    assert F({"include_entity_globs": ["cover.other_*"]})(other) is True
    assert F({"include_entity_globs": ["cover.other_*"]})(cover) is False
    assert F({"exclude_domains": ["cover"]})(cover) is False
    assert F({"exclude_domains": ["cover"]})(light) is True
    assert F({"exclude_entities": [cover]})(cover) is False
    assert F({"exclude_entities": [cover]})(other) is True
    assert F({"exclude_entity_globs": ["cover.other_*"]})(other) is False
    assert F({"exclude_entity_globs": ["cover.other_*"]})(cover) is True

    # 4a：存在 include_domains / include_entity_globs
    # 显式 include_entities 甚至优先于 exclude_domains / exclude_entities / glob
    assert F({"include_domains": ["cover"], "exclude_domains": ["cover"]})(cover) is True
    assert F({"include_domains": ["cover"], "exclude_entities": [cover]})(cover) is False
    assert F({"include_domains": ["cover"], "exclude_entity_globs": ["cover.*"]})(cover) is False
    assert F({"include_entities": [cover], "exclude_domains": ["cover"]})(cover) is True
    assert F({"include_entities": [cover], "exclude_entities": [cover]})(cover) is True
    assert F({"include_entities": [cover], "exclude_entity_globs": ["cover.*"]})(cover) is True
    # include_entity_globs 优先于 exclude_domains / exclude_entity_globs
    assert F({"include_entity_globs": ["cover.other_*"], "exclude_domains": ["cover"]})(other) is True
    assert F({"include_entity_globs": ["cover.other_*"], "exclude_entity_globs": ["cover.*"]})(other) is True
    # 但 exclude_entity_globs 会压制 include_domains
    assert F({"include_domains": ["cover"], "exclude_entity_globs": ["cover.other_*"]})(other) is False

    # 4b：只有实体级 include，带域/glob exclude
    assert F({"include_entities": [cover], "exclude_domains": ["cover"]})(cover) is True
    assert F({"include_entities": [light], "exclude_domains": ["cover"]})(cover) is False
    assert F({"include_entities": [light], "exclude_domains": ["cover"]})(light) is True
    assert F({"include_entities": [light], "exclude_entity_globs": ["cover.*"]})(light) is True

    # Case 6：只有实体级 include/exclude
    assert F({"include_entities": [cover], "exclude_entities": [cover]})(cover) is True

    # HA 跑在 Linux：glob 大小写敏感
    assert F({"include_entity_globs": ["COVER.*"]})(cover) is False

    # explicitly_* 只认实体/glob，不认域
    explicit = F({
        "include_domains": ["cover"],
        "include_entity_globs": ["cover.other_*"],
    })
    assert explicit.explicitly_included(other) is True
    assert explicit.explicitly_included(cover) is False
    explicit_exclude = F({
        "exclude_domains": ["cover"],
        "exclude_entity_globs": ["cover.other_*"],
    })
    assert explicit_exclude.explicitly_excluded(other) is True
    assert explicit_exclude.explicitly_excluded(cover) is False


# ---------------------------------------------------------------------------
# 2. status 过滤摘要 / cover 与慧尖开窗器拆分
# ---------------------------------------------------------------------------


def test_status_glob_exclusion_and_explicit_include_priority(tmp_path):
    item, _agent, _config = _status_entry(tmp_path / "a", {
        "include_domains": ["cover"],
        "exclude_entity_globs": ["cover.*"],
    })
    assert item["filter_synced"] is True
    assert item["exclude_entity_globs"] == ["cover.*"]
    assert item["covers_included"] is False
    assert item["openers_included"] is False
    assert item["openers_included_count"] == 0
    assert item["openers_included_entities"] == []
    assert item["openers_total"] == 1

    # 只有 exclude_entity_globs 时全部 cover 被排除
    item, _agent, _config = _status_entry(tmp_path / "b", {
        "exclude_entity_globs": ["cover.*"],
    })
    assert item["covers_included"] is False
    assert item["openers_included"] is False
    assert item["effective_domains"] == []

    # 显式 include_entities 优先于 exclude_domains（HA 4b）
    item, _agent, _config = _status_entry(tmp_path / "c", {
        "include_entities": [base.COVER_ID],
        "exclude_domains": ["cover"],
    })
    assert item["covers_included"] is True
    assert item["openers_included"] is True
    assert item["openers_included_count"] == 1
    assert item["openers_included_entities"] == [base.COVER_ID]
    assert item["effective_domains"] == ["cover"]


def test_only_other_brand_cover_is_not_reported_as_hujian_opener(tmp_path):
    item, _agent, _config = _status_entry(
        tmp_path,
        {"include_entities": [OTHER_COVER]},
        registry_extra=[OTHER_COVER_ENTITY],
    )
    assert item["covers_included"] is True
    assert item["openers_included"] is False
    assert item["openers_included_count"] == 0
    assert item["openers_included_entities"] == []
    assert item["openers_total"] == 1


def test_include_entity_glob_selects_only_matching_cover(tmp_path):
    item, _agent, _config = _status_entry(
        tmp_path,
        {"include_entity_globs": ["cover.other_*"]},
        registry_extra=[OTHER_COVER_ENTITY],
    )
    assert item["include_entity_globs"] == ["cover.other_*"]
    assert item["covers_included"] is True
    # 匹配到的只是其他品牌 cover，不能算慧尖开窗器已包含
    assert item["openers_included"] is False
    assert item["openers_included_entities"] == []


@pytest.mark.parametrize(
    "hidden_key,hidden_value",
    [("hidden_by", "user"), ("entity_category", "diagnostic")],
)
def test_hidden_or_diagnostic_cover_needs_explicit_include(
    tmp_path, hidden_key, hidden_value
):
    entry = copy.deepcopy(base._existing_entry())
    entry["data"]["filter"] = {"include_domains": ["cover"]}
    agent, ha, config = base.build_env(tmp_path, entries=[entry])
    registry = _registry_items(config)
    registry["data"]["entities"][0][hidden_key] = hidden_value
    _write_registry(config, registry)
    ha.runtime_entries = _runtime(entry)
    agent._notifications = lambda: []

    item = agent.status()["entries"][0]
    assert item["covers_included"] is False
    assert item["openers_included"] is False
    assert item["openers_total"] == 1

    # 用户显式 include 时，HA HomeKit 仍会桥接隐藏/诊断实体
    changed = copy.deepcopy(entry)
    changed["data"]["filter"] = {"include_entities": [base.COVER_ID]}
    _write_entries(config, [changed])
    item = agent.status()["entries"][0]
    assert item["covers_included"] is True
    assert item["openers_included"] is True
    assert item["openers_included_entities"] == [base.COVER_ID]


def test_unsynced_filter_keeps_opener_fields_unknown(tmp_path, monkeypatch):
    old = copy.deepcopy(base._existing_entry())
    old["modified_at"] = _iso(100.0)
    old["data"]["filter"] = {"include_domains": ["light"]}
    agent, ha, _config = base.build_env(tmp_path, entries=[old])
    ha.runtime_entries = _runtime(old, modified_at=200.0)
    monkeypatch.setattr(agent_mod.time, "sleep", lambda _s: None)
    item = agent._homekit_entries(wait_for_storage=True, storage_timeout=0.02)[0]
    assert item["filter_synced"] is False
    assert item["covers_included"] is None
    assert item["openers_included"] is None
    assert item["openers_included_count"] is None
    assert item["openers_included_entities"] is None
    assert item["openers_total"] is None
    assert item["include_entity_globs"] == []
    assert item["exclude_entity_globs"] == []


# ---------------------------------------------------------------------------
# 3. 选项保存后的配对通知检查
# ---------------------------------------------------------------------------


def _save_setup(
    tmp_path,
    *,
    state_file,
    before: float = 100.0,
    after: float = 101.0,
    change: bool = True,
):
    entry = copy.deepcopy(base._existing_entry())
    entry["modified_at"] = _iso(before)
    agent, ha, config = base.build_env(tmp_path, entries=[entry])
    ha.runtime_entries = _runtime(entry, modified_at=before)
    if state_file is not None:
        path = config / ".storage" / f"homekit.{base.ENTRY_ID}.state"
        path.write_text(json.dumps(state_file), encoding="utf-8")
    original = ha.request

    def fake_request(method, path, payload=None, *, timeout=None):
        if method == "POST" and path == "/config/config_entries/options/flow/flow-save":
            if change:
                ha.runtime_entries[0]["modified_at"] = after
                ha.runtime_entries[0]["state"] = "loaded"
                changed = copy.deepcopy(entry)
                changed["modified_at"] = _iso(after)
                _write_entries(config, [changed])
            return {"type": "create_entry", "title": ""}
        return original(method, path, payload, timeout=timeout)

    ha.request = fake_request  # type: ignore[method-assign]
    return agent, ha, config


def _advance_save(agent):
    return agent.advance_options(
        base.ENTRY_ID, "flow-save", "include", {"entities": []}
    )


def test_options_save_polls_pairing_when_unpaired_and_reload_confirmed(
    tmp_path, monkeypatch
):
    agent, _ha, _config = _save_setup(
        tmp_path, state_file={"version": 1, "data": {"paired_clients": {}}}
    )
    calls = {"count": 0}

    def notifications():
        calls["count"] += 1
        if calls["count"] < 2:
            return []
        return [base._notification(base.ENTRY_ID)]

    agent._notifications = notifications
    agent._fetch_qr_data_url = lambda _path: "data:image/svg+xml;base64,AAAA"
    monkeypatch.setattr(agent_mod.time, "sleep", lambda _s: None)

    result = _advance_save(agent)
    assert result["done"] is True
    assert result["pairing_status"] == "available"
    assert result["pairing"]["pin"] == "123-45-678"
    assert result["pairing"]["qr_available"] is True
    assert calls["count"] >= 2, "未配对桥的配对通知应短轮询等待，不能只读一次"


def test_options_save_paired_bridge_does_not_wait_for_notifications(tmp_path):
    agent, _ha, _config = _save_setup(
        tmp_path,
        state_file={
            "version": 1,
            "data": {"paired_clients": {"client-uuid": {"permissions": 1}}},
        },
    )

    def fail():
        raise AssertionError("已配对桥不应去读取配对通知")

    agent._notifications = fail
    result = _advance_save(agent)
    assert result["done"] is True
    assert result["pairing_status"] == "paired"
    assert result["pairing"] is None


def test_options_save_reports_pairing_read_failure_without_failing_save(tmp_path):
    agent, _ha, _config = _save_setup(
        tmp_path, state_file={"version": 1, "data": {"paired_clients": {}}}
    )

    def broken():
        raise agent_mod.AgentError(
            "读取 HA 配对通知失败：无法连接 HA WebSocket",
            502,
            "pairing_notifications_unavailable",
        )

    agent._notifications = broken
    result = _advance_save(agent)
    assert result["done"] is True
    assert result["pairing_status"] == "read_failed"
    assert result["pairing"] is None
    assert "无法连接 HA WebSocket" in result["pairing_error"]


def test_options_save_no_notification_is_distinct_from_paired(tmp_path, monkeypatch):
    agent, _ha, _config = _save_setup(
        tmp_path, state_file={"version": 1, "data": {"paired_clients": {}}}
    )
    agent._notifications = lambda: []
    monkeypatch.setattr(agent_mod, "SAVE_PAIRING_WAIT_TIMEOUT", 0.0)
    result = _advance_save(agent)
    assert result["done"] is True
    assert result["pairing_status"] == "no_notification"
    assert result["pairing"] is None
    assert "pairing_error" not in result


@pytest.mark.parametrize("state_file", [None, {"version": 1, "data": {}}, {"bad": True}])
def test_options_save_unknown_pairing_state_skips_wait(tmp_path, state_file):
    agent, _ha, _config = _save_setup(tmp_path, state_file=state_file)

    def fail():
        raise AssertionError("配对状态无法判定时不应空等读取通知")

    agent._notifications = fail
    result = _advance_save(agent)
    assert result["done"] is True
    assert result["pairing_status"] == "unknown"
    assert result["pairing"] is None


def test_options_save_noop_skips_pairing_check(tmp_path):
    agent, _ha, _config = _save_setup(
        tmp_path, state_file={"paired_clients": {}}, change=False
    )

    def fail():
        raise AssertionError("原样保存不会 reload，不应检查新配对通知")

    agent._notifications = fail
    result = _advance_save(agent)
    assert result["done"] is True
    assert result["pairing_status"] == "skipped"


def test_options_save_does_not_check_pairing_before_reload_is_stable(
    tmp_path, monkeypatch
):
    agent, _ha, _config = _save_setup(
        tmp_path, state_file={"paired_clients": {}}
    )

    def fail():
        raise AssertionError("entry reload 未稳定前不应检查配对通知")

    agent._notifications = fail
    monkeypatch.setattr(agent, "_wait_for_entry_reload", lambda *a, **k: False)
    result = _advance_save(agent)
    assert result["done"] is True
    assert result["pairing_status"] == "skipped"


# ---------------------------------------------------------------------------
# 4. 前端：严格 JSON 与卡片/警告
# ---------------------------------------------------------------------------


def test_js_request_rejects_2xx_non_json_and_non_object_json():
    script = (
        "var bad = [];\n"
        "function want(cond, msg) { if (!cond) bad.push(msg); }\n"
        "var INGRESS_BASE = 'http://ha.local/';\n"
        + fx._js_lib("apiBase", "request")
        + r"""
function resp(status, body, fail) {
  return {
    ok: status >= 200 && status < 300,
    status: status,
    json: function () {
      return fail ? Promise.reject(new SyntaxError('bad json')) : Promise.resolve(body);
    }
  };
}
async function call(status, body, fail) {
  global.fetch = function () { return Promise.resolve(resp(status, body, fail)); };
  try { return { value: await request('status', { timeout: 500 }) }; }
  catch (e) { return { error: e }; }
}
(async function () {
  var good = await call(200, { ok: true, entries: [] });
  want(good.value && good.value.ok === true, '合法 JSON 对象应成功');

  var html = await call(200, null, true);
  want(!!html.error && /不是预期的 JSON 对象/.test(html.error.message),
       '2xx 非 JSON 不应被当成成功');

  var nul = await call(200, null, false);
  want(!!nul.error, '2xx JSON null 不应被当成成功');

  var arr = await call(200, [], false);
  want(!!arr.error, '2xx JSON 数组不应被当成成功');

  var http = await call(502, null, true);
  want(!!http.error && /HTTP 502/.test(http.error.message),
       '非 2xx 非 JSON 错误信息应包含 HTTP 状态');

  var serverErr = await call(200, { ok: false, error: '助手错误' });
  want(!!serverErr.error && /助手错误/.test(serverErr.error.message),
       '200 + ok:false 也应抛错');

  if (bad.length) { console.log('strict-json 不符: ' + bad.join(' / ')); process.exit(1); }
  console.log('OK');
})().catch(function (e) {
  console.error(e && e.stack ? e.stack : String(e));
  process.exit(1);
});
"""
    )
    fx._run_node(script, "apple-home-strict-json")


def test_js_bridge_card_separates_cover_and_opener_scope_with_filter_globs():
    script = (
        "var S = { status: { entries: [] }, busy: false, loading: false,"
        " openers: null, selectedDomains: new Set() };\n"
        + fx._js_lib("esc", "pairingBlockHtml", "bridgesCardHtml")
        + r"""
var bad = [];
function want(cond, msg) { if (!cond) bad.push(msg); }
function entry(over) {
  var base = {
    entry_id: 'e', title: 'Bridge:21064', name: 'Bridge', port: 21064,
    state: 'loaded', include_domains: ['cover'], include_entities: [],
    include_entity_globs: [], exclude_domains: [], exclude_entities: [],
    exclude_entity_globs: [], effective_domains: ['cover'],
    covers_included: true, filter_synced: true, homekit_mode: 'bridge',
    source: 'user', yaml_managed: false, pairing: null, pairing_error: null
  };
  Object.keys(over || {}).forEach(function (k) { base[k] = over[k]; });
  return base;
}

// 只桥了其他品牌 cover：已包含 cover 仍准确，但不能说成慧尖开窗器已包含。
S.status = { entries: [entry({
  openers_included: false, openers_included_count: 0,
  openers_included_entities: [], openers_total: 1
})] };
var html = bridgesCardHtml();
want(html.indexOf('已包含 cover') >= 0, '只包含其他品牌 cover 时“已包含 cover”应保留');
want(html.indexOf('未包含慧尖开窗器') >= 0, '必须提示慧尖开窗器未包含');
want(html.indexOf('已包含慧尖开窗器') < 0, '不能声称已包含慧尖开窗器');
want(html.indexOf('可能只桥接了其他品牌') >= 0, '应解释只桥了其他品牌 cover');

// 确实包含慧尖开窗器：显示数量，不再显示“未包含/仅其他品牌”警告。
S.status = { entries: [entry({
  openers_included: true, openers_included_count: 1,
  openers_included_entities: ['cover.kai_chuang_qi_123f_0003_36'],
  openers_total: 1
})] };
html = bridgesCardHtml();
want(html.indexOf('已包含慧尖开窗器 1 台') >= 0, '应显示已包含慧尖开窗器数量');
want(html.indexOf('未包含慧尖开窗器') < 0, '已包含时不应再提示未包含');
want(html.indexOf('可能只桥接了其他品牌') < 0, '已包含时不应触发仅其他品牌警告');

// 旧后端没有 openers_* 字段：保留旧文案，且不得误报“未包含慧尖开窗器”。
S.status = { entries: [entry({})] };
html = bridgesCardHtml();
want(html.indexOf('已包含 cover') >= 0, '旧响应应继续显示已包含 cover');
want(html.indexOf('未包含慧尖开窗器') < 0, '旧响应不得误报未包含慧尖开窗器');
want(html.indexOf('cover 状态未知') < 0, '有 covers_included=true 时不应显示 cover 状态未知');

// 六键过滤摘要包含 glob。
S.status = { entries: [entry({
  include_domains: [], include_entities: [],
  include_entity_globs: ['cover.other_*'],
  exclude_entity_globs: ['cover.private_*'],
  effective_domains: ['cover'], covers_included: true,
  openers_included: false, openers_included_count: 0, openers_total: 1
})] };
html = bridgesCardHtml();
want(html.indexOf('包含 1 条通配') >= 0, '过滤摘要未显示 include glob');
want(html.indexOf('排除 1 条通配') >= 0, '过滤摘要未显示 exclude glob');

if (bad.length) { console.log('opener-scope 不符: ' + bad.join(' / ')); process.exit(1); }
console.log('OK');
"""
    )
    fx._run_node(script, "apple-home-opener-scope")
