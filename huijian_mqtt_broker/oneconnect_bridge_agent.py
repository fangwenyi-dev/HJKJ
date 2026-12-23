#!/usr/bin/env python3
"""慧尖 × OneConnect Bridge 助手服务（跑在加载项容器内，仅监听 127.0.0.1）。

职责边界：
  * 只读 HA 的实体注册表/状态，用来找「慧尖开窗器」cover 实体；
  * 读写 OneConnect Bridge 自己文档化的运行时映射文件
    ``.storage/oneconnect_bridge/gateways/<serial>/mapping.yaml``；
  * 通过 HA Core REST 调 OneConnect Bridge 的「重载子设备配置」按钮；
  * 可选地把随加载项内置的 OneConnect Bridge 快照安装到 HA 配置目录。

不做的事：不碰 LoRa/MQTT/WS/云通道，不替用户配对华为账号，不改 Bridge 源码。
所有写操作都要求本页功能开关已由用户显式打开（默认关闭），并在写前备份映射。
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib import error as urlerror
from urllib import request as urlrequest
from urllib.parse import urlparse

try:  # 加载项镜像 requirements.txt 里装了 PyYAML
    import yaml
except ImportError:  # pragma: no cover - 仅在依赖缺失时走到
    yaml = None  # type: ignore[assignment]

LOGGER = logging.getLogger("huijian.oneconnect")

BRIDGE_DOMAIN = "oneconnect_bridge"
WINDOW_DOMAIN = "window_controller_gateway"
MIN_HA_VERSION = "2026.10.0"
_MIN_HA_VERSION_TUPLE = (2026, 10, 0)
MAX_CHILDREN_PER_GATEWAY = 64

# 本页生成的子设备键前缀。只有这个前缀的键归「华为智慧生活」页管理；
# mapping.yaml 里手工写的条目（包括默认示例灯泡）原样保留。
MANAGED_KEY_PREFIX = "huijian_opener_"

# 可选物模型。9MY5 是华为为 Home Assistant 构建的专属物模型：注册字段由
# Bridge 用固定默认值补齐（subProdId=00 / manu=002 / protType=6 / setupType=0），
# 最不容易被云端拒绝；2R8R 是开窗器物模型（Profile: 02C / fzy / BWN4PYH /
# Mesh），属于自定义物模型，注册字段全部显式写出。它对应华为云目录里已有的
# 第三方产品档案；这里只改我们页面的展示叫法，不改 prodId/manufacturer/model
# （这些字段必须与云测定义一致，否则会注册失败）。
#
# 2R8R 的 protocol_type=6：Profile 写的是 "Mesh"，对应上游 OneConnect SDK
# `IotcProtType.IOTC_PROT_TYPE_BLE_MESH`（enum: 0 INVALID, 1 WIFI, 2 Z_WAVE,
# 3 ZIGBEE, 4 BLE, 5 PLC, 6 BLE_MESH）。是否被华为云投影接受仍以实测为准。
#
# 两个模型的 `opener` 方向不同：
#   * 9MY5 按 Bridge 示例不设 invert（默认 false）；
#   * 2R8R 的 Profile 明确写 target descCh = "100是全开"，与 HA 的 0=关 / 100=开
#     同向，所以显式 invert: false（不能套用 Bridge 文档里那 5 个需 invert:true 的
#     窗帘类 Profile 的结论）。
DEFAULT_PRODUCT_MODEL = "9MY5"
PRODUCT_MODELS: dict[str, dict[str, Any]] = {
    "9MY5": {
        "label": "智控窗帘",
        "note": "以窗帘暴露 · HA 专属，最稳",
        "exposure": "窗帘",
        "verified": True,
        "product": {
            "prod_id": "9MY5",
            "device_type": "01C",
        },
        "action_sid": "leftAction",
        "opener_contract": None,
        "features": (),
        "tilt": False,
    },
    "2R8R": {
        "label": "慧尖内开窗",
        "note": "以开窗器暴露 · 电池/速度/力度/状态",
        "exposure": "开窗器",
        "verified": False,
        "product": {
            "prod_id": "2R8R",
            "sub_prod_id": "00",
            "device_type": "02C",
            "manufacturer": "fzy",
            "model": "BWN4PYH",
            "protocol_type": 6,
            "setup_type": 0,
            "known_fields_only": False,
        },
        "action_sid": "action",
        "opener_contract": {"invert": False},
        "features": ("battery", "switchSpeed", "torque", "openStatus"),
        "tilt": False,
    },
    "2QKP": {
        "label": "慧尖内倒窗",
        "note": "以开窗器暴露 · 支持内倒",
        "exposure": "开窗器",
        "verified": False,
        "product": {
            "prod_id": "2QKP",
            "sub_prod_id": "00",
            "device_type": "02C",
            "manufacturer": "fzy",
            "model": "CB3CPKVH",
            "protocol_type": 1,  # Profile: WiFi -> IotcProtType.IOTC_PROT_TYPE_WIFI
            "setup_type": 0,
            "known_fields_only": False,
        },
        "action_sid": "action",
        "opener_contract": {"invert": False},
        "features": ("switchSpeed", "torque"),
        "tilt": True,
    },
    "2OY9": {
        "label": "杜亚外开窗",
        "note": "以开窗器暴露 · 电池/速度/力度（无状态/内倒）",
        "exposure": "开窗器",
        "verified": False,
        "product": {
            "prod_id": "2OY9",
            "sub_prod_id": "00",
            "device_type": "02C",
            "manufacturer": "012",
            "model": "KC1",
            "protocol_type": 6,  # Profile: Mesh -> IotcProtType.IOTC_PROT_TYPE_BLE_MESH
            "setup_type": 0,
            "known_fields_only": False,
        },
        "action_sid": "action",
        "opener_contract": {"invert": False},
        "features": ("battery", "switchSpeed", "torque"),
        # 保持与现有已安装 Bridge 的 battery 适配器契约兼容（不依赖新增 level_min）；
        # 现行 2OY9 Profile 的 level 下限为 1，正常电压区间换算值都 ≥1。
        "battery_contract": {"voltage_min": 9.5, "voltage_max": 12.6},
        "tilt": False,
    },
}

DEFAULT_HTTP_PORT = 10999
DEFAULT_HA_API = "http://supervisor/core/api"
VENDOR_DIR_DEFAULT = "/usr/share/oneconnect_bridge"
LOCAL_TZ = timezone(timedelta(hours=8))

# 位置能力位：homeassistant.components.cover.CoverEntityFeature.SET_POSITION
COVER_FEATURE_SET_POSITION = 4


class AgentError(Exception):
    """可直接回给前端的业务错误。"""

    def __init__(self, message: str, status: int = 400, code: str = "bad_request") -> None:
        super().__init__(message)
        self.message = message
        self.status = status
        self.code = code


# ---------------------------------------------------------------------------
# 纯工具函数（方便单元测试）
# ---------------------------------------------------------------------------


def version_tuple(version: str) -> tuple[int, ...]:
    """把 HA 版本串（可能带 b1/dev）转成可比较的整数元组。"""

    parts = [int(part) for part in re.findall(r"\d+", str(version or ""))[:3]]
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts)


def version_is_supported(version: str) -> bool:
    if not version:
        return False
    return version_tuple(version) >= _MIN_HA_VERSION_TUPLE


def now_stamp() -> str:
    return datetime.now(LOCAL_TZ).strftime("%Y%m%d-%H%M%S")


def _child_material_exists(store: Path, child_key: str) -> bool:
    """写入/注册等待期的文件探活。

    SMB 上目录被并发删掉会抛 WinError 59，等待型调用可安全当作“不存在”（继续等 / 未确认）；
    删除确认不能用它，否则网络故障会被误判成删除成功——那条路径直接探测并区分 OSError。
    """

    try:
        return (store / "children" / child_key / "material.json").is_file()
    except OSError:
        return False


def find_config_dir(explicit: str | Path | None = None) -> Path:
    candidates: list[str | Path | None] = [
        explicit,
        os.environ.get("ONECONNECT_CONFIG_DIR"),
        "/homeassistant",
        "/config",
    ]
    for candidate in candidates:
        if candidate and Path(candidate).is_dir():
            return Path(candidate)
    return Path(candidates[-1])


def atomic_write_text(path: Path, text: str, mode: int = 0o600) -> None:
    """同目录临时文件 + os.replace，断电不会留下半截文件。"""

    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp-{os.getpid()}-{threading.get_ident()}")
    with open(temporary, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)
        handle.flush()
        try:
            os.fsync(handle.fileno())
        except OSError:
            pass
    os.replace(temporary, path)
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def read_json_with_retry(path: Path) -> Any:
    last_error: Exception | None = None
    for attempt in range(3):
        try:
            return json.loads(path.read_text(encoding="utf-8-sig"))
        except FileNotFoundError as exc:
            raise AgentError(f"未找到 {path.name}", 404, "file_not_found") from exc
        except (OSError, json.JSONDecodeError) as exc:
            last_error = exc
            if attempt < 2:
                time.sleep(0.12)
    raise AgentError(f"读取 {path.name} 失败：{last_error}", 500, "storage_read_failed")


def _indent_yaml_snippet(snippet: str, spaces: int = 2) -> str:
    prefix = " " * spaces
    lines = snippet.splitlines()
    return "\n".join(prefix + line if line.strip() else line for line in lines) + "\n"


def build_child_plan(
    entity_id: str,
    friendly_name: str,
    model: str = DEFAULT_PRODUCT_MODEL,
    *,
    feature_entities: dict[str, str] | None = None,
    tilt_entity: str | None = None,
) -> dict[str, Any]:
    """OneConnect Bridge mapping.yaml 的一个 children 条目（9MY5 / 2R8R / 2QKP / 2OY9）。"""

    spec = PRODUCT_MODELS.get(model)
    if spec is None:
        raise ValueError(f"unsupported product model: {model!r}")
    # 两个模型的 action 枚举都是 0=关 1=开 2=停（2R8R 还有 3-5 的组合动作，
    # 我们只声明基本开关停）。Bridge 的 action 默认契约是 0=开 1=关，必须显式覆盖。
    commands: dict[int, str] = {0: "close", 1: "open", 2: "stop"}
    action_contract: dict[str, Any] = {"commands": commands}
    if spec.get("tilt"):
        if not isinstance(tilt_entity, str) or not tilt_entity.startswith("button."):
            raise ValueError("2QKP (tilt model) requires a tilt button entity")
        commands[102] = "tilt"
        # Upstream action adapter extension: `tilt` role presses this HA button.
        action_contract["tilt_entity"] = tilt_entity
    service_action = {
        "st": "action",
        "sid": spec["action_sid"],
        "contract": action_contract,
    }
    service_opener: dict[str, Any] = {"st": "opener", "sid": "opener"}
    if spec["opener_contract"] is not None:
        service_opener["contract"] = dict(spec["opener_contract"])
    product = dict(spec["product"])
    product["friendly_name"] = friendly_name
    services = [service_action, service_opener]
    bindings = [
        {"sid": spec["action_sid"], "entities": [entity_id]},
        {"sid": "opener", "entities": [entity_id]},
    ]
    feature_entities = feature_entities or {}
    if "battery" in spec["features"] and feature_entities.get("battery"):
        services.append(
            {
                "st": "battery",
                "sid": "battery",
                # 12V 电池电压 -> 0..100 线性估算；可在 mapping 手改量程。
                "contract": dict(
                    spec.get("battery_contract")
                    or {"voltage_min": 9.5, "voltage_max": 12.6}
                ),
            }
        )
        bindings.append({"sid": "battery", "entities": [feature_entities["battery"]]})
    for sid in ("switchSpeed", "torque"):
        if sid in spec["features"] and feature_entities.get(sid):
            services.append({"st": "action", "sid": sid, "contract": {"max_gear": 9}})
            bindings.append({"sid": sid, "entities": [feature_entities[sid]]})
    if "openStatus" in spec["features"] and feature_entities.get("openStatus"):
        services.append(
            {
                "st": "status",
                "sid": "openStatus",
                # 慧尖的状态 sensor 只有 closed/open；内倒态（2）暂无可靠来源。
                "contract": {"states": {"closed": 0, "open": 1}, "fallback": 1},
            }
        )
        bindings.append({"sid": "openStatus", "entities": [feature_entities["openStatus"]]})
    product["services"] = services
    return {
        "product": product,
        "bindings": bindings,
    }


def managed_child_key(device_sn: str) -> str:
    safe = re.sub(r"[^a-z0-9]", "", str(device_sn).lower())
    return f"{MANAGED_KEY_PREFIX}{safe}"


def _sanitize_object_id(entity_id: str) -> str:
    object_id = entity_id.split(".", 1)[-1]
    safe = re.sub(r"[^a-z0-9_]", "_", object_id.lower()).strip("_")
    return (safe or "device")[:80]


def _ha_friendly_name(device: dict[str, Any]) -> str:
    name = str(device.get("name") or device.get("entity_id") or "")
    room = str(device.get("room") or "")
    if room and name and not name.startswith(room):
        return f"{room} {name}"
    return name or str(device.get("entity_id") or "")


def build_ha_child_plan(device: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """把 ha_overview 的一台非开窗器设备映射成 Huawei HA 专属物模型。

    返回 ``(template_id, child_plan)``；模板固定使用华为为 HA 构建的专属物模型
    （9MU7 智控灯泡 / 9MXO 智控空调 / 9MTX 智控断路器），注册字段交给 Bridge 默认补齐。
    """

    domain = str(device.get("domain") or "")
    entity_id = str(device.get("entity_id") or device.get("id") or "")
    if not entity_id or "." not in entity_id:
        raise ValueError("HA 设备缺少 entity_id")
    name = _ha_friendly_name(device)
    if domain == "light":
        services: list[dict[str, Any]] = [{"st": "switch", "sid": "switch"}]
        bindings: list[dict[str, Any]] = [{"sid": "switch", "entities": [entity_id]}]
        if device.get("supports_brightness"):
            services.append(
                {
                    "st": "brightness",
                    "sid": "brightness",
                    "contract": {"min": 1, "max": 100, "step": 1},
                }
            )
            bindings.append({"sid": "brightness", "entities": [entity_id]})
        if device.get("supports_color_temp"):
            services.append({"st": "cct", "sid": "cct"})
            bindings.append({"sid": "cct", "entities": [entity_id]})
        return "9MU7", {
            "product": {
                "prod_id": "9MU7",
                "device_type": "119",
                "friendly_name": name,
                "services": services,
            },
            "bindings": bindings,
        }
    if domain == "climate":
        hvac_modes = device.get("hvac_modes") if isinstance(device.get("hvac_modes"), list) else []
        mode_map = {"cool": 2, "heat": 3, "fan_only": 4}
        mode_values = {
            name_: value
            for name_, value in mode_map.items()
            if not hvac_modes or name_ in hvac_modes
        }
        fan_modes = device.get("fan_modes") if isinstance(device.get("fan_modes"), list) else []
        gear_values: dict[str, int] = {}
        if "auto" in fan_modes:
            gear_values["auto"] = 0
        non_auto = [mode for mode in fan_modes if mode != "auto"]
        if non_auto:
            positions = sorted({round(i * (len(non_auto) - 1) / 2) for i in range(3)})
            for gear, position in zip((1, 2, 3), positions):
                gear_values[str(non_auto[position])] = gear
        on_mode = "cool" if not hvac_modes or "cool" in hvac_modes else str(hvac_modes[0])
        services = [{"st": "switch", "sid": "switch", "contract": {"on_mode": on_mode}}]
        bindings = [{"sid": "switch", "entities": [entity_id]}]
        if mode_values:
            services.append({"st": "mode", "sid": "mode", "contract": {"values": mode_values}})
            bindings.append({"sid": "mode", "entities": [entity_id]})
        services.append({"st": "temperature", "sid": "temperature"})
        bindings.append({"sid": "temperature", "entities": [entity_id]})
        if gear_values:
            services.append(
                {
                    "st": "fan",
                    "sid": "fan",
                    "contract": {"gear_values": gear_values, "direction_enabled": False},
                }
            )
            bindings.append({"sid": "fan", "entities": [entity_id]})
        return "9MXO", {
            "product": {
                "prod_id": "9MXO",
                "device_type": "012",
                "friendly_name": name,
                "services": services,
            },
            "bindings": bindings,
        }
    if domain == "switch":
        return "9MTX", {
            "product": {
                "prod_id": "9MTX",
                "device_type": "211",
                "friendly_name": name,
                "services": [
                    {"st": "switch", "sid": "switch", "contract": {"on_type": "bool"}}
                ],
            },
            "bindings": [{"sid": "switch", "entities": [entity_id]}],
        }
    raise ValueError(f"暂不支持该 HA 设备类型：{domain or 'unknown'}")


def _ha_device_block_reason(device: dict[str, Any]) -> str:
    entity_id = str(device.get("entity_id") or "")
    # 全屋目录里会混入 zigbee2mqtt 的 permit_join 这类系统/配对开关；暴露到华为
    # App 等于把配对窗口放在手机里，容易被误触。默认排除（不是技术不支持）。
    if "permit_join" in entity_id:
        return "Zigbee 配对/系统开关，不通过华为智慧生活暴露"
    return ""


# ---------------------------------------------------------------------------
# HA Core REST 小客户端
# ---------------------------------------------------------------------------


class HAClient:
    def __init__(self, base_url: str, token: str, timeout: float = 30.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token or ""
        self.timeout = timeout

    def request(
        self, method: str, path: str, payload: Any = None, *, timeout: float | None = None
    ) -> Any:
        if not self.token:
            raise AgentError(
                "缺少 HA Core API 凭据（SUPERVISOR_TOKEN）；无法读取状态或触发重载",
                503,
                "ha_api_unavailable",
            )
        url = self.base_url + path
        data = None
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urlrequest.Request(
            url,
            data=data,
            method=method,
            headers={
                "Authorization": f"Bearer {self.token}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
        )
        try:
            with urlrequest.urlopen(req, timeout=timeout or self.timeout) as resp:
                raw = resp.read()
                if not raw:
                    return None
                return json.loads(raw.decode("utf-8"))
        except urlerror.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", "replace")[:400]
            except Exception:  # pragma: no cover - 极端网络错误
                pass
            raise AgentError(
                f"HA API {method} {path} 失败（HTTP {exc.code}）{('：' + detail) if detail else ''}",
                502,
                "ha_api_error",
            ) from exc
        except (urlerror.URLError, TimeoutError, OSError) as exc:
            raise AgentError(
                f"无法连接 HA Core API（{method} {path}）：{exc}", 502, "ha_api_unreachable"
            ) from exc


# ---------------------------------------------------------------------------
# 助手核心
# ---------------------------------------------------------------------------


class OneConnectAgent:
    def __init__(
        self,
        config_dir: Path,
        data_dir: Path,
        *,
        ha: HAClient | None = None,
        vendor_dir: Path | None = None,
        registration_wait: float = 25.0,
    ) -> None:
        self.config_dir = Path(config_dir)
        self.data_dir = Path(data_dir)
        self.ha = ha or HAClient(DEFAULT_HA_API, os.environ.get("SUPERVISOR_TOKEN", ""))
        self.vendor_dir = Path(vendor_dir) if vendor_dir else None
        self.registration_wait = float(registration_wait)
        self.settings_path = self.data_dir / "oneconnect_bridge_ui.json"
        self._lock = threading.RLock()

    # ---- 设置（默认关闭） -------------------------------------------------

    def _load_settings(self) -> dict[str, Any]:
        try:
            value = json.loads(self.settings_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {"enabled": False}
        if not isinstance(value, dict):
            return {"enabled": False}
        return {"enabled": value.get("enabled") is True}

    def is_enabled(self) -> bool:
        return self._load_settings().get("enabled") is True

    def set_enabled(self, enabled: Any) -> dict[str, Any]:
        if not isinstance(enabled, bool):
            raise AgentError("enabled 必须是 true 或 false")
        with self._lock:
            if enabled and not version_is_supported(self._read_ha_version()):
                raise AgentError(
                    f"当前 HA 版本低于 {MIN_HA_VERSION}，不开放此功能", 409, "ha_version_too_old"
                )
            self.data_dir.mkdir(parents=True, exist_ok=True)
            atomic_write_text(
                self.settings_path,
                json.dumps({"enabled": enabled}, ensure_ascii=False, indent=2) + "\n",
                0o600,
            )
        LOGGER.info("华为智慧生活桥接功能开关：%s", "开启" if enabled else "关闭")
        return {"ok": True, "enabled": enabled}

    # ---- HA 事实来源（文件 + REST） --------------------------------------

    def _read_entity_registry(self) -> list[dict[str, Any]]:
        path = self.config_dir / ".storage" / "core.entity_registry"
        if not path.is_file():
            raise AgentError("未找到 HA 实体注册表（core.entity_registry）", 503, "registry_missing")
        data = read_json_with_retry(path)
        entities = ((data or {}).get("data") or {}).get("entities") or []
        return entities if isinstance(entities, list) else []

    def _read_config_entries(self) -> list[dict[str, Any]]:
        path = self.config_dir / ".storage" / "core.config_entries"
        if not path.is_file():
            return []
        data = read_json_with_retry(path)
        entries = ((data or {}).get("data") or {}).get("entries") or []
        return entries if isinstance(entries, list) else []

    def _read_states(self) -> dict[str, dict[str, Any]]:
        raw = self.ha.request("GET", "/states", timeout=15) or []
        states: dict[str, dict[str, Any]] = {}
        if isinstance(raw, list):
            for state in raw:
                if isinstance(state, dict) and isinstance(state.get("entity_id"), str):
                    states[state["entity_id"]] = state
        return states

    def _read_ha_version(self) -> str:
        try:
            config = self.ha.request("GET", "/config", timeout=10) or {}
            if isinstance(config, dict) and config.get("version"):
                return str(config["version"])
        except AgentError:
            pass
        version_file = self.config_dir / ".HA_VERSION"
        try:
            return version_file.read_text(encoding="utf-8").strip()
        except OSError:
            return ""

    # ---- Bridge 安装状态 -------------------------------------------------

    def _manifest(self, directory: Path | None) -> dict[str, Any] | None:
        if directory is None:
            return None
        path = directory / "manifest.json"
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        return value if isinstance(value, dict) else None

    def _installed_dir(self) -> Path:
        return self.config_dir / "custom_components" / BRIDGE_DOMAIN

    def _vendor_info(self) -> dict[str, Any]:
        manifest = self._manifest(self.vendor_dir)
        if not manifest:
            return {"available": False, "version": None}
        return {
            "available": True,
            "version": str(manifest.get("version") or ""),
            "integration_version": str(manifest.get("version") or ""),
        }

    def _bridge_entries(self) -> list[dict[str, Any]]:
        entries: list[dict[str, Any]] = []
        for raw in self._read_config_entries():
            if not isinstance(raw, dict) or raw.get("domain") != BRIDGE_DOMAIN:
                continue
            data = raw.get("data") if isinstance(raw.get("data"), dict) else {}
            serial = str(data.get("serial") or raw.get("title") or raw.get("unique_id") or "")
            entries.append(
                {
                    "entry_id": str(raw.get("entry_id") or ""),
                    "title": str(raw.get("title") or serial),
                    "serial": serial,
                    "disabled": bool(raw.get("disabled_by")),
                }
            )
        return entries

    def _find_state(
        self, registry: list[dict[str, Any]], states: dict[str, dict[str, Any]],
        platform: str, unique_id: str,
    ) -> tuple[str | None, dict[str, Any] | None]:
        for entity in registry:
            if entity.get("platform") != platform:
                continue
            if str(entity.get("unique_id") or "") != unique_id:
                continue
            entity_id = str(entity.get("entity_id") or "")
            return entity_id or None, states.get(entity_id)
        return None, None

    def _gateway_payload(
        self, entry: dict[str, Any], registry: list[dict[str, Any]],
        states: dict[str, dict[str, Any]],
    ) -> dict[str, Any]:
        serial = entry["serial"]
        store_dir = self.config_dir / ".storage" / BRIDGE_DOMAIN / "gateways" / serial
        mapping_path = store_dir / "mapping.yaml"
        result: dict[str, Any] = {
            "entry_id": entry["entry_id"],
            "title": entry["title"],
            "serial": serial,
            "disabled": entry["disabled"],
            "online": None,
            "ha_child_count": None,
            "mapping_ready": False,
            "mapping_error": None,
            "mapping_path": f".storage/{BRIDGE_DOMAIN}/gateways/{serial}/mapping.yaml",
            "reload_entity_id": None,
            "children": [],
            "mapped_entities": [],
        }

        binary_id, binary_state = self._find_state(
            registry, states, BRIDGE_DOMAIN, f"{serial}_online"
        )
        if binary_state is not None:
            result["online"] = binary_state.get("state") == "on"

        count_id, count_state = self._find_state(
            registry, states, BRIDGE_DOMAIN, f"{serial}_child_count"
        )
        if count_state is not None:
            try:
                result["ha_child_count"] = int(count_state.get("state"))
            except (TypeError, ValueError, OverflowError):
                pass

        reload_id, _ = self._find_state(
            registry, states, BRIDGE_DOMAIN, f"{serial}_reload_children"
        )
        result["reload_entity_id"] = reload_id

        if not mapping_path.is_file():
            result["mapping_error"] = "mapping.yaml 尚未生成：请先完成配对并确认 OneConnect Bridge 已加载"
            return result
        try:
            text = mapping_path.read_text(encoding="utf-8-sig")
            data = yaml.safe_load(text) if yaml is not None else None
        except Exception as exc:  # noqa: BLE001 - 展示给用户，不能打挂整个列表
            result["mapping_error"] = f"mapping.yaml 无法解析：{exc}"
            return result
        if not isinstance(data, dict) or not isinstance(data.get("children"), dict):
            result["mapping_error"] = "mapping.yaml 缺少 children 映射"
            return result
        result["mapping_ready"] = True
        if data.get("enabled") is not True:
            result["mapping_error"] = "mapping.yaml 当前为停用状态（enabled: false），重载不会生效"
        children: list[dict[str, Any]] = []
        mapped: set[str] = set()
        for key, child in data["children"].items():
            if not isinstance(child, dict):
                continue
            product = child.get("product") if isinstance(child.get("product"), dict) else {}
            entities: list[str] = []
            bindings = child.get("bindings")
            if isinstance(bindings, list):
                for binding in bindings:
                    if not isinstance(binding, dict):
                        continue
                    raw_entities = binding.get("entities")
                    if isinstance(raw_entities, list):
                        entities.extend(str(e) for e in raw_entities if isinstance(e, str))
            deduped = list(dict.fromkeys(entities))
            mapped.update(deduped)
            children.append(
                {
                    "key": str(key),
                    "product_id": str(product.get("prod_id") or ""),
                    "friendly_name": str(product.get("friendly_name") or ""),
                    "entities": deduped,
                    "managed": str(key).startswith("huijian_"),
                }
            )
        result["children"] = children
        result["mapped_entities"] = sorted(mapped)
        return result

    # ---- 快照 -------------------------------------------------------------

    def _snapshot(self) -> dict[str, Any]:
        registry_error: str | None = None
        registry: list[dict[str, Any]] = []
        try:
            registry = self._read_entity_registry()
        except AgentError as exc:
            registry_error = exc.message
        states_error: str | None = None
        states: dict[str, dict[str, Any]] = {}
        try:
            states = self._read_states()
        except AgentError as exc:
            states_error = exc.message
        version = self._read_ha_version()
        try:
            entries = self._bridge_entries()
        except AgentError as exc:
            entries = []
            registry_error = registry_error or exc.message
        gateways = [self._gateway_payload(entry, registry, states) for entry in entries]
        return {
            "registry": registry,
            "states": states,
            "registry_error": registry_error,
            "states_error": states_error,
            "version": version,
            "version_ok": version_is_supported(version),
            "gateways": gateways,
        }

    def _openers_from(
        self, registry: list[dict[str, Any]], states: dict[str, dict[str, Any]],
        gateways: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        mapped: dict[str, list[dict[str, Any]]] = {}
        for gateway in gateways:
            for child in gateway.get("children", []):
                for entity_id in child.get("entities", []):
                    mapped.setdefault(entity_id, []).append(
                        {
                            "entry_id": gateway["entry_id"],
                            "serial": gateway["serial"],
                            "key": child["key"],
                            "product_id": child.get("product_id") or "",
                        }
                    )
        items: list[dict[str, Any]] = []
        by_unique_id = {
            str(entry.get("unique_id") or ""): entry
            for entry in registry
            if entry.get("platform") == WINDOW_DOMAIN
        }
        for entity in registry:
            if entity.get("platform") != WINDOW_DOMAIN:
                continue
            unique_id = str(entity.get("unique_id") or "")
            entity_id = str(entity.get("entity_id") or "")
            # 只认慧尖集成 + unique_id 后缀 _cover；实体可改名、可换 entity_id 前缀，
            # 这两个判据都不依赖用户起的名字。
            if not unique_id.endswith("_cover") or not entity_id.startswith("cover."):
                continue
            if entity.get("disabled_by"):
                continue
            base = unique_id[: -len("_cover")]
            gateway_sn, separator, device_sn = base.rpartition("_")
            if not separator:
                gateway_sn, device_sn = "", base
            state = states.get(entity_id) or {}
            attributes = state.get("attributes") if isinstance(state.get("attributes"), dict) else {}
            name = (
                attributes.get("friendly_name")
                or entity.get("name")
                or entity.get("original_name")
                or entity.get("object_id_base")
                or entity_id
            )
            position = attributes.get("current_position")
            if isinstance(position, bool) or not isinstance(position, (int, float)):
                position = None
            features = attributes.get("supported_features")
            can_position = isinstance(features, int) and bool(
                features & COVER_FEATURE_SET_POSITION
            )
            def _related(suffix: str) -> str | None:
                linked = by_unique_id.get(f"{base}_{suffix}")
                if not linked or linked.get("disabled_by"):
                    return None
                linked_id = str(linked.get("entity_id") or "")
                return linked_id or None

            # 关联实体全部来自同一慧尖设备（unique_id 前缀相同），不依赖名字。
            tilt_entity_id = _related("a") or _related("wind_lock_tilt")
            speed_entity_id = _related("speed")
            strength_entity_id = _related("strength")
            battery_entity_id = _related("battery")
            status_entity_id = _related("status")
            items.append(
                {
                    "entity_id": entity_id,
                    "unique_id": unique_id,
                    "name": str(name),
                    "gateway_sn": gateway_sn,
                    "device_sn": device_sn,
                    "state": str(state.get("state") or "unknown"),
                    "position": position,
                    "can_position": can_position,
                    "tilt_capable": bool(tilt_entity_id),
                    "tilt_entity_id": tilt_entity_id,
                    "speed_entity_id": speed_entity_id,
                    "strength_entity_id": strength_entity_id,
                    "battery_entity_id": battery_entity_id,
                    "status_entity_id": status_entity_id,
                    "mapped": mapped.get(entity_id, []),
                }
            )
        return items

    # ---- 只读 API ---------------------------------------------------------

    def status(self) -> dict[str, Any]:
        snapshot = self._snapshot()
        installed_manifest = self._manifest(self._installed_dir())
        installed_version = (
            str(installed_manifest.get("version") or "") if installed_manifest else None
        )
        vendor = self._vendor_info()
        return {
            "ok": True,
            "enabled": self.is_enabled(),
            "min_ha_version": MIN_HA_VERSION,
            "ha_version": snapshot["version"],
            "ha_version_ok": snapshot["version_ok"],
            "ha_api_ok": snapshot["states_error"] is None,
            "ha_api_error": snapshot["states_error"],
            "registry_error": snapshot["registry_error"],
            "models": [
                {
                    "id": model_id,
                    "label": spec["label"],
                    "note": spec["note"],
                    "exposure": spec.get("exposure", ""),
                    "verified": spec["verified"],
                }
                for model_id, spec in PRODUCT_MODELS.items()
            ],
            "bridge": {
                "installed": installed_manifest is not None,
                "version": installed_version,
                "vendor_available": vendor["available"],
                "vendor_version": vendor["version"],
                "update_available": bool(
                    installed_version
                    and vendor.get("version")
                    and vendor["version"] != installed_version
                ),
                "entries": snapshot["gateways"],
            },
        }

    def openers(self) -> dict[str, Any]:
        snapshot = self._snapshot()
        items = self._openers_from(snapshot["registry"], snapshot["states"], snapshot["gateways"])
        return {
            "ok": True,
            "items": items,
            "total": len(items),
            "mapped_count": sum(1 for item in items if item["mapped"]),
            "ha_api_ok": snapshot["states_error"] is None,
            "ha_api_error": snapshot["states_error"],
        }

    # ---- 写映射 + 重载 ----------------------------------------------------

    def _gateway_store(self, entry: dict[str, Any]) -> tuple[Path, Path]:
        store = self.config_dir / ".storage" / BRIDGE_DOMAIN / "gateways" / entry["serial"]
        return store, store / "mapping.yaml"

    def _entry_by_id(self, entry_id: str) -> dict[str, Any]:
        if not isinstance(entry_id, str) or not entry_id:
            raise AgentError("缺少 entry_id")
        for entry in self._bridge_entries():
            if entry["entry_id"] == entry_id:
                return entry
        raise AgentError("未找到该 OneConnect Bridge 父网关条目（可能已被删除）", 404, "not_found")

    def _require_mutation_allowed(self) -> None:
        if not self.is_enabled():
            raise AgentError(
                "「华为智慧生活」功能当前为关闭状态，请先勾选免责声明并开启", 403, "disabled"
            )
        if not version_is_supported(self._read_ha_version()):
            raise AgentError(
                f"当前 HA 版本低于 {MIN_HA_VERSION}，不开放此功能", 409, "ha_version_too_old"
            )
        if self._manifest(self._installed_dir()) is None:
            raise AgentError(
                "未检测到 OneConnect Bridge 集成，请先安装 OneConnect Bridge", 409, "bridge_missing"
            )

    def save_mapping(
        self, entry_id: str, entity_ids: Any, model: Any = None
    ) -> dict[str, Any]:
        if not isinstance(entity_ids, list) or not entity_ids or any(
            not isinstance(item, str) or not item for item in entity_ids
        ):
            raise AgentError("entity_ids 必须是非空的实体 ID 字符串列表")
        if model is None:
            model = DEFAULT_PRODUCT_MODEL
        if not isinstance(model, str) or model not in PRODUCT_MODELS:
            raise AgentError(
                f"不支持的物模型：{model!r}（可选：{', '.join(PRODUCT_MODELS)}）",
                400,
                "unknown_model",
            )
        requested = list(dict.fromkeys(entity_ids))
        if len(requested) > MAX_CHILDREN_PER_GATEWAY:
            raise AgentError(f"一次最多选择 {MAX_CHILDREN_PER_GATEWAY} 台开窗器")

        with self._lock:
            self._require_mutation_allowed()
            if yaml is None:
                raise AgentError("助手缺少 PyYAML 依赖，无法读写 mapping.yaml", 500, "no_yaml")
            entry = self._entry_by_id(entry_id)
            snapshot = self._snapshot()
            _, mapping_path = self._gateway_store(entry)
            if not mapping_path.is_file():
                raise AgentError(
                    "mapping.yaml 尚未生成，请先完成配对并确认 OneConnect Bridge 已加载",
                    409,
                    "mapping_missing",
                )
            try:
                original_text = mapping_path.read_text(encoding="utf-8-sig")
                mapping = yaml.safe_load(original_text)
            except Exception as exc:  # noqa: BLE001
                raise AgentError(f"mapping.yaml 无法解析：{exc}", 409, "mapping_invalid") from exc
            if not isinstance(mapping, dict) or not isinstance(mapping.get("children"), dict):
                raise AgentError("mapping.yaml 缺少 children 映射", 409, "mapping_invalid")
            if mapping.get("enabled") is not True:
                raise AgentError(
                    "mapping.yaml 当前是停用状态（enabled: false），请先在 HA 里启用", 409, "mapping_disabled"
                )
            children: dict[str, Any] = mapping["children"]

            openers = self._openers_from(snapshot["registry"], snapshot["states"], snapshot["gateways"])
            allowed = {item["entity_id"]: item for item in openers}
            unknown = [entity_id for entity_id in requested if entity_id not in allowed]
            if unknown:
                raise AgentError(f"不是本机慧尖开窗器实体：{', '.join(unknown)}", 400, "unknown_entity")
            already = []
            for entity_id in requested:
                item = allowed[entity_id]
                if item["mapped"]:
                    already.append(
                        f"{item['name']}（{', '.join(m['key'] for m in item['mapped'])}）"
                    )
            if already:
                raise AgentError(f"这些开窗器已经在映射中，无需重复添加：{'；'.join(already)}", 409, "already_mapped")

            new_children: dict[str, Any] = {}
            new_order: list[str] = []
            for entity_id in requested:
                item = allowed[entity_id]
                key = managed_child_key(item["device_sn"])
                suffix = 1
                while key in children or key in new_children:
                    suffix += 1
                    key = f"{managed_child_key(item['device_sn'])}_{suffix}"
                if model == "2QKP" and not item.get("tilt_entity_id"):
                    raise AgentError(
                        f"{item['name']} 没有内倒按钮（仅 5005 内开内倒机型支持 2QKP）",
                        400,
                        "tilt_required",
                    )
                feature_entities = {
                    "battery": item.get("battery_entity_id"),
                    "switchSpeed": item.get("speed_entity_id"),
                    "torque": item.get("strength_entity_id"),
                    "openStatus": item.get("status_entity_id"),
                }
                try:
                    new_children[key] = build_child_plan(
                        entity_id,
                        item["name"],
                        model,
                        feature_entities=feature_entities,
                        tilt_entity=item.get("tilt_entity_id"),
                    )
                except ValueError as exc:
                    raise AgentError(str(exc), 400, "plan_invalid") from exc
                new_order.append(key)
            if len(children) + len(new_children) > MAX_CHILDREN_PER_GATEWAY:
                raise AgentError(
                    f"父网关最多 {MAX_CHILDREN_PER_GATEWAY} 个子设备，当前已有 {len(children)} 个，"
                    f"无法再添加 {len(new_children)} 个",
                    409,
                    "capacity_exceeded",
                )

            # 优先在文件末尾追加文本块（保留原注释/手工条目）；只有 children 不是
            # 最后一个顶层键时才退回整份 YAML 重写（会丢注释，结果里如实告知）。
            preserve_comments = list(mapping.keys())[-1:] == ["children"]
            if preserve_comments:
                snippet = yaml.safe_dump(
                    new_children, allow_unicode=True, sort_keys=False, default_flow_style=False
                )
                new_text = original_text if original_text.endswith("\n") else original_text + "\n"
                model_label = f"{model} {PRODUCT_MODELS[model]['label']}"
                new_text += (
                    f"\n  # --- 慧尖 Web「华为智慧生活」生成（{model_label}，绑定慧尖 cover） ---\n"
                )
                new_text += _indent_yaml_snippet(snippet)
            else:
                merged = dict(mapping)
                merged["children"] = {**children, **new_children}
                new_text = yaml.safe_dump(
                    merged, allow_unicode=True, sort_keys=False, default_flow_style=False
                )
            try:
                parsed = yaml.safe_load(new_text)
            except Exception as exc:  # noqa: BLE001
                raise AgentError(f"生成的 mapping.yaml 校验失败：{exc}", 500, "mapping_build_failed") from exc
            if not isinstance(parsed, dict) or not all(
                key in (parsed.get("children") or {}) for key in new_order
            ):
                raise AgentError("生成的 mapping.yaml 校验失败（缺少新子设备）", 500, "mapping_build_failed")

            stamp = now_stamp()
            backup = mapping_path.with_name(f"mapping.yaml.bak-{stamp}")
            counter = 1
            while backup.exists():
                counter += 1
                backup = mapping_path.with_name(f"mapping.yaml.bak-{stamp}-{counter}")
            shutil.copy2(mapping_path, backup)
            try:
                atomic_write_text(mapping_path, new_text)
                check = yaml.safe_load(mapping_path.read_text(encoding="utf-8"))
                if not isinstance(check, dict) or not all(
                    key in (check.get("children") or {}) for key in new_order
                ):
                    raise AgentError("写入后的 mapping.yaml 校验失败", 500, "mapping_write_failed")
            except Exception:
                # 写坏/校验失败：用备份还原，宁可这次失败也不能让 Bridge 读到半截映射
                try:
                    atomic_write_text(mapping_path, original_text)
                except OSError:
                    LOGGER.exception("还原 mapping.yaml 失败，备份在 %s", backup)
                raise

            LOGGER.info(
                "已写入 %d 个子设备到 %s（备份 %s）", len(new_order), mapping_path, backup.name
            )

            # 调 Bridge 的「重载子设备配置」按钮；重载注册是异步/需要云端往返的，
            # 所以再轮询 children/<key>/material.json 来确认云端是否真的受理。
            reload_entity_id = None
            for gateway in snapshot["gateways"]:
                if gateway["entry_id"] == entry_id:
                    reload_entity_id = gateway.get("reload_entity_id")
                    break
            reload_result: dict[str, Any] = {"called": False, "ok": False, "error": None, "pending": []}
            if not reload_entity_id:
                reload_result["error"] = (
                    "未找到「重载子设备配置」按钮实体（父网关可能尚未上线）"
                    "——映射已写入，可在网关上线后重试重载"
                )
            else:
                try:
                    self.ha.request(
                        "POST", "/services/button/press", {"entity_id": reload_entity_id}, timeout=90
                    )
                    reload_result["called"] = True
                except AgentError as exc:
                    reload_result["error"] = exc.message
            pending: list[str] = []
            if reload_result["called"]:
                store, _ = self._gateway_store(entry)
                deadline = time.monotonic() + max(0.0, self.registration_wait)
                while True:
                    pending = [
                        key
                        for key in new_order
                        if not _child_material_exists(store, key)
                    ]
                    if not pending or time.monotonic() >= deadline:
                        break
                    time.sleep(0.5)
                reload_result["pending"] = pending
                if not pending:
                    reload_result["ok"] = True
                elif not reload_result["error"]:
                    reload_result["error"] = (
                        "已触发重载，但云端注册尚未确认（可能被华为云拒绝或还在处理中）"
                    )
            notifications: list[dict[str, str]] = []
            try:
                fresh_states = self._read_states()
                for entity_id, state in fresh_states.items():
                    if not entity_id.startswith("persistent_notification."):
                        continue
                    attributes = state.get("attributes") if isinstance(state.get("attributes"), dict) else {}
                    title = str(attributes.get("title") or "")
                    message = str(attributes.get("message") or "")
                    if "OneConnect" in title or "OneConnect" in message or "子设备配置" in title:
                        notifications.append({"title": title, "message": message[:600]})
            except AgentError:
                pass
            ok = bool(reload_result["ok"])
            result = {
                "ok": ok,
                "saved": True,
                "entry_id": entry_id,
                "gateway_serial": entry["serial"],
                "model": model,
                "backup": backup.name,
                "comments_preserved": preserve_comments,
                "added": [
                    {
                        "key": key,
                        "entity_id": requested[index],
                        "name": allowed[requested[index]]["name"],
                    }
                    for index, key in enumerate(new_order)
                ],
                "reload": reload_result,
                "notifications": notifications,
            }
            if not ok:
                result["error"] = reload_result["error"] or "重载未完成"
            return result

    def _ha_overview_devices(self) -> list[dict[str, Any]]:
        overview = self.ha.request(
            "GET", "/window_controller_gateway/ha_overview", timeout=25
        ) or {}
        devices = overview.get("devices") if isinstance(overview, dict) else None
        if not isinstance(devices, list):
            raise AgentError("HA 全屋目录接口没有返回 devices 列表", 502, "ha_overview_invalid")
        return [
            item
            for item in devices
            if isinstance(item, dict)
            and isinstance(item.get("entity_id"), str)
            and "oneconnect_bridge" not in (item.get("platforms") or [])
        ]

    def _mapped_index(self, gateways: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
        mapped: dict[str, list[dict[str, Any]]] = {}
        for gateway in gateways:
            for child in gateway.get("children", []):
                for entity_id in child.get("entities", []):
                    mapped.setdefault(entity_id, []).append(
                        {
                            "entry_id": gateway["entry_id"],
                            "serial": gateway["serial"],
                            "key": child["key"],
                            "product_id": child.get("product_id") or "",
                        }
                    )
        return mapped

    def ha_devices(self) -> dict[str, Any]:
        """列出全屋目录里可走 Huawei HA 专属物模型的非开窗器设备。"""

        snapshot = self._snapshot()
        mapped = self._mapped_index(snapshot["gateways"])
        devices = self._ha_overview_devices()
        items: list[dict[str, Any]] = []
        unsupported: list[dict[str, Any]] = []
        for device in devices:
            entity_id = str(device.get("entity_id") or "")
            domain = str(device.get("domain") or "")
            name = _ha_friendly_name(device)
            room = str(device.get("room") or "")
            block_reason = _ha_device_block_reason(device)
            if block_reason or domain not in {"light", "climate", "switch"}:
                unsupported.append(
                    {
                        "entity_id": entity_id,
                        "name": name,
                        "room": room,
                        "domain": domain,
                        "reason": block_reason or f"暂不支持 {domain or 'unknown'} 类型",
                    }
                )
                continue
            template = {"light": "9MU7", "climate": "9MXO", "switch": "9MTX"}[domain]
            template_label = {"9MU7": "智控灯泡", "9MXO": "智控空调", "9MTX": "智控断路器"}[template]
            items.append(
                {
                    "entity_id": entity_id,
                    "name": name,
                    "room": room,
                    "domain": domain,
                    "type_label": str(device.get("type_label") or ""),
                    "template": template,
                    "template_label": template_label,
                    "online": bool(device.get("online")),
                    "state": str(device.get("mode") or device.get("on") or ""),
                    "warning": "",
                    "mapped": mapped.get(entity_id, []),
                }
            )
        return {
            "ok": True,
            "items": items,
            "unsupported": unsupported,
            "total": len(devices),
            "supported_count": len(items),
            "unsupported_count": len(unsupported),
        }

    def save_ha_mapping(self, entry_id: str, entity_ids: Any) -> dict[str, Any]:
        """把 ha_overview 中支持的非开窗器设备写入 mapping（HA 专属物模型）。"""

        if not isinstance(entity_ids, list) or not entity_ids or any(
            not isinstance(item, str) or not item for item in entity_ids
        ):
            raise AgentError("entity_ids 必须是非空的实体 ID 字符串列表")
        requested = list(dict.fromkeys(entity_ids))
        with self._lock:
            self._require_mutation_allowed()
            snapshot = self._snapshot()
            mapped = self._mapped_index(snapshot["gateways"])
            devices = {str(item.get("entity_id")): item for item in self._ha_overview_devices()}
            plans: list[dict[str, Any]] = []
            templates: dict[str, str] = {}
            for entity_id in requested:
                device = devices.get(entity_id)
                if device is None:
                    raise AgentError(
                        f"不是 HA 全屋目录里的设备：{entity_id}", 400, "unknown_entity"
                    )
                if mapped.get(entity_id):
                    raise AgentError(
                        f"{_ha_friendly_name(device)} 已经在映射中（{mapped[entity_id][0]['key']}）",
                        409,
                        "already_mapped",
                    )
                domain = str(device.get("domain") or "")
                blocked = _ha_device_block_reason(device)
                if blocked:
                    raise AgentError(f"{_ha_friendly_name(device)}：{blocked}", 409, "blocked_device")
                if domain not in {"light", "climate", "switch"}:
                    raise AgentError(
                        f"暂不支持把 {domain or 'unknown'} 类型设备暴露给华为", 400, "unsupported_domain"
                    )
                try:
                    template, child = build_ha_child_plan(device)
                except ValueError as exc:
                    raise AgentError(str(exc), 400, "plan_invalid") from exc
                plans.append(
                    {
                        "base_key": f"huijian_ha_{domain}_{_sanitize_object_id(entity_id)}",
                        "child": child,
                        "entity_id": entity_id,
                        "name": _ha_friendly_name(device),
                        "template": template,
                    }
                )
                templates[entity_id] = template
            return self._commit_child_plans(
                entry_id,
                plans,
                comment_label="HA 设备 → " + "/".join(sorted(set(templates.values()))),
                result_extra={"kind": "ha", "templates": templates},
            )

    def remove_mapping(self, entry_id: str, child_key: str) -> dict[str, Any]:
        """删除子设备映射并重载 Bridge（含手工/其它平台条目；写前备份）。"""

        if not isinstance(child_key, str) or not child_key:
            raise AgentError("缺少要删除的子设备键 child_key")
        child_key = child_key.strip()
        with self._lock:
            self._require_mutation_allowed()
            if yaml is None:
                raise AgentError("助手缺少 PyYAML 依赖，无法读写 mapping.yaml", 500, "no_yaml")
            entry = self._entry_by_id(entry_id)
            snapshot = self._snapshot()
            _, mapping_path = self._gateway_store(entry)
            if not mapping_path.is_file():
                raise AgentError("mapping.yaml 尚未生成", 409, "mapping_missing")
            try:
                original_text = mapping_path.read_text(encoding="utf-8-sig")
                mapping = yaml.safe_load(original_text)
            except Exception as exc:  # noqa: BLE001
                raise AgentError(f"mapping.yaml 无法解析：{exc}", 409, "mapping_invalid") from exc
            if not isinstance(mapping, dict) or not isinstance(mapping.get("children"), dict):
                raise AgentError("mapping.yaml 缺少 children 映射", 409, "mapping_invalid")
            children: dict[str, Any] = mapping["children"]
            if child_key not in children:
                raise AgentError(
                    f"未找到要删除的子设备映射：{child_key}（可能已被删除）", 404, "not_found"
                )

            # 优先按文本块删除（保留原注释/手工条目）；找不到完整块时退回整份 YAML 重写。
            lines = original_text.splitlines(keepends=True)
            target_line = next(
                (i for i, line in enumerate(lines) if line.rstrip("\r\n") == f"  {child_key}:"),
                None,
            )
            new_text = ""
            preserve_comments = False
            if target_line is not None:
                end = target_line + 1
                while end < len(lines):
                    line = lines[end]
                    if line.strip() == "" or line.startswith("    ") or line.startswith("\t"):
                        end += 1
                    else:
                        break
                comment_start = target_line
                cursor = target_line - 1
                while cursor >= 0 and lines[cursor].strip() == "":
                    cursor -= 1
                if cursor >= 0 and lines[cursor].lstrip().startswith("# --- 慧尖 Web"):
                    comment_start = cursor
                candidate = "".join(lines[:comment_start] + lines[end:])
                try:
                    check = yaml.safe_load(candidate)
                except Exception:  # noqa: BLE001
                    check = None
                if isinstance(check, dict) and check.get("children") is None:
                    # 删掉最后一个子设备后 `children:` 会被 YAML 解析成 None，
                    # Bridge 的 load_enabled_mapping 要求它必须是 dict；显式写 {}。
                    candidate_lines = candidate.splitlines(keepends=True)
                    for line_index, line in enumerate(candidate_lines):
                        if line.rstrip("\r\n") == "children:":
                            candidate_lines[line_index] = line.replace(
                                "children:", "children: {}", 1
                            )
                            break
                    candidate = "".join(candidate_lines)
                    try:
                        check = yaml.safe_load(candidate)
                    except Exception:  # noqa: BLE001
                        check = None
                if (
                    isinstance(check, dict)
                    and isinstance(check.get("children"), dict)
                    and child_key not in check["children"]
                ):
                    new_text = candidate
                    preserve_comments = True
            if not preserve_comments:
                merged = dict(mapping)
                merged["children"] = {
                    key: value for key, value in children.items() if key != child_key
                }
                new_text = yaml.safe_dump(
                    merged, allow_unicode=True, sort_keys=False, default_flow_style=False
                )
            try:
                check = yaml.safe_load(new_text)
                if not isinstance(check, dict) or child_key in (check.get("children") or {}):
                    raise ValueError("删除后校验失败")
            except Exception as exc:  # noqa: BLE001
                raise AgentError(f"生成的 mapping.yaml 校验失败：{exc}", 500, "mapping_build_failed") from exc

            stamp = now_stamp()
            backup = mapping_path.with_name(f"mapping.yaml.bak-{stamp}-delete")
            counter = 1
            while backup.exists():
                counter += 1
                backup = mapping_path.with_name(f"mapping.yaml.bak-{stamp}-delete-{counter}")
            shutil.copy2(mapping_path, backup)
            try:
                atomic_write_text(mapping_path, new_text)
                verify = yaml.safe_load(mapping_path.read_text(encoding="utf-8"))
                if not isinstance(verify, dict) or child_key in (verify.get("children") or {}):
                    raise AgentError("写入后的 mapping.yaml 校验失败", 500, "mapping_write_failed")
            except Exception:
                try:
                    atomic_write_text(mapping_path, original_text)
                except OSError:
                    LOGGER.exception("还原 mapping.yaml 失败，备份在 %s", backup)
                raise

            reload_entity_id = None
            for gateway in snapshot["gateways"]:
                if gateway["entry_id"] == entry_id:
                    reload_entity_id = gateway.get("reload_entity_id")
                    break
            reload_result: dict[str, Any] = {"called": False, "ok": False, "error": None}
            if not reload_entity_id:
                reload_result["error"] = (
                    "未找到「重载子设备配置」按钮实体（父网关可能尚未上线）"
                    "——映射已删除，可在网关上线后重试重载"
                )
            else:
                try:
                    self.ha.request(
                        "POST", "/services/button/press", {"entity_id": reload_entity_id}, timeout=90
                    )
                    reload_result["called"] = True
                except AgentError as exc:
                    reload_result["error"] = exc.message
            if reload_result["called"]:
                store, _ = self._gateway_store(entry)
                deadline = time.monotonic() + max(0.0, self.registration_wait)
                removed = False
                probe_error: OSError | None = None
                while True:
                    # 删除确认不能用 _child_material_exists：它把一切 OSError 当“不存在”，
                    # 在 SMB 网络故障时会误报删除成功。这里只把明确的 is_file()=False
                    # 当成已删除；OSError 留给下面按“按钮已成功、二次探活失败”处理。
                    try:
                        removed = not (store / "children" / child_key / "material.json").is_file()
                    except OSError as exc:
                        probe_error = exc
                        break
                    if removed or time.monotonic() >= deadline:
                        break
                    time.sleep(0.5)
                if removed:
                    reload_result["ok"] = True
                elif probe_error is not None:
                    # HA 的 button.press 已成功返回 200（Bridge 重载完成），只是 SMB
                    # 探活遇到共享盘瞬时错误；不要把已完成的删除误报成失败/500。
                    reload_result["ok"] = True
                    reload_result["warning"] = (
                        "已触发重载且服务返回成功；SMB 二次探活失败，无法确认子设备资料已删除："
                        f"{probe_error}"
                    )
                else:
                    reload_result["error"] = (
                        "已触发重载，但子设备资料仍存在（可能还在处理中，或云端删除失败）"
                    )
            notifications: list[dict[str, str]] = []
            try:
                fresh_states = self._read_states()
                for entity_id, state in fresh_states.items():
                    if not entity_id.startswith("persistent_notification."):
                        continue
                    attributes = state.get("attributes") if isinstance(state.get("attributes"), dict) else {}
                    title = str(attributes.get("title") or "")
                    message = str(attributes.get("message") or "")
                    if "OneConnect" in title or "OneConnect" in message or "子设备配置" in title:
                        notifications.append({"title": title, "message": message[:600]})
            except AgentError:
                pass
            ok = bool(reload_result["ok"])
            result = {
                "ok": ok,
                "saved": True,
                "entry_id": entry_id,
                "gateway_serial": entry["serial"],
                "removed": child_key,
                "backup": backup.name,
                "comments_preserved": preserve_comments,
                "reload": reload_result,
                "notifications": notifications,
            }
            if not ok:
                result["error"] = reload_result["error"] or "重载未完成"
            return result

    def _commit_child_plans(
        self,
        entry_id: str,
        plans: list[dict[str, Any]],
        *,
        comment_label: str,
        result_extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Write already-built children plans, backup, reload and wait for registration.

        ``plans`` items: ``{"base_key", "child", "entity_id", "name", "template"?}``.
        Used by the "other HA devices" path; the opener path keeps its dedicated
        implementation above so its 9MY5/2R8R/2QKP field contract stays explicit.
        """

        if not plans:
            raise AgentError("没有要添加的子设备")
        if yaml is None:
            raise AgentError("助手缺少 PyYAML 依赖，无法读写 mapping.yaml", 500, "no_yaml")
        with self._lock:
            self._require_mutation_allowed()
            entry = self._entry_by_id(entry_id)
            snapshot = self._snapshot()
            _, mapping_path = self._gateway_store(entry)
            if not mapping_path.is_file():
                raise AgentError(
                    "mapping.yaml 尚未生成，请先完成配对并确认 OneConnect Bridge 已加载",
                    409,
                    "mapping_missing",
                )
            try:
                original_text = mapping_path.read_text(encoding="utf-8-sig")
                mapping = yaml.safe_load(original_text)
            except Exception as exc:  # noqa: BLE001
                raise AgentError(f"mapping.yaml 无法解析：{exc}", 409, "mapping_invalid") from exc
            if not isinstance(mapping, dict) or not isinstance(mapping.get("children"), dict):
                raise AgentError("mapping.yaml 缺少 children 映射", 409, "mapping_invalid")
            if mapping.get("enabled") is not True:
                raise AgentError(
                    "mapping.yaml 当前是停用状态（enabled: false），请先在 HA 里启用",
                    409,
                    "mapping_disabled",
                )
            children: dict[str, Any] = mapping["children"]

            new_children: dict[str, Any] = {}
            added: list[dict[str, Any]] = []
            new_order: list[str] = []
            for plan in plans:
                base_key = str(plan["base_key"])
                key = base_key
                suffix = 1
                while key in children or key in new_children:
                    suffix += 1
                    key = f"{base_key}_{suffix}"
                new_children[key] = plan["child"]
                new_order.append(key)
                item: dict[str, Any] = {
                    "key": key,
                    "entity_id": plan["entity_id"],
                    "name": plan["name"],
                }
                if plan.get("template"):
                    item["template"] = plan["template"]
                added.append(item)
            if len(children) + len(new_children) > MAX_CHILDREN_PER_GATEWAY:
                raise AgentError(
                    f"父网关最多 {MAX_CHILDREN_PER_GATEWAY} 个子设备，当前已有 {len(children)} 个，"
                    f"无法再添加 {len(new_children)} 个",
                    409,
                    "capacity_exceeded",
                )

            preserve_comments = list(mapping.keys())[-1:] == ["children"]
            if preserve_comments:
                snippet = yaml.safe_dump(
                    new_children, allow_unicode=True, sort_keys=False, default_flow_style=False
                )
                new_text = original_text if original_text.endswith("\n") else original_text + "\n"
                new_text += f"\n  # --- 慧尖 Web「华为智慧生活」生成（{comment_label}） ---\n"
                new_text += _indent_yaml_snippet(snippet)
            else:
                merged = dict(mapping)
                merged["children"] = {**children, **new_children}
                new_text = yaml.safe_dump(
                    merged, allow_unicode=True, sort_keys=False, default_flow_style=False
                )
            try:
                parsed = yaml.safe_load(new_text)
            except Exception as exc:  # noqa: BLE001
                raise AgentError(f"生成的 mapping.yaml 校验失败：{exc}", 500, "mapping_build_failed") from exc
            if not isinstance(parsed, dict) or not all(
                key in (parsed.get("children") or {}) for key in new_order
            ):
                raise AgentError("生成的 mapping.yaml 校验失败（缺少新子设备）", 500, "mapping_build_failed")

            stamp = now_stamp()
            backup = mapping_path.with_name(f"mapping.yaml.bak-{stamp}")
            counter = 1
            while backup.exists():
                counter += 1
                backup = mapping_path.with_name(f"mapping.yaml.bak-{stamp}-{counter}")
            shutil.copy2(mapping_path, backup)
            try:
                atomic_write_text(mapping_path, new_text)
                check = yaml.safe_load(mapping_path.read_text(encoding="utf-8"))
                if not isinstance(check, dict) or not all(
                    key in (check.get("children") or {}) for key in new_order
                ):
                    raise AgentError("写入后的 mapping.yaml 校验失败", 500, "mapping_write_failed")
            except Exception:
                try:
                    atomic_write_text(mapping_path, original_text)
                except OSError:
                    LOGGER.exception("还原 mapping.yaml 失败，备份在 %s", backup)
                raise

            LOGGER.info(
                "已写入 %d 个子设备到 %s（备份 %s）", len(new_order), mapping_path, backup.name
            )
            reload_entity_id = None
            for gateway in snapshot["gateways"]:
                if gateway["entry_id"] == entry_id:
                    reload_entity_id = gateway.get("reload_entity_id")
                    break
            reload_result: dict[str, Any] = {"called": False, "ok": False, "error": None, "pending": []}
            if not reload_entity_id:
                reload_result["error"] = (
                    "未找到「重载子设备配置」按钮实体（父网关可能尚未上线）"
                    "——映射已写入，可在网关上线后重试重载"
                )
            else:
                try:
                    self.ha.request(
                        "POST", "/services/button/press", {"entity_id": reload_entity_id}, timeout=90
                    )
                    reload_result["called"] = True
                except AgentError as exc:
                    reload_result["error"] = exc.message
            pending: list[str] = []
            if reload_result["called"]:
                store, _ = self._gateway_store(entry)
                deadline = time.monotonic() + max(0.0, self.registration_wait)
                while True:
                    pending = [
                        key
                        for key in new_order
                        if not _child_material_exists(store, key)
                    ]
                    if not pending or time.monotonic() >= deadline:
                        break
                    time.sleep(0.5)
                reload_result["pending"] = pending
                if not pending:
                    reload_result["ok"] = True
                elif not reload_result["error"]:
                    reload_result["error"] = (
                        "已触发重载，但云端注册尚未确认（可能被华为云拒绝或还在处理中）"
                    )
            notifications: list[dict[str, str]] = []
            try:
                fresh_states = self._read_states()
                for entity_id, state in fresh_states.items():
                    if not entity_id.startswith("persistent_notification."):
                        continue
                    attributes = state.get("attributes") if isinstance(state.get("attributes"), dict) else {}
                    title = str(attributes.get("title") or "")
                    message = str(attributes.get("message") or "")
                    if "OneConnect" in title or "OneConnect" in message or "子设备配置" in title:
                        notifications.append({"title": title, "message": message[:600]})
            except AgentError:
                pass
            ok = bool(reload_result["ok"])
            result: dict[str, Any] = {
                "ok": ok,
                "saved": True,
                "entry_id": entry_id,
                "gateway_serial": entry["serial"],
                "backup": backup.name,
                "comments_preserved": preserve_comments,
                "added": added,
                "reload": reload_result,
                "notifications": notifications,
            }
            if result_extra:
                result.update(result_extra)
            if not ok:
                result["error"] = reload_result["error"] or "重载未完成"
            return result

    def reload_gateway(self, entry_id: str) -> dict[str, Any]:
        with self._lock:
            self._require_mutation_allowed()
            self._entry_by_id(entry_id)
            snapshot = self._snapshot()
            gateway = next(
                (item for item in snapshot["gateways"] if item["entry_id"] == entry_id), None
            )
            if gateway is None:
                raise AgentError("未找到该父网关了", 404, "not_found")
            reload_entity_id = gateway.get("reload_entity_id")
            if not reload_entity_id:
                raise AgentError(
                    "未找到「重载子设备配置」按钮实体（父网关可能尚未上线）", 409, "reload_unavailable"
                )
            self.ha.request(
                "POST", "/services/button/press", {"entity_id": reload_entity_id}, timeout=90
            )
            return {"ok": True, "entry_id": entry_id, "reload_entity_id": reload_entity_id}

    # ---- 可选内置安装 ------------------------------------------------------

    def install_bridge(self, confirm: Any) -> dict[str, Any]:
        if confirm is not True:
            raise AgentError("安装前需要显式确认（confirm: true）", 400, "confirm_required")
        if not version_is_supported(self._read_ha_version()):
            raise AgentError(
                f"当前 HA 版本低于 {MIN_HA_VERSION}，不开放此功能", 409, "ha_version_too_old"
            )
        vendor_manifest = self._manifest(self.vendor_dir)
        if not vendor_manifest:
            raise AgentError(
                "本次镜像未内置 OneConnect Bridge 快照，请按页面提示用 HACS 安装", 409, "vendor_missing"
            )
        with self._lock:
            target = self._installed_dir()
            if target.exists():
                raise AgentError(
                    "OneConnect Bridge 已存在于 /config/custom_components/oneconnect_bridge，未做覆盖",
                    409,
                    "already_installed",
                )
            target.parent.mkdir(parents=True, exist_ok=True)
            temporary = target.parent / f".{BRIDGE_DOMAIN}.installing-{os.getpid()}"
            if temporary.exists():
                shutil.rmtree(temporary)
            try:
                shutil.copytree(
                    self.vendor_dir,
                    temporary,
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
                )
                os.replace(temporary, target)
            except OSError as exc:
                shutil.rmtree(temporary, ignore_errors=True)
                raise AgentError(f"安装 OneConnect Bridge 失败：{exc}", 500, "install_failed") from exc
            try:
                os.chmod(target, 0o755)
            except OSError:
                pass
        LOGGER.info("已从内置副本安装 OneConnect Bridge %s → %s", vendor_manifest.get("version"), target)
        return {
            "ok": True,
            "version": str(vendor_manifest.get("version") or ""),
            "installed_to": str(target),
            "restart_required": True,
        }


