# -*- coding: utf-8 -*-
"""v2.7.3：Apple Home 页签审计缺陷的回归测试。

覆盖：options selector 归一化与前端 typed 提交、二维码直连优先/回退/SVG 识别、
按 entry reload、改名显示名、通知读取失败 502、YAML 条目只读、effective_domains。

后端全部用临时目录 + FakeHA；二维码网络用假的 urlopen；前端用 Node 真跑
apple-home.js 里抽出的函数，不访问真实 HA，也不使用真实 token / secret。
"""
from __future__ import annotations

import base64
import json
import os
import re
import shutil
import subprocess
import tempfile
import urllib.error as urlerror
from pathlib import Path

import pytest

import apple_home_agent as agent_mod
import test_apple_home_agent as base

ROOT = Path(__file__).resolve().parents[1]
JS = (ROOT / "www" / "js" / "apple-home.js").read_text(encoding="utf-8")
CSS = (ROOT / "www" / "css" / "apple-home.css").read_text(encoding="utf-8")


class _FakeHTTPResponse:
    """urlopen 的最小响应替身，只提供二维码抓取用到的 read/headers/context。"""

    def __init__(self, body: bytes, content_type: str | None = "image/svg+xml") -> None:
        self._body = body
        self.headers = {}
        if content_type is not None:
            self.headers["Content-Type"] = content_type

    def read(self, size: int = -1) -> bytes:
        return self._body if size < 0 else self._body[:size]

    def __enter__(self) -> "_FakeHTTPResponse":
        return self

    def __exit__(self, *args: object) -> bool:
        return False


# ---------------------------------------------------------------------------
# 1. options flow：真实 HA 2026.12.x selector 形状
# ---------------------------------------------------------------------------


def test_normalise_options_supports_selector_select_boolean_number_text():
    fields = agent_mod._normalise_options(
        [
            {
                "selector": {"select": {"options": ["automatic", "thermostat", "heater_cooler"]}},
                "name": "climate_type",
                "required": True,
                "default": "thermostat",
            },
            {
                "selector": {"boolean": {}},
                "name": "camera_copy",
                "optional": True,
                "default": True,
            },
            {
                "selector": {"number": {"min": 1, "max": 10, "step": 1, "mode": "box"}},
                "name": "camera_count",
                "required": True,
                "default": 3,
            },
            {
                "selector": {"text": {"multiline": True}},
                "name": "prefix",
                "optional": True,
                "default": "客厅",
            },
            {
                "selector": {
                    "select": {
                        "options": [{"value": "a", "label": "A"}, "b"],
                        "multiple": True,
                    }
                },
                "name": "targets",
                "optional": True,
                "default": ["a"],
            },
        ]
    )
    assert [field["name"] for field in fields] == [
        "climate_type", "camera_copy", "camera_count", "prefix", "targets",
    ]
    by_name = {field["name"]: field for field in fields}

    climate = by_name["climate_type"]
    assert climate["type"] == "select"
    assert climate["options"] == [
        {"value": "automatic", "label": "automatic"},
        {"value": "thermostat", "label": "thermostat"},
        {"value": "heater_cooler", "label": "heater_cooler"},
    ]
    assert climate["default"] == "thermostat"
    assert climate["required"] is True

    copy = by_name["camera_copy"]
    assert copy["type"] == "boolean" and copy["default"] is True
    assert copy["optional"] is True

    count = by_name["camera_count"]
    assert count["type"] == "number" and count["default"] == 3
    assert count["required"] is True
    assert count["min"] == 1 and count["max"] == 10 and count["step"] == 1

    prefix = by_name["prefix"]
    assert prefix["type"] == "text" and prefix["default"] == "客厅"
    assert prefix["optional"] is True and prefix["multiline"] is True

    targets = by_name["targets"]
    assert targets["type"] == "multi_select" and targets["default"] == ["a"]
    assert targets["options"] == [
        {"value": "a", "label": "A"},
        {"value": "b", "label": "b"},
    ]


def test_normalise_options_keeps_legacy_shapes_and_ignores_unknown_selector():
    legacy = agent_mod._normalise_options(
        [
            {
                "type": "select", "name": "mode", "required": True, "default": "bridge",
                "options": [["bridge", "Bridge"], ["accessory", "Accessory"]],
            },
            {
                "type": "multi_select", "name": "domains", "default": ["cover"],
                "options": {"cover": "Cover"},
            },
            {"type": "string", "name": "s", "default": ""},
            {"type": "text", "name": "t", "default": "x", "optional": True},
            {
                "selector": {"entity": {"multiple": True, "include_entities": ["cover.a"]}},
                "name": "entities", "optional": True, "default": ["cover.a"],
            },
        ]
    )
    assert [field["type"] for field in legacy] == [
        "select", "multi_select", "string", "text", "entity",
    ]
    assert legacy[0]["options"] == [
        {"value": "bridge", "label": "Bridge"},
        {"value": "accessory", "label": "Accessory"},
    ]
    assert legacy[1]["options"][0]["label"].startswith("开窗器")
    assert legacy[2]["default"] == ""
    assert legacy[4]["multiple"] is True
    assert legacy[4]["options"] == [{"value": "cover.a", "label": "cover.a"}]

    assert agent_mod._normalise_options(
        [{"selector": {"color_rgb": {}}, "name": "colour", "required": True}]
    ) == []


