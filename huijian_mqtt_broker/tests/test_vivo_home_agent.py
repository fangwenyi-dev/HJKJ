# -*- coding: utf-8 -*-
"""vivo智慧生活页签助手（vivo_home_agent.py）的行为测试。

全部在临时目录 + 假 HA 客户端上跑，不碰真实 HA/配置/网络。
"""

from __future__ import annotations

import base64
import copy
import json
import shutil
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

import vivo_home_agent as agent_mod


ENTRY_ID = "01M1JP5C3A06EX1FBF65MGV8ND"
VENDOR_VERSION = "2026.09.22.1790076481"
SECRET_UC = "SECRET_USER_CODE_ABC"
SECRET_MAC = "SECRET_MAC_AA:BB"
SECRET_HOST = "SECRET_HOST_10.9.9.9:9999"
SECRET_LOGIC = "SECRET_LOGIC_MAC_1"
SECRET_PHY = "SECRET_PHY_MAC_1"
PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"fake-qr-image-bytes"
PNG_B64 = base64.b64encode(PNG_BYTES).decode("ascii")
LABELS = {
    "light.a": "客厅灯",
    "light.b": "卧室灯",
    "switch.c": "书桌插座",
    "sensor.d": "温湿度",
}


class FakeHA:
    """足够覆盖 vivo 助手用到的 HA Core REST 与磁盘 Store 行为。"""

    def __init__(self, config_dir: Path) -> None:
        self.config_dir = Path(config_dir)
        self.version = "2026.10.3"
        self.calls: list[tuple[str, str, object]] = []
        self.flow_handlers = ["vivohomebridge"]
        self.flows: dict[str, dict] = {}
        self._flow_entries: dict[str, str] = {}
        self._flow_seq = 0
        self.create_options_calls = 0
        self.create_options_delay = 0.0
        self.save_disk_delay: float | None = 0.0
        self.add_entry_delay = 0.0
        self.add_entry_id = "entry-new-vivo"
        self.add_entry_title = "HA中控"
        self.fail_delete = False
        self.fail_config = False
        self.labels = dict(LABELS)
        self.qr_b64 = PNG_B64
        self._lock = threading.RLock()
        self._timers: list[threading.Timer] = []

    # ---- 磁盘 core.config_entries -----------------------------------------
    @property
    def entries_path(self) -> Path:
        return self.config_dir / ".storage" / "core.config_entries"

    def _read_doc(self) -> dict:
        with self._lock:
            return json.loads(self.entries_path.read_text(encoding="utf-8"))

    def _write_doc(self, doc: dict) -> None:
        with self._lock:
            path = self.entries_path
            tmp = path.with_name(path.name + f".tmp-{threading.get_ident()}")
            tmp.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
            tmp.replace(path)

    def entries(self) -> list[dict]:
        return list((self._read_doc().get("data") or {}).get("entries") or [])

    def entry(self, entry_id: str = ENTRY_ID) -> dict | None:
        for item in self.entries():
            if item.get("entry_id") == entry_id:
                return item
        return None

    def _update_entry(self, entry_id: str, updater) -> None:
        with self._lock:
            doc = self._read_doc()
            for item in (doc.get("data") or {}).get("entries") or []:
                if item.get("entry_id") == entry_id:
                    updater(item)
                    break
            self._write_doc(doc)

    def _schedule(self, delay: float | None, func) -> None:
        if delay is None:
            return
        if delay <= 0:
            func()
            return
        timer = threading.Timer(delay, func)
        timer.daemon = True
        timer.start()
        self._timers.append(timer)

    def join_timers(self) -> None:
        for timer in list(self._timers):
            timer.join(timeout=2)

    # ---- HA REST -----------------------------------------------------------
    def request(self, method: str, path: str, payload=None, *, timeout=None):
        with self._lock:
            self.calls.append((method, path, copy.deepcopy(payload)))
        if method == "GET" and path == "/config":
            if self.fail_config:
                raise agent_mod.AgentError(
                    "HA API GET /config 失败（HTTP 500）", 502, "ha_api_error", http_status=500
                )
            return {"version": self.version}
        if method == "GET" and path == "/config/config_entries/flow_handlers":
            return list(self.flow_handlers)
        if method == "GET" and path == "/config/config_entries/entry":
            return [
                {
                    "entry_id": item.get("entry_id"),
                    "domain": item.get("domain"),
                    "title": item.get("title"),
                    "state": "loaded",
                    "disabled_by": item.get("disabled_by"),
                }
                for item in self.entries()
            ]
        if method == "GET" and path.startswith("/config/config_entries/options/flow/"):
            return copy.deepcopy(self._get_flow(path.rsplit("/", 1)[-1]))
        if method == "POST" and path == "/config/config_entries/flow":
            if payload != {"handler": "vivohomebridge"}:
                raise AssertionError(f"bad config flow payload: {payload!r}")
            return {
                "type": "form",
                "flow_id": "cfg-flow-1",
                "step_id": "user",
                "data_schema": [
                    {"type": "boolean", "name": "important_notes", "required": True}
                ],
            }
        if method == "POST" and path == "/config/config_entries/flow/cfg-flow-1":
            if payload != {"important_notes": True}:
                return {
                    "type": "form",
                    "flow_id": "cfg-flow-1",
                    "step_id": "user",
                    "errors": {"base": "important_notes_not_agree"},
                }
            self._schedule(self.add_entry_delay, self._add_new_entry)
            return {
                "type": "create_entry",
                "title": self.add_entry_title,
                "data": {"mac": "SECRET_RESPONSE_MAC"},
            }
        if method == "POST" and path == "/config/config_entries/options/flow":
            with self._lock:
                self.create_options_calls += 1
            if self.create_options_delay:
                time.sleep(self.create_options_delay)
            entry_id = payload.get("handler") if isinstance(payload, dict) else None
            if not isinstance(entry_id, str):
                raise AssertionError(f"bad options handler payload: {payload!r}")
            entry = self.entry(entry_id)
            if entry is None:
                raise agent_mod.AgentError(
                    "HA API POST options/flow 失败（HTTP 404）",
                    502,
                    "ha_api_error",
                    http_status=404,
                )
            with self._lock:
                self._flow_seq += 1
                flow_id = f"flow-{self._flow_seq}"
                self.flows[flow_id] = self._make_options_response(flow_id, entry)
                self._flow_entries[flow_id] = entry_id
            return copy.deepcopy(self.flows[flow_id])
        if method == "POST" and path.startswith("/config/config_entries/options/flow/"):
            flow_id = path.rsplit("/", 1)[-1]
            with self._lock:
                flow = self.flows.pop(flow_id, None)
                entry_id = self._flow_entries.pop(flow_id, None)
            if flow is None or entry_id is None:
                self._raise_http(404, "options flow not found")
            selection_key = "deviceList"
            for item in flow.get("data_schema") or []:
                if isinstance(item, dict) and item.get("type") == "multi_select":
                    selection_key = str(item.get("name") or "deviceList")
            selected = payload.get(selection_key) if isinstance(payload, dict) else None
            if not isinstance(selected, list):
                return {
                    "type": "form",
                    "flow_id": flow_id,
                    "step_id": "init",
                    "errors": {"base": "invalid_selection"},
                }

            def apply() -> None:
                self._update_entry(
                    entry_id,
                    lambda raw: raw.get("data", {}).__setitem__(
                        "config_devices",
                        [
                            {
                                "entity_id": entity_id,
                                "friendly_name": self.labels.get(entity_id, entity_id),
                                "logicMac": SECRET_LOGIC,
                                "phyMac": SECRET_PHY,
                            }
                            for entity_id in selected
                        ],
                    ),
                )

            self._schedule(self.save_disk_delay, apply)
            return {
                "type": "create_entry",
                "title": "网关设备id：桥",
                "data": {"user_code": SECRET_UC, "mac": SECRET_MAC},
            }
        if method == "DELETE" and path.startswith("/config/config_entries/options/flow/"):
            flow_id = path.rsplit("/", 1)[-1]
            if self.fail_delete:
                self._raise_http(500, "delete failed")
            with self._lock:
                if self.flows.pop(flow_id, None) is None:
                    self._raise_http(404, "options flow not found")
                self._flow_entries.pop(flow_id, None)
            return {"message": "Flow aborted"}
        raise AssertionError(f"unexpected HA request: {method} {path} payload={payload!r}")

    @staticmethod
    def _raise_http(status: int, text: str) -> None:
        raise agent_mod.AgentError(
            f"HA API 失败（HTTP {status}）", 502, "ha_api_error", http_status=status
        )

    def _get_flow(self, flow_id: str) -> dict:
        with self._lock:
            flow = self.flows.get(flow_id)
        if flow is None:
            self._raise_http(404, "options flow not found")
        return flow

    def _make_options_response(self, flow_id: str, entry: dict) -> dict:
        data = entry.get("data") if isinstance(entry.get("data"), dict) else {}
        if data.get("device_name") and data.get("user_code"):
            selected = [
                item.get("entity_id")
                for item in data.get("config_devices") or []
                if isinstance(item, dict) and item.get("entity_id")
            ]
            return {
                "type": "form",
                "flow_id": flow_id,
                "step_id": "init",
                "errors": {},
                "data_schema": [
                    {
                        "type": "multi_select",
                        "name": "deviceList",
                        "required": True,
                        "default": selected,
                        "options": dict(self.labels),
                    }
                ],
            }
        return {
            "type": "progress",
            "flow_id": flow_id,
            "step_id": "qrcode_show",
            "progress_action": "wait_for_scanned",
            "description_placeholders": {
                "img_base64": self.qr_b64,
                "bind_code": "SECRET_BIND_CODE",
                "user_code": "SECRET_PLACEHOLDER_USER_CODE",
                "secret": "SECRET_PLACEHOLDER_SECRET",
                "time_out": "5",
            },
        }

    def _add_new_entry(self) -> None:
        with self._lock:
            doc = self._read_doc()
            data = doc.setdefault("data", {})
            entries = data.get("entries")
            if not isinstance(entries, list):
                entries = []
                data["entries"] = entries
            if any(item.get("entry_id") == self.add_entry_id for item in entries):
                return
            entries.append(
                {
                    "entry_id": self.add_entry_id,
                    "domain": "vivohomebridge",
                    "title": self.add_entry_title,
                    "data": {"mac": "SECRET_NEW_ENTRY_MAC", "boot_up_reason": "config_flow"},
                    "state": "loaded",
                    "disabled_by": None,
                }
            )
            self._write_doc(doc)


