# -*- coding: utf-8 -*-
"""v2.8.2：Apple Home 写后磁盘/REST 同步、exclude、no-op reload 与 flow 过期。

全部在临时目录 + FakeHA 上跑；时间 sleep 用 monkeypatch 加速，但保留真实的
modified_at 比较和轮询逻辑。
"""
from __future__ import annotations

import copy
import io
import json
import time
import urllib.error
from datetime import datetime, timezone
from pathlib import Path

import pytest

import apple_home_agent as agent_mod
import test_apple_home_agent as base


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat()


def _write_entries(config: Path, entries: list[dict]) -> None:
    (config / ".storage" / "core.config_entries").write_text(
        json.dumps({"version": 1, "data": {"entries": entries}}),
        encoding="utf-8",
    )


def _runtime(entry_id: str = base.ENTRY_ID, modified_at: float | None = None) -> dict:
    item = {
        "entry_id": entry_id,
        "domain": "homekit",
        "title": "HASS Bridge:21064",
        "state": "loaded",
        "source": "user",
    }
    if modified_at is not None:
        item["modified_at"] = modified_at
    return item


def test_status_waits_for_delayed_storage_and_returns_new_filter(tmp_path, monkeypatch):
    old = base._existing_entry()
    old["modified_at"] = _iso(100.0)
    old["data"]["filter"] = {"include_domains": ["light"]}
    agent, ha, config = base.build_env(tmp_path, entries=[old])
    ha.runtime_entries = [_runtime(modified_at=200.0)]
    new = copy.deepcopy(old)
    new["modified_at"] = _iso(200.0)
    new["data"]["filter"] = {"include_domains": ["cover"]}
    state = {"reads": 0}
    original_read = agent._read_config_entries

    def delayed_read():
        state["reads"] += 1
        if state["reads"] >= 2:
            # 磁盘在第二次读取前才追上来（模拟 HA 的 1s Store 延迟落盘）。
            _write_entries(config, [new])
        return original_read()

    monkeypatch.setattr(agent, "_read_config_entries", delayed_read)
    monkeypatch.setattr(agent_mod.time, "sleep", lambda _s: None)
    agent._notifications = lambda: []
    entry = agent.status()["entries"][0]
    assert state["reads"] >= 2
    assert entry["filter_synced"] is True
    assert entry["include_domains"] == ["cover"]
    assert entry["covers_included"] is True


def test_status_never_returns_stale_filter_when_storage_lags_past_timeout(
    tmp_path, monkeypatch
):
    old = base._existing_entry()
    old["modified_at"] = _iso(100.0)
    old["data"]["filter"] = {"include_domains": ["light"]}
    agent, ha, _config = base.build_env(tmp_path, entries=[old])
    ha.runtime_entries = [_runtime(modified_at=200.0)]
    monkeypatch.setattr(agent_mod.time, "sleep", lambda _s: None)
    entry = agent._homekit_entries(wait_for_storage=True, storage_timeout=0.02)[0]
    assert entry["filter_synced"] is False
    assert entry["include_domains"] == []
    assert entry["include_entities"] == []
    assert entry["effective_domains"] == []
    # 未知 ≠ 未包含：UI 用 None 显示“配置同步中”，不能误报“未包含 cover”。
    assert entry["covers_included"] is None
    assert entry["homekit_mode"] == ""


def test_deleted_bridge_is_not_resurrected_from_stale_storage(tmp_path):
    old = base._existing_entry()
    agent, ha, _config = base.build_env(tmp_path, entries=[old])
    ha.runtime_entries = []  # REST 已没有该条目；磁盘仍停留在删除前
    agent._notifications = lambda: []
    assert agent.status()["entries"] == []
    assert agent._homekit_entries() == []


def test_create_bridge_waits_for_delayed_storage_and_returns_correct_filter(
    tmp_path, monkeypatch
):
    agent, ha, config = base.build_env(tmp_path, entries=[])
    ha.flow_user_response = {
        "type": "form", "flow_id": "flow-hk-sync", "step_id": "user", "errors": {},
        "data_schema": [{
            "type": "multi_select", "name": "include_domains", "default": [],
            "options": {"cover": "Cover"},
        }],
    }
    ha.flow_pairing_response = {
        "type": "form", "flow_id": "flow-hk-sync", "step_id": "pairing", "errors": {},
    }
    new_entry = {
        "entry_id": base.NEW_ENTRY_ID,
        "domain": "homekit",
        "title": "HASS Bridge Y6:21065",
        "source": "user",
        "modified_at": _iso(200.0),
        "data": {
            "name": "HASS Bridge Y6",
            "port": 21065,
            "filter": {"include_domains": ["cover"]},
        },
        "options": {},
    }
    created = {"runtime": False}
    state = {"reads": 0}
    original_read = agent._read_config_entries

    def delayed_read():
        state["reads"] += 1
        # 建桥前 1 次 + 建桥后第一次看到空磁盘 + 第二次才写盘追上。
        if created["runtime"] and state["reads"] >= 3:
            _write_entries(config, [new_entry])
        return original_read()

    def flow_result():
        created["runtime"] = True
        ha.runtime_entries.append({
            "entry_id": base.NEW_ENTRY_ID,
            "domain": "homekit",
            "title": new_entry["title"],
            "state": "loaded",
            "source": "user",
            "modified_at": 200.0,
        })
        return {
            "type": "create_entry",
            "title": new_entry["title"],
            "result": {"entry_id": base.NEW_ENTRY_ID, "title": new_entry["title"]},
        }

    ha.flow_result = flow_result
    monkeypatch.setattr(agent, "_read_config_entries", delayed_read)
    monkeypatch.setattr(agent_mod.time, "sleep", lambda _s: None)
    agent._notifications = lambda: [base._notification(base.NEW_ENTRY_ID)]
    agent._fetch_qr_data_url = lambda _path: "data:image/svg+xml;base64,BBBB"
    result = agent.create_bridge("flow-hk-sync", ["cover"])
    assert result["ok"] is True
    assert result["entry"]["filter_synced"] is True
    assert result["entry"]["include_domains"] == ["cover"]
    assert result["entry"]["covers_included"] is True
    assert result["pairing"]["pin"] == "123-45-678"