def test_options_flow_climate_step_returns_real_selector_select_fields(tmp_path):
    agent, ha, _config = base.build_env(tmp_path, entries=[base._existing_entry()])
    ha.runtime_entries = [
        {
            "entry_id": base.ENTRY_ID, "domain": "homekit",
            "title": "HASS Bridge:21064", "state": "loaded", "source": "user",
        }
    ]
    original = ha.request
    advance_payloads: list[dict] = []
    climate_labels = [
        "Living Room (climate.living_room) [Thermostat]",
        "Office (climate.office) [Heater Cooler]",
    ]
    climate_schema = [
        {
            "selector": {
                "select": {
                    "options": ["automatic", "thermostat", "heater_cooler"],
                    "translation_key": "climate_accessory_type",
                }
            },
            "name": label,
            "required": True,
            "default": "automatic",
        }
        for label in climate_labels
    ]

    def fake_request(method, path, payload=None, *, timeout=None):
        if method == "POST" and path == "/config/config_entries/options/flow":
            assert payload == {"handler": base.ENTRY_ID}
            return {
                "type": "form", "flow_id": "opt-climate", "step_id": "init", "errors": {},
                "data_schema": [
                    {
                        "type": "select", "name": "mode", "required": True, "default": "bridge",
                        "options": [["bridge", "bridge"], ["accessory", "accessory"]],
                    },
                    {
                        "type": "select", "name": "include_exclude_mode", "required": True,
                        "default": "include",
                        "options": [["exclude", "exclude"], ["include", "include"]],
                    },
                    {
                        "type": "multi_select", "name": "domains", "required": True,
                        "default": ["climate"], "options": {"climate": "Climate"},
                    },
                ],
            }
        if method == "POST" and path == "/config/config_entries/options/flow/opt-climate":
            advance_payloads.append(payload)
            if payload and any(label in payload for label in climate_labels):
                return {"type": "create_entry", "title": ""}
            if payload and payload.get("entities") == [
                "climate.living_room", "climate.office",
            ]:
                return {
                    "type": "form", "flow_id": "opt-climate", "step_id": "climate",
                    "errors": {}, "data_schema": climate_schema,
                }
            if "entities" not in (payload or {}):
                return {
                    "type": "form", "flow_id": "opt-climate", "step_id": "include",
                    "errors": {},
                    "data_schema": [
                        {
                            "selector": {
                                "entity": {
                                    "multiple": True,
                                    "include_entities": [
                                        "climate.living_room", "climate.office",
                                    ],
                                }
                            },
                            "name": "entities", "required": False, "optional": True,
                            "default": [],
                        }
                    ],
                }
        return original(method, path, payload, timeout=timeout)

    ha.request = fake_request  # type: ignore[method-assign]
    started = agent.start_options(base.ENTRY_ID)
    assert started["step_id"] == "init"

    included = agent.advance_options(
        base.ENTRY_ID,
        "opt-climate",
        "init",
        {"mode": "bridge", "include_exclude_mode": "include", "domains": ["climate"]},
    )
    assert included["step_id"] == "include"

    climate = agent.advance_options(
        base.ENTRY_ID,
        "opt-climate",
        "include",
        {"entities": ["climate.living_room", "climate.office"]},
    )
    assert climate["step_id"] == "climate"
    assert [field["name"] for field in climate["fields"]] == climate_labels
    for field in climate["fields"]:
        assert field["type"] == "select"
        assert field["required"] is True
        assert field["default"] == "automatic"
        assert [opt["value"] for opt in field["options"]] == [
            "automatic", "thermostat", "heater_cooler",
        ]

    values = {field["name"]: "thermostat" for field in climate["fields"]}
    done = agent.advance_options(base.ENTRY_ID, "opt-climate", "climate", values)
    assert done["done"] is True
    assert advance_payloads[-1] == values


# ---------------------------------------------------------------------------
# 2. 配对二维码：直连优先、SVG 识别、脱敏诊断
# ---------------------------------------------------------------------------


def test_qr_from_supervisor_base_prefers_direct_ha_without_auth(tmp_path, monkeypatch):
    agent, ha, _config = base.build_env(tmp_path)
    ha.base_url = "http://supervisor/core/api"
    ha.token = "supervisor-token"
    seen: list[tuple[str, str | None]] = []

    def fake_urlopen(req, timeout=None):
        url = req.full_url
        seen.append((url, req.get_header("Authorization")))
        if url.startswith("http://127.0.0.1:8123"):
            raise urlerror.URLError("connection refused")
        if url.startswith("http://homeassistant:8123"):
            # 非标准 Content-Type + 明显 SVG 响应体也必须被接受。
            return _FakeHTTPResponse(
                b'<?xml version="1.0"?><svg xmlns="http://www.w3.org/2000/svg"><rect/></svg>',
                "text/plain",
            )
        raise AssertionError("直连成功时不应回退到 Supervisor 代理")

    monkeypatch.setattr(agent_mod.urlrequest, "urlopen", fake_urlopen)
    data_url = agent._fetch_qr_data_url("/api/homekit/pairingqr?hk-entry-old-secret123")
    assert data_url is not None
    assert data_url.startswith("data:image/svg+xml;base64,")
    assert base64.b64decode(data_url.split(",", 1)[1]).startswith(b"<?xml")
    assert len(seen) == 2
    assert seen[0][0].startswith("http://127.0.0.1:8123/api/homekit/pairingqr?")
    assert seen[1][0].startswith("http://homeassistant:8123/api/homekit/pairingqr?")
    assert seen[0][1] is None and seen[1][1] is None
    assert agent._last_qr_error is None


def test_qr_falls_back_to_supervisor_proxy_with_token(tmp_path, monkeypatch):
    agent, ha, _config = base.build_env(tmp_path)
    ha.base_url = "http://supervisor/core/api"
    ha.token = "supervisor-token"
    seen: list[tuple[str, str | None]] = []

    def fake_urlopen(req, timeout=None):
        url = req.full_url
        seen.append((url, req.get_header("Authorization")))
        if url.startswith("http://127.0.0.1:8123"):
            raise urlerror.HTTPError(url, 502, "Bad Gateway", {}, None)
        if url.startswith("http://homeassistant:8123"):
            raise urlerror.URLError("connection refused")
        if url.startswith("http://supervisor/core/api/homekit/pairingqr?"):
            return _FakeHTTPResponse(b"<svg></svg>", "image/svg+xml")
        raise AssertionError("unexpected QR URL")

    monkeypatch.setattr(agent_mod.urlrequest, "urlopen", fake_urlopen)
    data_url = agent._fetch_qr_data_url("/api/homekit/pairingqr?hk-entry-old-secret123")
    assert data_url is not None and data_url.startswith("data:image/svg+xml;base64,")
    assert [url for url, _auth in seen] == [
        "http://127.0.0.1:8123/api/homekit/pairingqr?hk-entry-old-secret123",
        "http://homeassistant:8123/api/homekit/pairingqr?hk-entry-old-secret123",
        "http://supervisor/core/api/homekit/pairingqr?hk-entry-old-secret123",
    ]
    assert seen[0][1] is None and seen[1][1] is None
    assert seen[2][1] == "Bearer supervisor-token"