def _write_vendor(vendor: Path, *, version: str = VENDOR_VERSION, marker: str = "# vendor\n") -> None:
    vendor.mkdir(parents=True, exist_ok=True)
    (vendor / "manifest.json").write_text(
        json.dumps({"domain": "vivohomebridge", "version": version}), encoding="utf-8"
    )
    (vendor / "__init__.py").write_text(marker, encoding="utf-8")
    (vendor / "config_flow.py").write_text("# upstream config flow snapshot\n", encoding="utf-8")
    (vendor / "py_vhome").mkdir(exist_ok=True)
    (vendor / "py_vhome" / "libvhome_linux_musl_aarch64.so").write_bytes(b"\x7fELF-secret-so")
    (vendor / "__pycache__").mkdir(exist_ok=True)
    (vendor / "__pycache__" / "x.pyc").write_bytes(b"cache")


def _entry(*, bound: bool = True) -> dict:
    data = {
        "mac": SECRET_MAC,
        "host_list": [SECRET_HOST],
        "config_devices": [
            {
                "entity_id": "light.a",
                "friendly_name": "客厅灯",
                "logicMac": SECRET_LOGIC,
                "props": [{"token": "SECRET_PROP_TOKEN"}],
            },
            {
                "entity_id": "switch.c",
                "friendly_name": "书桌插座",
                "logicMac": SECRET_LOGIC,
                "phyMac": SECRET_PHY,
            },
        ],
        "boot_up_reason": "home_assistant",
        "timeout_expired_ts": 0,
    }
    if bound:
        data["device_name"] = "桥"
        data["user_code"] = SECRET_UC
    return {
        "entry_id": ENTRY_ID,
        "domain": "vivohomebridge",
        "title": "HA中控",
        "data": data,
        "state": "loaded",
        "disabled_by": None,
    }