# ---------------------------------------------------------------------------
# HTTP 层
# ---------------------------------------------------------------------------


MAX_BODY_BYTES = 64 * 1024


class _OneConnectHandler(BaseHTTPRequestHandler):
    agent: OneConnectAgent
    server_version = "HuijianOneConnect/1.0"

    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: D401
        LOGGER.debug("%s - %s", self.address_string(), fmt % args)

    def _send(self, status: int, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        try:
            self.wfile.write(raw)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _read_json(self) -> dict[str, Any]:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except (TypeError, ValueError, OverflowError):
            raise AgentError("Content-Length 无效")
        if length <= 0:
            raise AgentError("请求体不能为空")
        if length > MAX_BODY_BYTES:
            raise AgentError("请求体过大", 413, "payload_too_large")
        raw = self.rfile.read(length)
        try:
            value = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise AgentError("请求体必须是 JSON") from exc
        if not isinstance(value, dict):
            raise AgentError("请求体必须是 JSON 对象")
        return value

    def _handler_error(self, exc: AgentError) -> None:
        self._send(exc.status, {"ok": False, "error": exc.message, "code": exc.code})

    def do_GET(self) -> None:  # noqa: N802
        path = urlparse(self.path).path.rstrip("/") or "/"
        try:
            if path == "/health":
                self._send(200, {"ok": True, "service": "oneconnect-agent"})
            elif path == "/status":
                self._send(200, self.agent.status())
            elif path == "/openers":
                self._send(200, self.agent.openers())
            elif path == "/ha_devices":
                self._send(200, self.agent.ha_devices())
            else:
                self._send(404, {"ok": False, "error": "unknown endpoint"})
        except AgentError as exc:
            self._handler_error(exc)
        except Exception as exc:  # noqa: BLE001 - 保持服务活着并把错误回给页面
            LOGGER.exception("GET %s 失败", path)
            self._send(500, {"ok": False, "error": f"助手内部错误：{exc}"})

    def _require_ui_header(self) -> None:
        # 同源页面的自定义请求头：跨站页面发不出自定义头（无 CORS 预检通过），
        # 起到 CSRF 防护作用。不替代 nginx 的 127.0.0.1/172.30.32.0/24 来源限制。
        if self.headers.get("X-Huijian-UI") != "1":
            raise AgentError("forbidden", 403, "forbidden")

    def do_POST(self) -> None:  # noqa: N802
        path = urlparse(self.path).path.rstrip("/") or "/"
        try:
            self._require_ui_header()
            body = self._read_json()
            if path == "/enabled":
                self._send(200, self.agent.set_enabled(body.get("enabled")))
            elif path == "/mapping":
                self._send(
                    200,
                    self.agent.save_mapping(
                        body.get("entry_id"), body.get("entity_ids"), body.get("model")
                    ),
                )
            elif path == "/reload":
                self._send(200, self.agent.reload_gateway(body.get("entry_id")))
            elif path == "/ha_mapping":
                self._send(
                    200, self.agent.save_ha_mapping(body.get("entry_id"), body.get("entity_ids"))
                )
            elif path == "/remove_mapping":
                self._send(
                    200, self.agent.remove_mapping(body.get("entry_id"), body.get("child_key"))
                )
            elif path == "/bridge/install":
                self._send(200, self.agent.install_bridge(body.get("confirm")))
            else:
                self._send(404, {"ok": False, "error": "unknown endpoint"})
        except AgentError as exc:
            self._handler_error(exc)
        except Exception as exc:  # noqa: BLE001
            LOGGER.exception("POST %s 失败", path)
            self._send(500, {"ok": False, "error": f"助手内部错误：{exc}"})


def make_server(agent: OneConnectAgent, host: str, port: int) -> ThreadingHTTPServer:
    handler = type("BoundOneConnectHandler", (_OneConnectHandler,), {"agent": agent})
    server = ThreadingHTTPServer((host, port), handler)
    server.daemon_threads = True
    return server


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except (TypeError, ValueError, OverflowError):
        return default


def build_default_agent() -> OneConnectAgent:
    config_dir = find_config_dir()
    data_dir_env = os.environ.get("ONECONNECT_DATA_DIR")
    if data_dir_env:
        data_dir = Path(data_dir_env)
    elif Path("/data").is_dir():
        data_dir = Path("/data")
    else:
        data_dir = config_dir / ".huijian_oneconnect"
    api_base = os.environ.get("ONECONNECT_HA_API") or DEFAULT_HA_API
    token = os.environ.get("ONECONNECT_HA_TOKEN") or os.environ.get("SUPERVISOR_TOKEN", "")
    vendor_dir = Path(os.environ.get("ONECONNECT_VENDOR_DIR") or VENDOR_DIR_DEFAULT)
    return OneConnectAgent(
        config_dir,
        data_dir,
        ha=HAClient(api_base, token),
        vendor_dir=vendor_dir,
        registration_wait=_env_float("ONECONNECT_REGISTER_WAIT", 25.0),
    )


def main() -> int:
    logging.basicConfig(
        level=os.environ.get("ONECONNECT_LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s [华为智慧生活] %(levelname)s %(message)s",
        stream=sys.stdout,
    )
    agent = build_default_agent()
    host = os.environ.get("ONECONNECT_AGENT_HOST", "127.0.0.1")
    try:
        port = int(os.environ.get("ONECONNECT_AGENT_PORT", DEFAULT_HTTP_PORT))
    except (TypeError, ValueError, OverflowError):
        port = DEFAULT_HTTP_PORT
    try:
        server = make_server(agent, host, port)
    except OSError as exc:
        LOGGER.error("监听 %s:%s 失败：%s", host, port, exc)
        return 1
    LOGGER.info(
        "已启动：http://%s:%s（config=%s，data=%s，vendor=%s）",
        host, port, agent.config_dir, agent.data_dir, agent.vendor_dir,
    )
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