def test_qr_non_supervisor_base_uses_root_with_auth_and_accepts_missing_content_type(
    tmp_path, monkeypatch
):
    agent, ha, _config = base.build_env(tmp_path)
    assert ha.base_url == "http://ha.local/api"
    assert ha.token == "test-token"
    seen: list[tuple[str, str | None]] = []

    def fake_urlopen(req, timeout=None):
        seen.append((req.full_url, req.get_header("Authorization")))
        return _FakeHTTPResponse(b"\n  <svg viewBox='0 0 1 1'></svg>", None)

    monkeypatch.setattr(agent_mod.urlrequest, "urlopen", fake_urlopen)
    data_url = agent._fetch_qr_data_url("/api/homekit/pairingqr?hk-entry-old-secret123")
    assert data_url is not None and data_url.startswith("data:image/svg+xml;base64,")
    assert seen == [
        (
            "http://ha.local/api/homekit/pairingqr?hk-entry-old-secret123",
            "Bearer test-token",
        )
    ]


def test_qr_all_candidates_fail_returns_none_and_sanitized_diagnostic(tmp_path, monkeypatch):
    agent, ha, _config = base.build_env(tmp_path)
    ha.base_url = "http://supervisor/core/api"
    ha.token = "supervisor-token"
    seen: list[str] = []

    def fake_urlopen(req, timeout=None):
        url = req.full_url
        seen.append(url)
        if url.startswith("http://127.0.0.1:8123"):
            raise urlerror.HTTPError(url, 401, "Unauthorized", {}, None)
        raise urlerror.HTTPError(url, 502, "Bad Gateway", {}, None)

    monkeypatch.setattr(agent_mod.urlrequest, "urlopen", fake_urlopen)
    agent._notifications = lambda: [base._notification(base.ENTRY_ID)]
    payload = agent._pairing_payload(base.ENTRY_ID)
    assert payload is not None
    assert payload["pin"] == "123-45-678"
    assert payload["qr_data_url"] is None
    assert payload["qr_available"] is False
    # 后端直连/代理都失败时，回传同源二维码路径给已登录 HA 的浏览器直接取原图。
    assert payload["qr_path"] == f"/api/homekit/pairingqr?{base.ENTRY_ID}-secret123"
    error = payload.get("qr_error", "")
    assert "HTTP 401" in error and "HTTP 502" in error
    for forbidden in ("secret123", "pairingqr", "supervisor-token", "test-token"):
        assert forbidden not in error
    assert len(seen) == 3
    assert agent._last_qr_error == error


# ---------------------------------------------------------------------------
# 3. 重发配对通知：按 entry reload，不再调用 homekit.reload 空操作
# ---------------------------------------------------------------------------


def test_refresh_pairing_reload_calls_target_config_entry_endpoint(tmp_path):
    agent, ha, _config = base.build_env(tmp_path, entries=[base._existing_entry()])
    ha.runtime_entries = [
        {
            "entry_id": base.ENTRY_ID, "domain": "homekit",
            "title": "HASS Bridge:21064", "state": "loaded", "source": "user",
        }
    ]
    reload_calls: list[tuple[str, str, object]] = []
    original = ha.request

    def fake_request(method, path, payload=None, *, timeout=None):
        if method == "POST" and path.endswith("/reload"):
            reload_calls.append((method, path, payload))
            return {}
        return original(method, path, payload, timeout=timeout)

    ha.request = fake_request  # type: ignore[method-assign]
    agent._notifications = lambda: [base._notification(base.ENTRY_ID)]
    agent._fetch_qr_data_url = lambda path: "data:image/svg+xml;base64,AAAA"

    result = agent.refresh_pairing(base.ENTRY_ID, True)
    assert result["ok"] is True and result["reloaded"] is True
    assert result["pairing"]["pin"] == "123-45-678"
    assert reload_calls == [
        ("POST", f"/config/config_entries/entry/{base.ENTRY_ID}/reload", {})
    ]
    assert all(
        "/services/homekit/reload" not in path for _method, path, _payload in ha.calls
    )


# ---------------------------------------------------------------------------
# 4. 改名后的展示名
# ---------------------------------------------------------------------------


def test_rename_updates_status_display_name_and_keeps_hap_name(tmp_path, monkeypatch):
    agent, ha, config = base.build_env(tmp_path, entries=[base._existing_entry()])
    ha.runtime_entries = [
        {
            "entry_id": base.ENTRY_ID, "domain": "homekit",
            "title": "HASS Bridge:21064", "state": "loaded", "source": "user",
        }
    ]

    def fake_ws(base_url, token, command, timeout=10):
        if command["type"] == "persistent_notification/get":
            return []
        assert command["type"] == "config_entries/update"
        entry_path = config / ".storage" / "core.config_entries"
        data = json.loads(entry_path.read_text(encoding="utf-8"))
        data["data"]["entries"][0]["title"] = command["title"]
        entry_path.write_text(json.dumps(data), encoding="utf-8")
        ha.runtime_entries[0]["title"] = command["title"]
        return {"require_restart": False}

    monkeypatch.setattr(agent_mod, "ws_command", fake_ws)

    before = agent.status()["entries"][0]
    assert before["title"] == "HASS Bridge:21064"
    assert before["name"] == "HASS Bridge"
    assert before["hap_name"] == "HASS Bridge"

    renamed = agent.rename_bridge(base.ENTRY_ID, "我的 Apple 桥")
    assert renamed["title"] == "我的 Apple 桥:21064"

    after = agent.status()["entries"][0]
    assert after["title"] == "我的 Apple 桥:21064"
    assert after["name"] == "我的 Apple 桥"
    # data.name 仍是 HAP 侧旧名，作为 hap_name 保留但不覆盖展示名。
    assert after["hap_name"] == "HASS Bridge"


# ---------------------------------------------------------------------------
# 5. 通知读取失败 vs 确实没有通知
# ---------------------------------------------------------------------------