def build_env(
    tmp_path: Path,
    *,
    version: str = "2026.10.3",
    installed: bool = True,
    entry: bool = True,
    bound: bool = True,
    enabled: bool = True,
    vendor: bool = True,
    marker: str = "# vendor\n",
):
    config = tmp_path / "config"
    (config / ".storage").mkdir(parents=True)
    (config / ".HA_VERSION").write_text(version, encoding="utf-8")
    vendor_dir = tmp_path / "vendor"
    if vendor:
        _write_vendor(vendor_dir, marker=marker)
    target = config / "custom_components" / "vivohomebridge"
    if installed and vendor:
        shutil.copytree(vendor_dir, target)
    entries = [_entry(bound=bound)] if entry else []
    (config / ".storage" / "core.config_entries").write_text(
        json.dumps({"version": 1, "data": {"entries": entries}}, ensure_ascii=False),
        encoding="utf-8",
    )
    ha = FakeHA(config)
    ha.version = version
    agent = agent_mod.VivoHomeAgent(
        config, ha=ha, vendor_dir=vendor_dir, data_dir=tmp_path / "data"
    )
    if enabled:
        agent.set_enabled(True)
    return agent, ha, config, vendor_dir


def _summary(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


# ---------------------------------------------------------------------------
# /status + 脱敏
# ---------------------------------------------------------------------------


def test_status_shape_and_never_leaks_entry_secrets(tmp_path):
    agent, _ha, _config, _vendor = build_env(tmp_path)
    status = agent.status()
    assert status["ok"] is True
    assert status["enabled"] is True
    assert status["min_ha_version"] == "2025.1.0"
    assert status["ha_version"] == "2026.10.3"
    assert status["ha_version_ok"] is True
    assert status["ha_api_ok"] is True
    assert status["ha_api_error"] is None
    bridge = status["bridge"]
    assert bridge["installed"] is True
    assert bridge["version"] == VENDOR_VERSION
    assert bridge["vendor_available"] is True
    assert bridge["vendor_version"] == VENDOR_VERSION
    assert bridge["vendor_matches_installed"] is True
    assert bridge["update_available"] is False
    assert bridge["config_flow_ready"] is True
    assert bridge["config_flow_error"] is None
    assert bridge["restart_pending"] is None
    assert bridge["entries"] == [
        {
            "entry_id": ENTRY_ID,
            "title": "HA中控",
            "state": "loaded",
            "disabled": False,
            "bound": True,
            "selected_count": 2,
            "selected": [
                {"entity_id": "light.a", "name": "客厅灯"},
                {"entity_id": "switch.c", "name": "书桌插座"},
            ],
        }
    ]
    blob = _summary(status)
    for secret in (
        SECRET_UC,
        SECRET_MAC,
        SECRET_HOST,
        SECRET_LOGIC,
        SECRET_PHY,
        "SECRET_PROP_TOKEN",
        "user_code",
        "host_list",
    ):
        assert secret not in blob, f"status 不应泄露 entry.data 敏感内容：{secret}"


def test_status_unbound_and_invalid_manifests_are_not_installed(tmp_path):
    agent, _ha, config, vendor = build_env(tmp_path, bound=False)
    status = agent.status()
    entry = status["bridge"]["entries"][0]
    assert entry["bound"] is False
    assert entry["selected_count"] == 2

    manifest = config / "custom_components" / "vivohomebridge" / "manifest.json"
    for bad in (
        "not-json",
        "{}",
        json.dumps({"domain": "vivohomebridge", "version": ""}),
        json.dumps({"domain": "other", "version": "1.0.0"}),
        json.dumps({"domain": "vivohomebridge"}),
    ):
        manifest.write_text(bad, encoding="utf-8")
        assert agent.status()["bridge"]["installed"] is False
    manifest.unlink()
    assert agent.status()["bridge"]["installed"] is False

    (vendor / "manifest.json").write_text("{}", encoding="utf-8")
    vendor_status = agent.status()["bridge"]
    assert vendor_status["vendor_available"] is False
    assert vendor_status["vendor_version"] is None


def test_status_reports_ha_api_failure_but_uses_disk_version(tmp_path):
    agent, ha, _config, _vendor = build_env(tmp_path)
    ha.fail_config = True
    status = agent.status()
    assert status["ha_api_ok"] is False
    assert status["ha_api_error"]
    assert status["ha_version"] == "2026.10.3"
    assert status["ha_version_ok"] is True
    assert status["bridge"]["entries"][0]["entry_id"] == ENTRY_ID


def test_status_config_flow_not_loaded_reports_restart_hint(tmp_path):
    agent, ha, _config, _vendor = build_env(tmp_path, entry=False)
    ha.flow_handlers = []
    bridge = agent.status()["bridge"]
    assert bridge["config_flow_ready"] is False
    assert "重启 Home Assistant" in (bridge["config_flow_error"] or "")


def test_status_hides_deleted_entry_when_runtime_says_gone(tmp_path):
    agent, _ha, _config, _vendor = build_env(tmp_path)
    assert agent.status()["bridge"]["entries"]
    # REST 已看不到条目，但 core.config_entries 的 SAVE_DELAY 旧副本仍在盘上。
    agent._runtime_entries = lambda: {}
    assert agent.status()["bridge"]["entries"] == []
    # REST 读取失败(None)时才回退磁盘事实。
    agent._runtime_entries = lambda: None
    assert agent.status()["bridge"]["entries"][0]["entry_id"] == ENTRY_ID


# ---------------------------------------------------------------------------
# enabled 风险闸
# ---------------------------------------------------------------------------


def test_enabled_defaults_false_is_strict_bool_and_persists(tmp_path):
    agent, ha, config, vendor = build_env(tmp_path, installed=False, entry=False, enabled=False)
    status = agent.status()
    assert status["enabled"] is False
    for action in (
        lambda: agent.install_bridge(True),
        lambda: agent.sync_bridge(True),
        lambda: agent.add_integration(True),
        lambda: agent.start_options(ENTRY_ID),
    ):
        with pytest.raises(agent_mod.AgentError) as excinfo:
            action()
        assert excinfo.value.code == "not_enabled"

    with pytest.raises(agent_mod.AgentError) as excinfo:
        agent.set_enabled("true")
    assert excinfo.value.code == "invalid_enabled"
    with pytest.raises(agent_mod.AgentError) as excinfo:
        agent.set_enabled(1)
    assert excinfo.value.code == "invalid_enabled"

    assert agent.set_enabled(True) == {"ok": True, "enabled": True}
    agent2 = agent_mod.VivoHomeAgent(
        config, ha=ha, vendor_dir=vendor, data_dir=tmp_path / "data"
    )
    assert agent2.status()["enabled"] is True
    assert agent2.set_enabled(False) == {"ok": True, "enabled": False}
    assert agent.status()["enabled"] is False


def test_install_confirm_required_even_when_enabled(tmp_path):
    agent, _ha, _config, _vendor = build_env(tmp_path, installed=False, entry=False)
    with pytest.raises(agent_mod.AgentError) as excinfo:
        agent.install_bridge(False)
    assert excinfo.value.code == "confirm_required"
    with pytest.raises(agent_mod.AgentError) as excinfo:
        agent.sync_bridge(False)
    assert excinfo.value.code == "confirm_required"
    with pytest.raises(agent_mod.AgentError) as excinfo:
        agent.add_integration(False)
    assert excinfo.value.code == "confirm_required"


# ---------------------------------------------------------------------------
# 安装 / 同步
# ---------------------------------------------------------------------------


def test_install_repairs_invalid_directory_with_backup_and_never_overwrites(tmp_path):
    agent, _ha, config, _vendor = build_env(tmp_path, installed=False, entry=False)
    target = config / "custom_components" / "vivohomebridge"
    target.mkdir(parents=True)
    (target / "manifest.json").write_text("{}", encoding="utf-8")
    (target / "keep-junk.txt").write_text("broken install", encoding="utf-8")

    result = agent.install_bridge(True)
    assert result["ok"] is True
    assert result["version"] == VENDOR_VERSION
    assert result["repaired_invalid"] is True
    assert result["restart_required"] is True
    assert result["backup"]
    backup = Path(result["backup"])
    assert (backup / "keep-junk.txt").read_text(encoding="utf-8") == "broken install"
    manifest = json.loads((target / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["domain"] == "vivohomebridge"
    assert manifest["version"] == VENDOR_VERSION
    assert (target / "py_vhome" / "libvhome_linux_musl_aarch64.so").is_file()
    assert not (target / "__pycache__").exists()
    assert agent.status()["bridge"]["restart_pending"]["action"] == "install"

    (target / "__init__.py").write_text("# user keeps this\n", encoding="utf-8")
    with pytest.raises(agent_mod.AgentError) as excinfo:
        agent.install_bridge(True)
    assert excinfo.value.code == "already_installed"
    assert (target / "__init__.py").read_text(encoding="utf-8") == "# user keeps this\n"
    assert agent.status()["bridge"]["installed"] is True


def test_install_missing_vendor_and_old_ha_are_rejected(tmp_path):
    agent, _ha, _config, vendor = build_env(tmp_path, installed=False, entry=False)
    (vendor / "manifest.json").unlink()
    with pytest.raises(agent_mod.AgentError) as excinfo:
        agent.install_bridge(True)
    assert excinfo.value.code == "vendor_missing"

    agent, _ha, _config, _vendor = build_env(
        tmp_path / "old", installed=False, entry=False, version="2024.12.0"
    )
    with pytest.raises(agent_mod.AgentError) as excinfo:
        agent.install_bridge(True)
    assert excinfo.value.code == "ha_version_too_old"


def test_sync_guard_same_version_patch_backup_and_no_content_noop(tmp_path):
    agent, _ha, config, vendor = build_env(tmp_path)
    target = config / "custom_components" / "vivohomebridge"
    assert agent.status()["bridge"]["update_available"] is False

    # 同版本号但内置快照内容不同（日志补丁）→ 允许同步，不得被版本守卫误拦。
    (vendor / "__init__.py").write_text("# patched vendor\n", encoding="utf-8")
    before = agent.status()["bridge"]
    assert before["update_available"] is True
    assert before["vendor_matches_installed"] is False
    result = agent.sync_bridge(True)
    assert result["ok"] is True and result["changed"] is True
    assert result["restart_required"] is True
    assert Path(result["backup"]).is_dir()
    assert (Path(result["backup"]) / "__init__.py").read_text(encoding="utf-8") == "# vendor\n"
    assert (target / "__init__.py").read_text(encoding="utf-8") == "# patched vendor\n"
    after = agent.status()["bridge"]
    assert after["update_available"] is False
    assert after["vendor_matches_installed"] is True
    again = agent.sync_bridge(True)
    assert again["changed"] is False and again["restart_required"] is False

    # 已安装版本更高：status 不提示更新，sync 拒绝降级且不动文件。
    installed_manifest = target / "manifest.json"
    installed_manifest.write_text(
        json.dumps({"domain": "vivohomebridge", "version": "2099.1.1"}), encoding="utf-8"
    )
    assert agent.status()["bridge"]["update_available"] is False
    with pytest.raises(agent_mod.AgentError) as excinfo:
        agent.sync_bridge(True)
    assert excinfo.value.code == "installed_newer"
    assert (target / "__init__.py").read_text(encoding="utf-8") == "# patched vendor\n"


def test_sync_installed_invalid_and_not_installed(tmp_path):
    agent, _ha, config, _vendor = build_env(tmp_path)
    target = config / "custom_components" / "vivohomebridge"
    (target / "manifest.json").write_text("bad-json", encoding="utf-8")
    with pytest.raises(agent_mod.AgentError) as excinfo:
        agent.sync_bridge(True)
    assert excinfo.value.code == "installed_invalid"

    shutil.rmtree(target)
    with pytest.raises(agent_mod.AgentError) as excinfo:
        agent.sync_bridge(True)
    assert excinfo.value.code == "not_installed"


def test_restart_pending_survives_new_agent_and_ack_clears(tmp_path):
    agent, ha, config, vendor = build_env(tmp_path)
    (vendor / "__init__.py").write_text("# patched vendor\n", encoding="utf-8")
    agent.sync_bridge(True)
    pending = agent.status()["bridge"]["restart_pending"]
    assert pending["action"] == "sync" and pending["version"] == VENDOR_VERSION
    agent2 = agent_mod.VivoHomeAgent(
        config, ha=ha, vendor_dir=vendor, data_dir=tmp_path / "data"
    )
    assert agent2.status()["bridge"]["restart_pending"]["action"] == "sync"
    assert agent2.ack_restart() == {"ok": True, "cleared": True}
    assert agent2.status()["bridge"]["restart_pending"] is None
    assert agent2.ack_restart() == {"ok": True, "cleared": True}


# ---------------------------------------------------------------------------
# 一键添加集成
# ---------------------------------------------------------------------------


def test_add_integration_waits_for_disk_and_returns_new_entry(tmp_path):
    agent, ha, _config, _vendor = build_env(tmp_path, entry=False)
    ha.add_entry_delay = 0.4
    started = time.monotonic()
    result = agent.add_integration(True)
    elapsed = time.monotonic() - started
    assert result["ok"] is True
    assert result["entry_id"] == "entry-new-vivo"
    assert result["title"] == "HA中控"
    assert [entry["entry_id"] for entry in result["entries"]] == ["entry-new-vivo"]
    assert elapsed >= 0.3, "add 应等待新条目落盘后再回成功"
    assert ha.create_options_calls == 0
    submit_calls = [
        call
        for call in ha.calls
        if call[0] == "POST" and call[1] == "/config/config_entries/flow/cfg-flow-1"
    ]
    assert submit_calls == [
        ("POST", "/config/config_entries/flow/cfg-flow-1", {"important_notes": True})
    ]
    assert "SECRET_RESPONSE_MAC" not in _summary(result)
    assert "SECRET_NEW_ENTRY_MAC" not in _summary(result)

    with pytest.raises(agent_mod.AgentError) as excinfo:
        agent.add_integration(True)
    assert excinfo.value.code == "already_configured"
    assert ha.create_options_calls == 0
    post_starts = [
        call for call in ha.calls if call[0] == "POST" and call[1] == "/config/config_entries/flow"
    ]
    assert len(post_starts) == 1


def test_add_integration_gates_version_install_and_handler(tmp_path):
    agent, _ha, _config, _vendor = build_env(tmp_path, entry=False, enabled=False)
    with pytest.raises(agent_mod.AgentError) as excinfo:
        agent.add_integration(True)
    assert excinfo.value.code == "not_enabled"

    agent, _ha, _config, _vendor = build_env(
        tmp_path / "old", entry=False, version="2024.12.0"
    )
    with pytest.raises(agent_mod.AgentError) as excinfo:
        agent.add_integration(True)
    assert excinfo.value.code == "ha_version_too_old"

    agent, _ha, _config, _vendor = build_env(tmp_path / "missing", installed=False, entry=False)
    with pytest.raises(agent_mod.AgentError) as excinfo:
        agent.add_integration(True)
    assert excinfo.value.code == "bridge_missing"

    agent, ha, _config, _vendor = build_env(tmp_path / "notloaded", entry=False)
    ha.flow_handlers = []
    with pytest.raises(agent_mod.AgentError) as excinfo:
        agent.add_integration(True)
    assert excinfo.value.code == "bridge_not_loaded"
    assert "重启 Home Assistant" in excinfo.value.message
    assert not [call for call in ha.calls if call[0] == "POST"]


# ---------------------------------------------------------------------------
# options flow：select / qr / 复用
# ---------------------------------------------------------------------------


def test_options_start_select_is_single_flight_reused_and_persisted(tmp_path):
    agent, ha, config, vendor = build_env(tmp_path)
    ha.create_options_delay = 0.05
    barrier = threading.Barrier(4)
    results: list[dict] = []
    errors: list[BaseException] = []

    def worker() -> None:
        try:
            barrier.wait(timeout=3)
            results.append(agent.start_options(ENTRY_ID))
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)
    assert errors == []
    assert len(results) == 4
    assert {item["flow_id"] for item in results} == {"flow-1"}
    assert ha.create_options_calls == 1
    first = results[0]
    assert first["ok"] is True and first["state"] == "select"
    assert first["step_id"] == "init"
    assert first["selection_key"] == "deviceList"
    assert first["entry_id"] == ENTRY_ID
    assert {item["value"] for item in first["options"]} == set(LABELS)
    assert {item["value"]: item["label"] for item in first["options"]} == LABELS
    assert first["selected"] == ["light.a", "switch.c"]

    # 进程重启后（新 agent 实例）仍复用同一 flow，不新建。
    agent2 = agent_mod.VivoHomeAgent(
        config, ha=ha, vendor_dir=vendor, data_dir=tmp_path / "data"
    )
    reused = agent2.start_options(ENTRY_ID)
    assert reused["flow_id"] == "flow-1"
    assert ha.create_options_calls == 1
    polled = agent2.poll_options("flow-1")
    assert polled["state"] == "select"
    assert polled["entry_id"] == ENTRY_ID
    assert polled == reused


def test_options_start_qr_normalizes_png_and_drops_other_placeholders(tmp_path):
    agent, ha, _config, _vendor = build_env(tmp_path, bound=False)
    started = agent.start_options(ENTRY_ID)
    assert started["state"] == "qr"
    assert started["step_id"] == "qrcode_show"
    assert started["flow_id"] == "flow-1"
    assert started["qr_available"] is True
    assert started["qr_data_url"] == "data:image/png;base64," + PNG_B64
    blob = _summary(started)
    for secret in (
        "SECRET_BIND_CODE",
        "SECRET_PLACEHOLDER_USER_CODE",
        "SECRET_PLACEHOLDER_SECRET",
        "description_placeholders",
        "img_base64",
    ):
        assert secret not in blob, f"QR 响应不应回传未识别 placeholder：{secret}"
    assert set(started) == {
        "ok",
        "entry_id",
        "flow_id",
        "state",
        "step_id",
        "qr_data_url",
        "qr_available",
    }
    # 轮询复用同一个 flow，仍返回同一个二维码。
    polled = agent.poll_options("flow-1")
    assert polled == started

    # 非 PNG/非纯 base64 的 placeholder 不回传数据、只返回 qr_available=false。
    for bad in ("not-base64!!", base64.b64encode(b"NOTPNG").decode(), "data:image/jpeg;base64,AAAA"):
        ha.flows["flow-1"]["description_placeholders"]["img_base64"] = bad
        polled = agent.poll_options("flow-1")
        assert polled["state"] == "qr"
        assert polled["qr_available"] is False
        assert polled["qr_data_url"] == ""

    # 直接校验 helper 的规范化行为。
    assert agent_mod._qr_data_url({"img_base64": "data:image/png;base64," + PNG_B64}) == (
        "data:image/png;base64," + PNG_B64,
        True,
    )
    assert agent_mod._qr_data_url({"img_base64": PNG_B64}) == (
        "data:image/png;base64," + PNG_B64,
        True,
    )
    assert agent_mod._qr_data_url({"img_base64": "not-base64"}) == ("", False)
    assert agent_mod._qr_data_url({"img_base64": ""}) == ("", False)
    assert agent_mod._qr_data_url(None) == ("", False)


def test_options_poll_404_expired_abort_and_error_form_mappings(tmp_path):
    agent, ha, _config, _vendor = build_env(tmp_path)
    started = agent.start_options(ENTRY_ID)
    flow_id = started["flow_id"]
    ha.flows.pop(flow_id)
    with pytest.raises(agent_mod.AgentError) as excinfo:
        agent.poll_options(flow_id)
    assert excinfo.value.code == "flow_expired"
    assert excinfo.value.status == 409
    # start 遇到已消失的旧映射应自动新建，而不是一直卡在旧 flow。
    again = agent.start_options(ENTRY_ID)
    assert again["flow_id"] == "flow-2"
    assert ha.create_options_calls == 2

    # 各种 abort / 错误表单的映射。
    def set_flow(body: dict) -> str:
        current = agent.start_options(ENTRY_ID)["flow_id"]
        ha.flows[current] = {"flow_id": current, **body}
        return current

    current = set_flow({"type": "abort", "reason": "timeout_abort"})
    with pytest.raises(agent_mod.AgentError) as excinfo:
        agent.poll_options(current)
    assert excinfo.value.code == "flow_expired" and excinfo.value.status == 409

    current = set_flow({"type": "abort", "reason": "network_abort"})
    with pytest.raises(agent_mod.AgentError) as excinfo:
        agent.poll_options(current)
    assert excinfo.value.code == "flow_network_error" and excinfo.value.status == 502

    current = set_flow({"type": "abort", "reason": "SECRET_BIND_CODE_REASON"})
    with pytest.raises(agent_mod.AgentError) as excinfo:
        agent.poll_options(current)
    assert excinfo.value.code == "flow_aborted" and excinfo.value.status == 409
    assert "SECRET_BIND_CODE_REASON" not in excinfo.value.message

    current = set_flow(
        {
            "type": "form",
            "step_id": "qrcode_process",
            "errors": {"base": "network_error"},
            "description_placeholders": {"secret": "SECRET_NEVER_RETURNED"},
        }
    )
    with pytest.raises(agent_mod.AgentError) as excinfo:
        agent.poll_options(current)
    assert excinfo.value.code == "vivo_network_error"
    assert excinfo.value.status == 502
    assert "SECRET_NEVER_RETURNED" not in excinfo.value.message


def test_options_start_replaces_stale_error_form_and_poll_distinguishes_transient_read(tmp_path):
    agent, ha, _config, _vendor = build_env(tmp_path)
    started = agent.start_options(ENTRY_ID)
    flow_id = started["flow_id"]

    # 旧 flow 已变成错误表单：用户点重试不能永远复用这份必败表单。
    ha.flows[flow_id] = {
        "flow_id": flow_id,
        "type": "form",
        "step_id": "qrcode_process",
        "errors": {"base": "network_error"},
    }
    replaced = agent.start_options(ENTRY_ID)
    assert replaced["flow_id"] != flow_id
    assert ha.create_options_calls == 2
    assert flow_id not in ha.flows  # 旧错误表单已被 DELETE 清掉

    # GET 暂时失败是「可重试」错误，不应被当成需要重新发起的致命错误。
    real_request = ha.request

    def failing_get(method, path, payload=None, *, timeout=None):
        if method == "GET" and path == agent._options_flow_url(replaced["flow_id"]):
            raise agent_mod.AgentError("模拟 HA 暂时不可达", 502, "ha_api_unreachable")
        return real_request(method, path, payload, timeout=timeout)

    ha.request = failing_get
    with pytest.raises(agent_mod.AgentError) as excinfo:
        agent.poll_options(replaced["flow_id"])
    assert excinfo.value.code == "options_poll_failed"
    assert excinfo.value.status == 502
    assert agent._active_flows.get(ENTRY_ID) == replaced["flow_id"]


# ---------------------------------------------------------------------------
# options save / cancel
# ---------------------------------------------------------------------------


def test_options_save_waits_for_disk_then_returns_new_selection(tmp_path):
    agent, ha, _config, _vendor = build_env(tmp_path)
    started = agent.start_options(ENTRY_ID)
    assert started["state"] == "select"
    ha.save_disk_delay = 0.7
    before_writes = len(
        [call for call in ha.calls if call[0] == "POST" and call[1].startswith("/config/config_entries/options/flow/")]
    )
    t0 = time.monotonic()
    result = agent.save_options("flow-1", ENTRY_ID, ["light.b", "sensor.d", "light.b"])
    elapsed = time.monotonic() - t0
    assert elapsed >= 0.55, "save 必须等 config_devices 真正落盘"
    assert result["ok"] is True and result["state"] == "saved"
    assert result["entry_id"] == ENTRY_ID
    assert result["selected_count"] == 2
    assert result["selected"] == [
        {"entity_id": "light.b", "name": "卧室灯"},
        {"entity_id": "sensor.d", "name": "温湿度"},
    ]
    save_calls = [
        call
        for call in ha.calls
        if call[0] == "POST" and call[1].startswith("/config/config_entries/options/flow/")
    ]
    assert len(save_calls) == before_writes + 1
    assert save_calls[-1][2] == {"deviceList": ["light.b", "sensor.d"]}
    # 保存成功后映射清理；下一次 start 新建 flow 且默认值来自刚保存的磁盘选择。
    assert agent._active_flows == {}
    next_started = agent.start_options(ENTRY_ID)
    assert next_started["flow_id"] == "flow-2"
    assert next_started["selected"] == ["light.b", "sensor.d"]
    status = agent.status()
    assert status["bridge"]["entries"][0]["selected"] == result["selected"]
    assert "SECRET_LOGIC_MAC_1" not in _summary(result)


def test_options_save_validates_ids_and_flow_state(tmp_path):
    agent, ha, _config, _vendor = build_env(tmp_path)
    agent.start_options(ENTRY_ID)
    with pytest.raises(agent_mod.AgentError) as excinfo:
        agent.save_options("flow-1", ENTRY_ID, ["light.a", "not.an.option"])
    assert excinfo.value.code == "options_invalid" and excinfo.value.status == 400
    with pytest.raises(agent_mod.AgentError) as excinfo:
        agent.save_options("flow-1", ENTRY_ID, "light.a")
    assert excinfo.value.code == "options_invalid"
    with pytest.raises(agent_mod.AgentError) as excinfo:
        agent.save_options("flow-1", ENTRY_ID, [1])
    assert excinfo.value.code == "options_invalid"
    # 上述校验失败不应消耗 flow。
    assert "flow-1" in ha.flows
    assert agent.poll_options("flow-1")["state"] == "select"

    # 404 flow -> flow_expired。
    ha.flows.pop("flow-1")
    with pytest.raises(agent_mod.AgentError) as excinfo:
        agent.save_options("flow-1", ENTRY_ID, ["light.a"])
    assert excinfo.value.code == "flow_expired" and excinfo.value.status == 409


def test_options_save_timeout_never_returns_old_selection(tmp_path):
    agent, ha, _config, _vendor = build_env(tmp_path, enabled=False)
    agent.set_enabled(True)
    agent.save_sync_timeout = 0.25
    agent.start_options(ENTRY_ID)
    ha.save_disk_delay = None  # 模拟 HA 接受但磁盘始终不更新
    t0 = time.monotonic()
    with pytest.raises(agent_mod.AgentError) as excinfo:
        agent.save_options("flow-1", ENTRY_ID, ["light.b"])
    assert excinfo.value.code == "options_save_timeout"
    assert excinfo.value.status == 504
    assert time.monotonic() - t0 >= 0.2
    # 磁盘仍是旧选择，不能被当成保存成功返回。
    assert [item["entity_id"] for item in agent.status()["bridge"]["entries"][0]["selected"]] == [
        "light.a",
        "switch.c",
    ]


def test_options_cancel_404_success_and_real_failure_not_swallowed(tmp_path):
    agent, ha, _config, _vendor = build_env(tmp_path)
    agent.start_options(ENTRY_ID)
    ha.flows.pop("flow-1")
    assert agent.cancel_options("flow-1") == {
        "ok": True,
        "cancelled": True,
        "already_gone": True,
    }
    assert agent._active_flows == {}

    agent.start_options(ENTRY_ID)
    ha.fail_delete = True
    with pytest.raises(agent_mod.AgentError) as excinfo:
        agent.cancel_options("flow-2")
    assert excinfo.value.code == "flow_cancel_failed" and excinfo.value.status == 502
    assert agent._active_flows.get(ENTRY_ID) == "flow-2"
    # 真实失败后重试 start 仍复用同一 flow，不会另建一份。
    assert agent.start_options(ENTRY_ID)["flow_id"] == "flow-2"
    assert ha.create_options_calls == 2
    ha.fail_delete = False
    assert agent.cancel_options("flow-2") == {
        "ok": True,
        "cancelled": True,
        "already_gone": False,
    }
    assert agent._active_flows == {}
    assert "flow-2" not in ha.flows


def test_disable_cancels_active_flow_and_retains_on_delete_failure(tmp_path):
    agent, ha, _config, _vendor = build_env(tmp_path)
    agent.start_options(ENTRY_ID)
    assert "flow-1" in ha.flows
    agent.set_enabled(False)
    assert "flow-1" not in ha.flows
    assert agent._active_flows == {}
    assert agent.status()["enabled"] is False
    with pytest.raises(agent_mod.AgentError) as excinfo:
        agent.poll_options("flow-1")
    assert excinfo.value.code == "flow_expired"

    agent.set_enabled(True)
    agent.start_options(ENTRY_ID)
    ha.fail_delete = True
    assert agent.set_enabled(False) == {"ok": True, "enabled": False}
    # 取消失败：保留复用记录（不丢 flow 线索），重新开启后仍复用而不是新建。
    assert agent._active_flows.get(ENTRY_ID) == "flow-2"
    agent.set_enabled(True)
    assert agent.start_options(ENTRY_ID)["flow_id"] == "flow-2"
    assert ha.create_options_calls == 2


# ---------------------------------------------------------------------------
# 校验 / HTTP 层
# ---------------------------------------------------------------------------


def test_flow_and_entry_id_validation_blocks_injection(tmp_path):
    agent, ha, _config, _vendor = build_env(tmp_path)
    for bad in ("", "../config", "a/b", "a b", None, "x" * 129):
        with pytest.raises(agent_mod.AgentError) as excinfo:
            agent.poll_options(bad)
        assert excinfo.value.code in ("flow_id_required", "flow_id_invalid")
    with pytest.raises(agent_mod.AgentError) as excinfo:
        agent.cancel_options("../../delete")
    assert excinfo.value.code == "flow_id_invalid"
    with pytest.raises(agent_mod.AgentError) as excinfo:
        agent.start_options("../other")
    assert excinfo.value.code == "entry_id_invalid"
    assert ha.calls == []


def test_flow_not_found_message_without_http_status_also_maps(tmp_path, monkeypatch):
    """兼容只把 HTTP 404 写在 message 里的 HA 假实现（HAClient 会带 http_status）。"""

    agent, ha, _config, _vendor = build_env(tmp_path)

    def fake_request(method, path, payload=None, *, timeout=None):
        if method in ("GET", "DELETE") and path.startswith(
            "/config/config_entries/options/flow/"
        ):
            raise agent_mod.AgentError(
                f"HA API {method} {path} 失败（HTTP 404）：Invalid flow specified",
                502,
                "ha_api_error",
            )
        raise AssertionError(f"unexpected request: {method} {path}")

    monkeypatch.setattr(ha, "request", fake_request)
    with pytest.raises(agent_mod.AgentError) as excinfo:
        agent.poll_options("flow-message-only")
    assert excinfo.value.code == "flow_expired"
    assert agent.cancel_options("flow-message-only") == {
        "ok": True,
        "cancelled": True,
        "already_gone": True,
    }


def test_http_layer_headers_health_status_and_poll_validation(tmp_path):
    agent, _ha, _config, _vendor = build_env(tmp_path)
    server = agent_mod.make_server(agent, "127.0.0.1", 0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{port}"
        with urllib.request.urlopen(base + "/health", timeout=5) as resp:
            assert json.loads(resp.read())["service"] == "vivo-home-agent"
        with urllib.request.urlopen(base + "/status", timeout=5) as resp:
            status = json.loads(resp.read())
            assert status["ok"] is True and status["bridge"]["installed"] is True

        def post(path: str, body: dict, *, header: bool = True):
            req = urllib.request.Request(
                base + path,
                data=json.dumps(body).encode("utf-8"),
                method="POST",
                headers={"Content-Type": "application/json"},
            )
            if header:
                req.add_header("X-Huijian-UI", "1")
            return urllib.request.urlopen(req, timeout=5)

        with pytest.raises(urllib.error.HTTPError) as excinfo:
            post("/enabled", {"enabled": True}, header=False)
        assert excinfo.value.code == 403
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            post("/enabled", {"enabled": "yes"})
        assert excinfo.value.code == 400
        assert json.loads(excinfo.value.read().decode("utf-8"))["code"] == "invalid_enabled"
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            urllib.request.urlopen(base + "/options/poll", timeout=5)
        assert excinfo.value.code == 400
        payload = json.loads(excinfo.value.read().decode("utf-8"))
        assert payload["code"] == "flow_id_required"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_qr_and_flow_helpers_tolerate_alternate_schema_shapes():
    # selector 包裹 multi_select + default 缺失时也能解析。
    schema = {
        "selector": {"multi_select": {"options": ["light.a", "switch.c"]}},
        "name": "deviceList",
    }
    found = agent_mod._find_multi_select(schema)
    assert found is not None
    assert found[0] == "deviceList"
    assert [item["value"] for item in found[1]] == ["light.a", "switch.c"]
    assert found[2] == []
    # HA 版本号门。
    assert agent_mod.version_is_supported("2025.1.0") is True
    assert agent_mod.version_is_supported("2024.12.9") is False
    assert agent_mod.version_is_supported("") is False
    # 四段以上 bridge 版本不能截断成前三段比较。
    assert agent_mod.bridge_version_tuple(VENDOR_VERSION) > agent_mod.bridge_version_tuple(
        "2026.09.22.1"
    )