def test_exclude_entities_removes_false_positive_cover_included(tmp_path):
    entry = base._existing_entry()
    entry["data"]["filter"] = {
        "include_domains": ["cover"],
        "exclude_entities": [base.COVER_ID],
    }
    agent, ha, _config = base.build_env(tmp_path, entries=[entry])
    ha.runtime_entries = [_runtime()]
    agent._notifications = lambda: []
    result = agent.status()["entries"][0]
    assert result["effective_domains"] == ["cover"]
    assert result["exclude_entities"] == [base.COVER_ID]
    assert result["covers_included"] is False


def test_include_domains_take_priority_over_exclude_domains_like_ha(tmp_path):
    """HA EntityFilter case 4a：有 include_domains 时 exclude_domains 不压制 include。"""
    entry = base._existing_entry()
    entry["data"]["filter"] = {
        "include_domains": ["cover", "light"],
        "exclude_domains": ["cover"],
    }
    agent, ha, _config = base.build_env(tmp_path, entries=[entry])
    ha.runtime_entries = [_runtime()]
    agent._notifications = lambda: []
    result = agent.status()["entries"][0]
    assert result["effective_domains"] == ["cover", "light"]
    assert result["exclude_domains"] == ["cover"]
    assert result["covers_included"] is True
    assert result["openers_included"] is True


def test_noop_options_save_returns_immediately_instead_of_waiting_timeout(
    tmp_path, monkeypatch
):
    entry = base._existing_entry()
    agent, ha, _config = base.build_env(tmp_path, entries=[entry])
    ha.runtime_entries = [_runtime(modified_at=100.0)]
    monkeypatch.setattr(agent_mod.time, "sleep", lambda _s: None)
    started = time.monotonic()
    assert agent._wait_for_entry_reload(base.ENTRY_ID, 100.0, timeout=5.0) is True
    assert time.monotonic() - started < 0.5


def test_haclient_keeps_http_status_for_flow_expiry_mapping(monkeypatch):
    def fake_urlopen(_req, timeout=None):
        raise urllib.error.HTTPError(
            "http://ha.local/api/config/config_entries/options/flow/x",
            404,
            "Not Found",
            {},
            io.BytesIO(b'{"message":"Invalid flow specified"}'),
        )

    monkeypatch.setattr(agent_mod.urlrequest, "urlopen", fake_urlopen)
    client = agent_mod.HAClient("http://ha.local/api", "token")
    with pytest.raises(agent_mod.AgentError) as excinfo:
        client.request("POST", "/config/config_entries/options/flow/x", {})
    assert excinfo.value.code == "ha_api_error"
    assert excinfo.value.http_status == 404


def test_expired_options_flow_gets_dedicated_error_code(tmp_path):
    entry = base._existing_entry()
    agent, ha, _config = base.build_env(tmp_path, entries=[entry])
    ha.runtime_entries = [_runtime(modified_at=100.0)]
    original = ha.request

    def fake_request(method, path, payload=None, *, timeout=None):
        if method == "POST" and path == "/config/config_entries/options/flow/dead-flow":
            raise agent_mod.AgentError(
                "HA API POST ... 失败（HTTP 404）：Invalid flow specified",
                502,
                "ha_api_error",
                http_status=404,
            )
        return original(method, path, payload, timeout=timeout)

    ha.request = fake_request  # type: ignore[method-assign]
    with pytest.raises(agent_mod.AgentError) as excinfo:
        agent.advance_options(base.ENTRY_ID, "dead-flow", "include", {"entities": []})
    assert excinfo.value.status == 409
    assert excinfo.value.code == "options_flow_expired"
    assert "重新打开" in excinfo.value.message


def test_validation_error_keeps_flow_retryable(tmp_path):
    entry = base._existing_entry()
    agent, ha, _config = base.build_env(tmp_path, entries=[entry])
    ha.runtime_entries = [_runtime(modified_at=100.0)]
    original = ha.request

    def fake_request(method, path, payload=None, *, timeout=None):
        if method == "POST" and path == "/config/config_entries/options/flow/live-flow":
            return {"type": "form", "step_id": "include", "errors": {"entities": "bad"}}
        return original(method, path, payload, timeout=timeout)

    ha.request = fake_request  # type: ignore[method-assign]
    with pytest.raises(agent_mod.AgentError) as excinfo:
        agent.advance_options(base.ENTRY_ID, "live-flow", "include", {"entities": []})
    assert excinfo.value.status == 400
    assert excinfo.value.code == "options_flow_invalid"