def test_status_reports_pairing_error_and_refresh_returns_502_when_ws_fails(
    tmp_path, monkeypatch
):
    agent, ha, _config = base.build_env(tmp_path, entries=[base._existing_entry()])
    ha.runtime_entries = [
        {
            "entry_id": base.ENTRY_ID, "domain": "homekit",
            "title": "HASS Bridge:21064", "state": "loaded", "source": "user",
        }
    ]

    def boom(*args, **kwargs):
        raise ConnectionError("websocket upgrade failed")

    monkeypatch.setattr(agent_mod, "ws_command", boom)

    status = agent.status()
    entry = status["entries"][0]
    assert entry["pairing"] is None
    assert entry["pairing_error"]
    assert "配对通知" in entry["pairing_error"]
    for forbidden in ("test-token", "pairingqr", "secret123"):
        assert forbidden not in entry["pairing_error"]

    with pytest.raises(agent_mod.AgentError) as excinfo:
        agent.refresh_pairing(base.ENTRY_ID, False)
    assert excinfo.value.status == 502
    assert excinfo.value.code == "pairing_notifications_unavailable"
    assert "配对通知" in excinfo.value.message


def test_status_empty_notification_list_is_not_reported_as_read_error(tmp_path):
    agent, ha, _config = base.build_env(tmp_path, entries=[base._existing_entry()])
    ha.runtime_entries = [
        {
            "entry_id": base.ENTRY_ID, "domain": "homekit",
            "title": "HASS Bridge:21064", "state": "loaded", "source": "user",
        }
    ]
    agent._notifications = lambda: []
    entry = agent.status()["entries"][0]
    assert entry["pairing"] is None
    assert entry["pairing_error"] is None


# ---------------------------------------------------------------------------
# 6. YAML 管理的桥只读
# ---------------------------------------------------------------------------


def test_yaml_managed_bridge_rejects_rename_unpair_delete(tmp_path, monkeypatch):
    yaml_entry = base._existing_entry()
    yaml_entry.update(
        {
            "entry_id": "hk-yaml-entry",
            "title": "YAML Bridge:21066",
            "source": "import",
        }
    )
    yaml_entry["data"] = {
        "name": "YAML Bridge",
        "port": 21066,
        "filter": {"include_domains": ["cover"]},
    }
    agent, ha, _config = base.build_env(tmp_path, entries=[yaml_entry])
    ha.runtime_entries = [
        {
            "entry_id": "hk-yaml-entry", "domain": "homekit",
            "title": "YAML Bridge:21066", "state": "loaded", "source": "import",
        }
    ]
    agent._notifications = lambda: []
    entry = agent.status()["entries"][0]
    assert entry["source"] == "import"
    assert entry["yaml_managed"] is True

    def fail_ws(*args, **kwargs):
        raise AssertionError("YAML 条目的改名不应调用 WS")

    monkeypatch.setattr(agent_mod, "ws_command", fail_ws)
    calls_before = len(ha.calls)
    for action in (
        lambda: agent.rename_bridge("hk-yaml-entry", "新名字"),
        lambda: agent.unpair_bridge("hk-yaml-entry"),
        lambda: agent.delete_bridge("hk-yaml-entry"),
    ):
        with pytest.raises(agent_mod.AgentError) as excinfo:
            action()
        assert excinfo.value.status == 409
        assert excinfo.value.code == "yaml_managed"
        assert "YAML" in excinfo.value.message
    mutating = [
        call for call in ha.calls[calls_before:] if call[0] in ("POST", "DELETE")
    ]
    assert mutating == []


def test_user_bridge_is_not_yaml_managed_and_stays_mutable(tmp_path):
    agent, ha, _config = base.build_env(tmp_path, entries=[base._existing_entry()])
    ha.runtime_entries = [
        {
            "entry_id": base.ENTRY_ID, "domain": "homekit",
            "title": "HASS Bridge:21064", "state": "loaded", "source": "user",
        }
    ]
    agent._notifications = lambda: []
    entry = agent.status()["entries"][0]
    assert entry["source"] == "user"
    assert entry["yaml_managed"] is False
    # 守卫本身只是 no-op；真正的改名/解配/删除链路由既有测试覆盖。
    assert agent._require_not_yaml_managed(entry) is None


# ---------------------------------------------------------------------------
# 7. effective_domains：按实体 include 时同步域不再误报
# ---------------------------------------------------------------------------


def test_effective_domains_include_entity_domains_without_changing_raw_fields(tmp_path):
    entry = base._existing_entry()
    entry["data"]["filter"] = {
        "include_domains": [],
        "include_entities": ["cover.living_room"],
    }
    agent, ha, config = base.build_env(tmp_path, entries=[entry])
    ha.runtime_entries = [
        {
            "entry_id": base.ENTRY_ID, "domain": "homekit",
            "title": "HASS Bridge:21064", "state": "loaded", "source": "user",
        }
    ]
    agent._notifications = lambda: []

    item = agent.status()["entries"][0]
    assert item["include_domains"] == []
    assert item["include_entities"] == ["cover.living_room"]
    assert item["effective_domains"] == ["cover"]
    assert item["covers_included"] is True

    entry["data"]["filter"] = {
        "include_domains": ["light", "cover"],
        "include_entities": ["cover.a", "switch.b"],
    }
    (config / ".storage" / "core.config_entries").write_text(
        json.dumps({"version": 1, "data": {"entries": [entry]}}), encoding="utf-8"
    )
    item = agent.status()["entries"][0]
    assert item["include_domains"] == ["light", "cover"]
    assert item["effective_domains"] == ["cover", "light", "switch"]
    assert item["covers_included"] is True

    entry["data"]["filter"] = {
        "include_domains": [],
        "include_entities": ["light.kitchen"],
    }
    (config / ".storage" / "core.config_entries").write_text(
        json.dumps({"version": 1, "data": {"entries": [entry]}}), encoding="utf-8"
    )
    item = agent.status()["entries"][0]
    assert item["effective_domains"] == ["light"]
    assert item["covers_included"] is False


# ---------------------------------------------------------------------------
# 前端：从 apple-home.js 抽函数用 Node 真跑
# ---------------------------------------------------------------------------


def _body(name: str) -> str:
    hits = [
        match.start()
        for match in re.finditer(
            r"(?:async\s+)?function\s+" + re.escape(name) + r"\s*\(", JS
        )
    ]
    assert len(hits) == 1, "函数 %s 出现 %d 次（应为 1）" % (name, len(hits))
    start = hits[0]
    open_brace = JS.index("{", start)
    depth = 0
    for index in range(open_brace, len(JS)):
        if JS[index] == "{":
            depth += 1
        elif JS[index] == "}":
            depth -= 1
            if depth == 0:
                return JS[start:index + 1]
    raise AssertionError("函数 %s 花括号不配平" % name)


def _js_lib(*names: str) -> str:
    return "\n".join(_body(name) for name in names) + "\n"


def _node() -> str:
    for cand in (
        os.environ.get("NODE_BIN"), shutil.which("node"), shutil.which("node.exe"),
    ):
        if cand:
            return cand
    raise AssertionError("node 不可用")


def _run_node(script: str, label: str = "apple-home") -> str:
    node = _node()
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "apple_home_fixes.js"
        path.write_text(script, encoding="utf-8")
        result = subprocess.run(
            [node, str(path)],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
        )
    assert result.returncode == 0, "%s node 失败：\n%s\n%s" % (
        label, result.stdout, result.stderr,
    )
    assert "OK" in result.stdout, "%s 未走到通过标记：\n%s%s" % (
        label, result.stdout, result.stderr,
    )
    return result.stdout


def test_js_option_fields_render_and_submit_select_boolean_number_text():
    script = (
        "var S = { optionValues: {}, optionFields: [], openers: { items: [] },"
        " selectedDomains: new Set(), renameValue: '' };\n"
        + _js_lib(
            "esc", "optionDefaults", "optionFieldLabel", "optionLabel", "entityLabel",
            "entityDomainOf", "entityDomainTypeText", "entityDomainPrefix",
            "entityDomainIconSvg", "entityPrimaryName", "entitySecondaryText", "entityPickerHtml",
            "optionFieldRenderable", "optionFieldsRenderable", "optionFieldHtml",
            "collectOptionValues", "onModalChange",
        )
        + """
var bad = [];
function want(cond, msg) { if (!cond) bad.push(msg); }

var fields = [
  { name: 'mode', type: 'select', required: true, default: 'accessory',
    options: [{ value: 'bridge', label: '桥' }, { value: 'accessory', label: '单配件' }] },
  { name: 'domains', type: 'multi_select', default: ['cover'],
    options: [{ value: 'cover', label: 'Cover' }, { value: 'light', label: 'Light' }] },
  { name: 'entities', type: 'entity', multiple: true, default: ['cover.a'],
    options: [{ value: 'cover.a', label: 'cover.a' }, { value: 'cover.b', label: 'cover.b' }] },
  { name: 'single', type: 'entity', multiple: false, default: 'cover.b',
    options: [{ value: 'cover.a', label: 'cover.a' }, { value: 'cover.b', label: 'cover.b' }] },
  { name: 'enable', type: 'boolean', default: true },
  { name: 'disabled_flag', type: 'boolean', default: false },
  { name: 'count', type: 'number', default: 5, min: 1, max: 10, step: 1, required: true },
  { name: 'ratio', type: 'number', default: 1.5 },
  { name: 'note', type: 'text', default: 'hello', multiline: true },
  { name: 'simple_text', type: 'text', default: 'abc', input_type: 'email' },
  { name: 'legacy_string', type: 'string', default: 'x' },
  { name: 'optional_count', type: 'number' }
];

S.optionFields = fields;
S.optionValues = optionDefaults(fields);
want(S.optionValues.mode === 'accessory', 'select 默认值丢失');
want(JSON.stringify(S.optionValues.domains) === '["cover"]', 'multi_select 默认值丢失');
want(JSON.stringify(S.optionValues.entities) === '["cover.a"]', '多选 entity 默认值丢失');
want(S.optionValues.single === 'cover.b', '单选 entity 默认值丢失');
want(S.optionValues.enable === true && S.optionValues.disabled_flag === false, 'boolean 默认值不是布尔');
want(S.optionValues.count === 5 && S.optionValues.ratio === 1.5, 'number 默认值不是数字');
want(S.optionValues.note === 'hello' && S.optionValues.legacy_string === 'x', 'text 默认值丢失');
want(S.optionValues.optional_count === '', '空 number 默认值应为空串');
var fallbackDefaults = optionDefaults([
  { name: 'm', type: 'select', options: [{ value: 'a' }, { value: 'b' }] }
]);
want(fallbackDefaults.m === 'a', 'select 无默认值时应回退第一个选项，避免界面显示与实际提交不一致');
var fallbackEntity = optionDefaults([
  { name: 'e', type: 'entity', options: [{ value: 'cover.a' }] }
]);
want(fallbackEntity.e === '', 'entity 无默认值时应保持未选择，不能自动替用户选第一个');

var htmlMode = optionFieldHtml(fields[0]);
want(htmlMode.indexOf('<select') >= 0 && htmlMode.indexOf('value="accessory" selected') >= 0,
     'select 未渲染为下拉并选中默认项');
want(optionFieldHtml(fields[1]).indexOf('type="checkbox"') >= 0, 'multi_select 未渲染为复选框');
var htmlEntities = optionFieldHtml(fields[2]);
want(htmlEntities.indexOf('apple-entity-card') >= 0
     && htmlEntities.indexOf('apple-entity-remove') >= 0,
     '多选 entity 未渲染为已选卡片 + 移除按钮');
want(htmlEntities.indexOf('cover · 开窗器 / 窗帘') >= 0, '实体卡片没有显示 cover 类型徽标');
want(htmlEntities.indexOf('apple-entity-add') >= 0 && htmlEntities.indexOf('cover.b') >= 0,
     '多选 entity 没有提供添加下拉');
want(optionFieldHtml(fields[3]).indexOf('<select') >= 0, '单选 entity 未渲染为下拉');
var htmlBool = optionFieldHtml(fields[4]);
want(htmlBool.indexOf('type="checkbox"') >= 0 && htmlBool.indexOf('checked') >= 0,
     'boolean 未渲染为已勾选复选框');
var htmlCount = optionFieldHtml(fields[6]);
want(htmlCount.indexOf('type="number"') >= 0 && htmlCount.indexOf('value="5"') >= 0
     && htmlCount.indexOf('min="1"') >= 0 && htmlCount.indexOf('max="10"') >= 0,
     'number 未渲染为带范围的数字输入');
var htmlNote = optionFieldHtml(fields[8]);
want(htmlNote.indexOf('<textarea') >= 0 && htmlNote.indexOf('hello') >= 0,
     'multiline text 未渲染为 textarea');
want(optionFieldHtml(fields[9]).indexOf('type="email"') >= 0, 'text 的 input_type 未生效');

function optionChange(fieldName, props) {
  return { target: {
    getAttribute: function (key) {
      if (key === 'data-apple-change') return 'option';
      if (key === 'data-field-name') return fieldName;
      return null;
    },
    checked: !!props.checked, value: props.value
  } };
}
onModalChange(optionChange('enable', { checked: false, value: 'on' }));
want(S.optionValues.enable === false, 'boolean change 未写入 false');
onModalChange(optionChange('disabled_flag', { checked: true, value: 'on' }));
want(S.optionValues.disabled_flag === true, 'boolean change 未写入 true');
onModalChange(optionChange('count', { value: '7' }));
want(S.optionValues.count === 7, 'number change 未转成数字');
onModalChange(optionChange('ratio', { value: '' }));
want(S.optionValues.ratio === '', 'number 清空未置空');
onModalChange(optionChange('note', { value: 'byebye' }));
want(S.optionValues.note === 'byebye', 'text change 未写入');
onModalChange(optionChange('mode', { value: 'bridge' }));
want(S.optionValues.mode === 'bridge', 'select change 未写入');

var collected = collectOptionValues(optionFieldsRenderable(S.optionFields), S.optionValues);
want(collected.ok === true, 'collect 不应失败: ' + (collected && collected.error));
var out = collected.values || {};
want(out.mode === 'bridge', 'select 提交值错误');
want(JSON.stringify(out.domains) === '["cover"]', 'multi_select 提交值错误');
want(JSON.stringify(out.entities) === '["cover.a"]', 'entity 多选提交值错误');
want(out.single === 'cover.b', 'entity 单选提交值错误');
want(out.enable === false && out.disabled_flag === true, 'boolean 提交值不是 bool');
want(out.count === 7 && typeof out.count === 'number', 'number 提交值不是 number');
want(out.ratio === undefined && out.optional_count === undefined, '可选空 number 不应提交');
want(out.note === 'byebye' && out.legacy_string === 'x' && out.simple_text === 'abc', 'text 提交值错误');

var requiredResult = collectOptionValues(
  [{ name: 'must_count', type: 'number', required: true }], { must_count: '' }
);
want(requiredResult.ok === false && /must_count/.test(requiredResult.error || ''),
     '必填空 number 未阻止提交');

if (bad.length) { console.log('v2.7.3 options 不符: ' + bad.join(' / ')); process.exit(1); }
console.log('OK');
"""
    )
    _run_node(script, "options-types")


def test_js_empty_options_step_matches_native_continue_with_empty_submit():
    script = (
        "var host = { hidden: true, innerHTML: '', querySelector: function () { return null; } };\n"
        "var document = { getElementById: function (id) {"
        " return id === 'apModalRoot' ? host : null; },"
        " body: { classList: { add: function () {}, remove: function () {} } } };\n"
        "var S = { modal: 'options', modalBusy: false, modalError: null,"
        " optionFlowId: 'opt-flow', optionStepId: 'climate', optionEntryId: 'hk-entry',"
        " optionFields: [], optionValues: {}, selectedDomains: new Set(),"
        " openers: { items: [] }, renameValue: '' };\n"
        "var requests = [];\n"
        "function request(path, options) {"
        " requests.push({ path: path, body: options && options.body });"
        " return Promise.resolve({ done: true }); }\n"
        "function render() {}\n"
        "function hydratePairingQr() {}\n"
        "function toast() {}\n"
        "async function refresh() {}\n"
        + _js_lib(
            "esc", "optionDefaults", "optionFieldLabel", "optionLabel", "entityLabel",
            "entityDomainOf", "entityDomainTypeText", "entityDomainPrefix",
            "entityDomainIconSvg", "entityPrimaryName", "entitySecondaryText", "entityPickerHtml",
            "optionFieldRenderable", "optionFieldsRenderable", "optionFieldHtml",
            "collectOptionValues", "optionStepHint", "renderModal", "submitOptions",
            "entryById", "pairingSignature",
        )
        + """
var bad = [];
function want(cond, msg) { if (!cond) bad.push(msg); }

renderModal();
want(host.innerHTML.indexOf('没有需要填写的选项') >= 0, '空字段步骤没有按原生流程提示继续');
want(!/data-apple-action="submit-options"[^>]*disabled/.test(host.innerHTML),
     '空字段步骤仍禁用了继续按钮（HA 原生可用）');
want(host.innerHTML.indexOf('>继续</button>') >= 0, '空步骤按钮文案应为继续');

S.optionFields = [{ name: 'x', type: 'mystery', default: 'a' }];
renderModal();
want(host.innerHTML.indexOf('没有需要填写的选项') >= 0, '未知字段类型没有提示继续');

(async function () {
  S.modal = 'options'; S.modalBusy = false; S.modalError = null;
  S.optionFlowId = 'opt-flow'; S.optionStepId = 'climate'; S.optionFields = []; S.optionValues = {};
  await submitOptions();
  want(requests.length === 1, '空字段步骤没有提交：' + JSON.stringify(requests));
  want(JSON.stringify((requests[0].body || {}).values) === '{}',
       '空字段步骤应提交 {} 让 HA 原生流程继续');

  requests = [];
  S.modal = 'options'; S.modalBusy = false; S.modalError = null;
  S.optionFlowId = 'opt-flow'; S.optionStepId = 'bridged_device_triggers';
  S.optionFields = [{ name: 'devices', type: 'multi_select', optional: true,
                      options: [], default: [] }];
  S.optionValues = optionDefaults(S.optionFields);
  await submitOptions();
  want(requests.length === 1, '空选项字段步骤没有提交');
  want(JSON.stringify((requests[0].body || {}).values) === '{"devices":[]}',
       '无可选桥接设备时应提交 devices=[]，不能阻断原生下一步');

  S.modal = 'options'; S.modalBusy = false; S.modalError = null;
  S.optionFlowId = 'opt-flow'; S.optionStepId = 'climate';
  S.optionFields = [
    { name: 'type', type: 'select', required: true, default: 'automatic',
      options: [{ value: 'automatic', label: '自动' }, { value: 'thermostat', label: '温控' }] },
    { name: 'flag', type: 'boolean', default: true },
    { name: 'count', type: 'number', default: 3, required: true },
    { name: 'note', type: 'text', default: 'x' }
  ];
  S.optionValues = optionDefaults(S.optionFields);
  requests = [];
  await submitOptions();
  want(requests.length === 1, '有字段时未提交一次：' + requests.length);
  var body = (requests[0] && requests[0].body) || {};
  var values = body.values || {};
  want(requests[0].path === 'options/flow/advance', '提交路径错误');
  want(body.step_id === 'climate', 'step_id 提交错误');
  want(values.type === 'automatic', 'select 提交值错误');
  want(values.flag === true, 'boolean 提交值错误');
  want(values.count === 3 && typeof values.count === 'number', 'number 提交值错误');
  want(values.note === 'x', 'text 提交值错误');

  if (bad.length) { console.log('v2.7.3 空步骤/提交 不符: ' + bad.join(' / ')); process.exit(1); }
  console.log('OK');
})();
"""
    )
    _run_node(script, "options-empty-block")


def test_js_bridge_card_uses_effective_domains_pairing_error_and_yaml_state():
    script = (
        "var S = { status: { entries: [] }, busy: false, loading: false,"
        " openers: null, selectedDomains: new Set() };\n"
        + _js_lib("esc", "pairingBlockHtml", "bridgesCardHtml")
        + """
var bad = [];
function want(cond, msg) { if (!cond) bad.push(msg); }

var userEntry = {
  entry_id: 'hk-user', title: '我的 Apple 桥:21064', name: '我的 Apple 桥', port: 21064,
  state: 'loaded', include_domains: [], include_entities: ['cover.living_room'],
  exclude_entities: [], effective_domains: ['cover'], covers_included: true,
  homekit_mode: 'bridge', source: 'user', yaml_managed: false,
  pairing: null, pairing_error: null
};
S.status = { entries: [userEntry] };
var html = bridgesCardHtml();
want(html.indexOf('>cover</span>') >= 0, '功能卡“同步域”没有使用 effective_domains');
want(html.indexOf('未读取到') < 0, '按实体 include 时同步域仍显示未读取到');
want(html.indexOf('data-apple-action="rename"') >= 0, 'source=user 桥的改名按钮消失');
want(html.indexOf('data-apple-action="unpair"') >= 0, 'source=user 桥的解除配对按钮消失');
want(html.indexOf('data-apple-action="delete"') >= 0, 'source=user 桥的删除按钮消失');
want(html.indexOf('data-apple-action="edit-options"') >= 0, 'source=user 桥的编辑选项按钮消失');

var yamlEntry = {
  entry_id: 'hk-yaml', title: 'YAML Bridge:21066', name: 'YAML Bridge', port: 21066,
  state: 'loaded', include_domains: ['cover'], include_entities: [], exclude_entities: [],
  effective_domains: ['cover'], covers_included: true, homekit_mode: 'bridge',
  source: 'import', yaml_managed: true, pairing: null, pairing_error: null
};
S.status = { entries: [yamlEntry] };
html = bridgesCardHtml();
want(html.indexOf('YAML 管理') >= 0 && html.indexOf('configuration.yaml') >= 0,
     'YAML 条目没有说明请在 YAML 中修改');
want(html.indexOf('homekit:') >= 0, 'YAML 条目说明缺少 homekit: 配置入口');
['rename', 'unpair', 'delete', 'edit-options'].forEach(function (action) {
  want(html.indexOf('data-apple-action="' + action + '"') < 0,
       'YAML 条目仍然显示/启用了 ' + action);
});
want(html.indexOf('data-apple-action="refresh-pairing"') >= 0,
     'YAML 条目的只读刷新配对通知不应被隐藏');

var errorEntry = {
  entry_id: 'hk-error', title: 'Bridge:21067', name: 'Bridge', port: 21067, state: 'loaded',
  include_domains: ['cover'], include_entities: [], exclude_entities: [],
  effective_domains: ['cover'], covers_included: true, homekit_mode: 'bridge',
  source: 'user', yaml_managed: false, pairing: null,
  pairing_error: '读取 HA 配对通知失败：无法连接 HA WebSocket 或认证/协议异常'
};
S.status = { entries: [errorEntry] };
html = bridgesCardHtml();
want(html.indexOf('读取配对通知失败') >= 0 && html.indexOf('无法连接 HA WebSocket') >= 0,
     'pairing_error 未显示在桥卡片');

if (bad.length) { console.log('v2.7.3 桥卡片 不符: ' + bad.join(' / ')); process.exit(1); }
console.log('OK');
"""
    )
    _run_node(script, "bridge-card")


def test_include_step_hint_states_ha_domain_semantics():
    assert "按实体精细包含" in JS
    assert "如果某个域一个实体都不勾选，HA 会把该域的全部实体都包含进来" in JS
    assert "未勾选的 cover 等不会出现在家庭 App" not in JS


def test_new_option_and_yaml_styles_are_present():
    assert ".apple-option-check" in CSS
    assert "textarea.oc-select" in CSS
    assert ".apple-yaml-note" in CSS


def test_js_pairing_block_uses_same_origin_qr_path_when_backend_fetch_failed():
    assert "hydratePairingQr(root);" in JS
    assert "hydratePairingQr(host);" in JS
    script = (
        "var S = {};\n"
        + _js_lib("esc", "pairingBlockHtml", "hydratePairingQr")
        + r"""
var bad = [];
function want(cond, msg) { if (!cond) bad.push(msg); }
var pairing = {
  pin: '123-45-678',
  qr_data_url: null,
  qr_available: false,
  qr_path: '/api/homekit/pairingqr?entry-secret',
  qr_error: '获取 HomeKit 配对二维码失败（Supervisor 代理：HTTP 502）'
};
var html = pairingBlockHtml(pairing, { name: 'Bridge' });
want(html.indexOf('src="/api/homekit/pairingqr?entry-secret"') >= 0,
     '后端取图失败时没有把同源 HA 二维码地址交给 <img>');
want(html.indexOf('data-apple-qr-browser="1"') >= 0, '没有标记浏览器回退图片');
want(html.indexOf('二维码获取诊断') < 0, '回退成功路径不应再显示后端失败警告');
want(html.indexOf('data-apple-qr-fallback') >= 0, '缺少图片加载失败时的 PIN 兜底提示');

// 模拟图片加载失败：隐藏破图并露出 PIN 手动配对提示。
var listeners = {};
var fallback = {
  hidden: true,
  hasAttribute: function (n) { return n === 'data-apple-qr-fallback'; }
};
var img = {
  hidden: false, complete: false, naturalWidth: 0,
  attrs: {},
  getAttribute: function (n) { return this.attrs[n] || null; },
  setAttribute: function (n, v) { this.attrs[n] = v; },
  addEventListener: function (n, fn) { listeners[n] = fn; },
  closest: function () { return { nextElementSibling: fallback }; }
};
hydratePairingQr({ querySelectorAll: function () { return [img]; } });
if (typeof listeners.error !== 'function') throw new Error('没有绑定 error 事件');
listeners.error();
want(img.hidden === true, '加载失败后破图没有隐藏');
want(fallback.hidden === false, '加载失败后 PIN 手动输入提示未显示');
if (bad.length) { console.log(bad.join(' / ')); process.exit(1); }
console.log('OK');
"""
    )
    _run_node(script, "browser-qr-fallback")


def test_normalise_options_keeps_native_empty_multi_select_for_web_submit():
    """原生 bridged_device_triggers 在无可选设备时返回的 devices 空多选字段。"""
    fields = agent_mod._normalise_options([
        {
            "name": "devices",
            "optional": True,
            "default": [],
            "selector": {"select": {"multiple": True, "options": {}}},
        }
    ])
    assert len(fields) == 1
    assert fields[0]["name"] == "devices"
    assert fields[0]["type"] == "multi_select"
    assert fields[0]["optional"] is True
    assert fields[0]["default"] == []
    assert fields[0]["options"] == []


def test_js_trigger_step_explains_not_products_and_shows_removed_devices():
    script = (
        "var host = { hidden: true, innerHTML: '', querySelector: function () { return null; } };\n"
        "var document = { getElementById: function (id) {"
        " return id === 'apModalRoot' ? host : null; },"
        " body: { classList: { add: function () {}, remove: function () {} } } };\n"
        "var S = { modal: 'options', modalBusy: false, modalError: null,"
        " optionFlowId: 'opt-flow', optionStepId: 'bridged_device_triggers',"
        " optionEntryId: 'hk-entry', optionFields: [], optionValues: {},"
        " optionRemovedTriggers: ['3d 打印 灯膜'], selectedDomains: new Set(),"
        " openers: { items: [] }, renameValue: '' };\n"
        "function hydratePairingQr() {}\n"
        + _js_lib(
            "esc", "optionDefaults", "optionFieldLabel", "optionLabel", "entityLabel",
            "entityDomainOf", "entityDomainTypeText", "entityDomainPrefix",
            "entityDomainIconSvg", "entityPrimaryName", "entitySecondaryText", "entityPickerHtml",
            "optionFieldRenderable", "optionFieldsRenderable", "optionFieldHtml",
            "collectOptionValues", "optionStepHint", "renderModal",
            "onModalClick", "onModalChange", "rerenderModalKeepScroll",
        )
        + r"""
var bad = [];
function want(cond, msg) { if (!cond) bad.push(msg); }
S.optionFields = [{
  name: 'devices', type: 'multi_select', optional: true, default: [], options: [],
}];
renderModal();
var html = host.innerHTML;
want(html.indexOf('这里不是选择要桥接的产品') >= 0, '没有把设备触发器与桥接产品区分开');
want(html.indexOf('设备自动化触发器') >= 0, '没有说明这是设备自动化触发器');
want(html.indexOf('已自动取消 1 个没有可用触发器的设备') >= 0, '没有说明自动取消了无触发器设备');
want(html.indexOf('3d 打印 灯膜') >= 0, '没有列出被取消勾选的设备名称');

S.optionStepId = 'include';
S.optionRemovedTriggers = [];
S.optionFields = [{
  name: 'entities', type: 'entity', multiple: true, default: [],
  options: [
    { value: 'light.she_deng', label: '客厅 射灯 (light.she_deng)' },
    { value: 'light.unknown', label: 'light.unknown' },
  ],
}];
S.optionValues = { entities: ['light.she_deng'] };
renderModal();
html = host.innerHTML;
want(html.indexOf('客厅 射灯') >= 0, '实体选择器没有显示后端返回的友好名称');
want(html.indexOf('light.she_deng') >= 0, '实体选择器没有显示 entity_id 作为副标题回退');
want(html.indexOf('apple-entity-type') >= 0 && html.indexOf('light · 灯') >= 0,
     '实体选择器没有显示 light 类型徽标');
want(html.indexOf('apple-entity-remove') >= 0, '已选实体卡片没有移除按钮');
var singleHtml = optionFieldHtml({
  name: 'e', type: 'entity', multiple: false, default: '',
  options: [{ value: 'cover.kai_chuang_qi_0001', label: '后装平开1 开窗器' }],
});
want(singleHtml.indexOf('[cover] 后装平开1 开窗器') >= 0,
     '单实体下拉没有显示 [cover] 类型前缀');

// 原生风格选择器：添加下拉 → 写入 optionValues；卡片 × → 移除。
onModalChange({ target: {
  value: 'light.unknown',
  getAttribute: function (n) {
    if (n === 'data-apple-entity-add') return '1';
    if (n === 'data-field-name') return 'entities';
    return null;
  }
} });
want(JSON.stringify(S.optionValues.entities) === '["light.she_deng","light.unknown"]',
     '添加实体下拉没有把实体加入已选列表');
onModalClick({ target: {
  closest: function () { return this; },
  getAttribute: function (n) {
    if (n === 'data-apple-action') return 'remove-entity';
    if (n === 'data-field-name') return 'entities';
    if (n === 'data-entity-id') return 'light.she_deng';
    return null;
  }
} });
want(JSON.stringify(S.optionValues.entities) === '["light.unknown"]',
     '移除实体按钮没有从已选列表删掉实体');
if (bad.length) { console.log(bad.join(' / ')); process.exit(1); }
console.log('OK');
"""
    )
    _run_node(script, "trigger-step-warning")
