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
import hashlib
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

try:  # 加载项镜像同时带 apple_home_agent（独立 stdlib WebSocket 客户端）
    from apple_home_agent import ws_command
except Exception:  # pragma: no cover - 独立部署/测试时允许缺失
    ws_command = None  # type: ignore[assignment]

try:  # 加载项镜像 requirements.txt 里装了 PyYAML
    import yaml
except ImportError:  # pragma: no cover - 仅在依赖缺失时走到
    yaml = None  # type: ignore[assignment]

LOGGER = logging.getLogger("huijian.oneconnect")

BRIDGE_DOMAIN = "oneconnect_bridge"
WINDOW_DOMAIN = "window_controller_gateway"
# Bridge 代码指纹：只比对会影响运行的文件（Python/JSON/YAML），不比对 README/LICENSE
# 等文档；同 manifest 版本号也可能因为慧尖补丁不同而指纹不同。
BRIDGE_DIGEST_SUFFIXES = (".py", ".json", ".yaml", ".yml")
MIN_HA_VERSION = "2026.10.0"
_MIN_HA_VERSION_TUPLE = (2026, 10, 0)
MAX_CHILDREN_PER_GATEWAY = 64

# 本页生成的子设备键前缀。只有这个前缀的键归「华为智慧生活」页管理；
# mapping.yaml 里手工写的条目（包括默认示例灯泡）原样保留。
MANAGED_KEY_PREFIX = "huijian_opener_"

# 映射身份索引（助手侧 sidecar）。mapping.yaml 由 Bridge 读取，格式不能动；
# 重命名后的反向查找只保存在助手 data_dir，不写入 Bridge 映射文件。
IDENTITY_INDEX_FILENAME = "oneconnect_bridge_identity.json"
IDENTITY_INDEX_VERSION = 1

# 可选物模型。9MY5 是华为为 Home Assistant 构建的专属物模型：注册字段由
# Bridge 用固定默认值补齐（subProdId=00 / manu=002 / protType=6 / setupType=0），
# 面板也只有 leftAction + opener 两个服务，是与 Home Assistant 对齐的形态。
#
# 2026-12-24 实测结论：2R8R / 2QKP / 2OY9 这类第三方 OEM 物模型虽然能注册成功、
# 设备也能在华为智慧生活里看到，但它们的官方 H5 控制面板在
#   isActive = travel.length != 0 && mode.mode != 0 && switch.on != 0
# 不成立时会盖一层 mask 拦截全部操作；同时 battery / switchSpeed / torque 等
# 附加服务各自有 OEM 语义（电量估算、档位、行程），与慧尖 HA 实体并不等价，
# 实测「电池和其他 HA 参数都不对」。这些自定义物模型已下架。
#
# 2ACW/2C5R 的 Profile 缺 accessType/uriInfo 等目录字段，Bridge 虽注册成功但
# 智慧生活 App 不展示（2026-12-24 实测），不要再加回。
#
# 2OY9「杜亚外开窗」：02C OEM Profile（HARD + uriInfo），H5 面板的启用条件是
#   isActive = travel.length != 0 && mode.mode != 0 && switch.on != 0
# 缺少 switch/mode/travel 时页面盖 mask。这里给这三项建 virtual 服务（值由
# 本地虚拟适配器提供、不影响真实 cover）；battery / switchSpeed / torque 等
# 与 HA 语义不等价的参数不声明，避免“参数不对”。
DEFAULT_TRAVEL_LENGTH = 500
DEFAULT_PRODUCT_MODEL = "9MY5"
PRODUCT_MODELS: dict[str, dict[str, Any]] = {
    "9MY5": {
        "label": "智控窗帘",
        "note": "以窗帘暴露 · 华为 HA 专属物模型，控制/位置最稳",
        "exposure": "窗帘",
        "verified": True,
        "product": {
            "prod_id": "9MY5",
            "device_type": "01C",
        },
        "action_sid": "leftAction",
        "opener_contract": None,
        "features": (),
    },
    "2OY9": {
        "label": "杜亚外开窗",
        "note": "以开窗器 02C 暴露 · 开/关/停 + 位置 + 10档速度/力度 + 电量（实验）",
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
        "opener_contract": {"invert": False},  # Profile: 100=全开，与 HA 0=关/100=开同向
        "features": (),
        "virtual_services": [
            {"st": "switch", "sid": "switch", "virtual": {"on": 1}},
            {"st": "mode", "sid": "mode", "virtual": {"mode": 1}},
            {
                "st": "travel",
                "sid": "travel",
                "virtual": {"length": DEFAULT_TRAVEL_LENGTH,
                            "setLength": DEFAULT_TRAVEL_LENGTH},
            },
        ],
        # 可选的真实 HA 关联实体：速度/力度 10 档（App 10 档 = 10%..100%），
        # 电池按电压估算 level（1..100）。找不到关联实体时不声明该服务。
        "related_services": [
            {
                "st": "action",
                "sid": "switchSpeed",
                "entity_key": "speed_entity_id",
                "contract": {"levels": 10, "min_percent": 10},
            },
            {
                "st": "action",
                "sid": "torque",
                "entity_key": "strength_entity_id",
                "contract": {"levels": 10, "min_percent": 10},
            },
            {
                "st": "battery",
                "sid": "battery",
                "entity_key": "battery_entity_id",
                "contract": {
                    "voltage_min": 9.5,
                    "voltage_max": 12.6,
                    "level_min": 1,
                },
            },
        ],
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


def _reload_error_message(message: str) -> str:
    """Bridge 旧代码不认识新 contract 时给出可操作的升级提示。"""
    if "mapping_reload_failed" in (message or ""):
        return (
            message
            + "（OneConnect Bridge 已安装副本可能落后于加载项：请在「连接状态」点"
            "「同步内置 Bridge 补丁」，再重启 Home Assistant）"
        )
    return message


_VIRTUAL_INTERFACE_TOKENS = (
    "docker", "hassio", "tailscale", "veth", "br-", "virbr", "podman",
    "flannel", "cni", "wg", "zt", "loopback", "dummy",
)


def _extract_interface_options(schema: Any) -> list[dict[str, str]]:
    """从 OneConnect Bridge config_flow 的 data_schema 中取 interface_ip 选项。"""
    if not isinstance(schema, list):
        return []
    result: list[dict[str, str]] = []
    seen: set[str] = set()
    for field in schema:
        if not isinstance(field, dict) or field.get("name") != "interface_ip":
            continue
        for option in field.get("options") or []:
            if isinstance(option, (list, tuple)) and len(option) >= 2:
                value, label = option[0], option[1]
            elif isinstance(option, dict):
                value = option.get("value")
                label = option.get("label") or value
            else:
                continue
            if value is None or str(value) in seen:
                continue
            seen.add(str(value))
            result.append({"value": str(value), "label": str(label or value)})
    return result


def _recommend_interface(options: list[dict[str, str]]) -> str:
    """从 HA 的 IPv4 网卡列表里推荐一个给华为 App 配对的局域网接口。"""
    if not options:
        return ""

    def score(option: dict[str, str]) -> int:
        value = str(option.get("value") or "")
        label = str(option.get("label") or "").lower()
        if any(token in label for token in _VIRTUAL_INTERFACE_TOKENS):
            return 100
        if value.startswith(("127.", "172.17.", "172.30.")):
            return 90
        rank = 0
        if value.startswith("192.168."):
            rank -= 5
        if label.split(" — ", 1)[0].startswith(("enp", "eth", "eno", "ens", "wlan", "wlp", "bond")):
            rank -= 3
        return rank

    return str(min(options, key=score).get("value") or "")


def _pairing_from_notifications(
    serial: str, notifications: Any
) -> dict[str, str] | None:
    """从 HA 持久通知里取 OneConnect Bridge 的配对 PIN。"""
    if not isinstance(notifications, list) or not serial:
        return None
    wanted = f"{BRIDGE_DOMAIN}_{serial}_pairing"
    for notification in notifications:
        if not isinstance(notification, dict):
            continue
        notification_id = str(notification.get("notification_id") or "")
        if notification_id and notification_id != wanted:
            continue
        message = str(notification.get("message") or "")
        match = re.search(r"PIN\s*[：:]\s*\**\s*(\d{4,8})", message, re.IGNORECASE)
        if not match:
            continue
        return {
            "pin": match.group(1),
            "title": str(notification.get("title") or "OneConnect Bridge pairing"),
            "notification_id": notification_id,
            "expires_hint": "约 5 分钟",
        }
    return None


def _interface_default(schema: Any) -> str:
    if not isinstance(schema, list):
        return ""
    for field in schema:
        if isinstance(field, dict) and field.get("name") == "interface_ip":
            default = field.get("default")
            return str(default) if default is not None else ""
    return ""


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
    travel_length: Any = None,
    speed_entity_id: str | None = None,
    strength_entity_id: str | None = None,
    battery_entity_id: str | None = None,
) -> dict[str, Any]:
    """OneConnect Bridge mapping.yaml 的一个 children 条目（9MY5 / 2OY9）。"""

    spec = PRODUCT_MODELS.get(model)
    if spec is None:
        raise ValueError(f"unsupported product model: {model!r}")
    # 9MY5 leftAction / 2OY9 action 枚举都是 0=关 1=开 2=停；Bridge 的 action
    # 默认契约是 0=开 1=关，必须显式覆盖。不带 battery / switchSpeed / torque /
    # openStatus 等私有语义服务（实测值不对，且多服务 OEM 的 H5 会因缺辅状态上 mask）。
    action_contract: dict[str, Any] = {"commands": {0: "close", 1: "open", 2: "stop"}}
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
    for raw_virtual in spec.get("virtual_services", []):
        virtual_values = dict(raw_virtual["virtual"])
        if raw_virtual["sid"] == "travel":
            length = _resolve_travel_length(travel_length)
            virtual_values["length"] = length
            virtual_values["setLength"] = length
        services.append(
            {
                "st": raw_virtual["st"],
                "sid": raw_virtual["sid"],
                "contract": {"virtual": virtual_values},
            }
        )
        bindings.append(
            {"sid": raw_virtual["sid"], "entities": [entity_id]}
        )
    related = {
        "speed_entity_id": speed_entity_id,
        "strength_entity_id": strength_entity_id,
        "battery_entity_id": battery_entity_id,
    }
    for raw_related in spec.get("related_services", []):
        linked_entity = related.get(raw_related["entity_key"])
        if not linked_entity:
            continue
        related_service: dict[str, Any] = {
            "st": raw_related["st"],
            "sid": raw_related["sid"],
        }
        related_contract = dict(raw_related.get("contract") or {})
        if related_contract:
            related_service["contract"] = related_contract
        services.append(related_service)
        bindings.append(
            {"sid": raw_related["sid"], "entities": [linked_entity]}
        )
    product["services"] = services
    return {
        "product": product,
        "bindings": bindings,
    }


def _resolve_travel_length(value: Any) -> int:
    """2OY9 H5 的 travel.length 必须 >0；默认 500，可用户在 Web 中修改。"""
    if value is None or value == "":
        return DEFAULT_TRAVEL_LENGTH
    if isinstance(value, bool):
        raise ValueError("travel_length 必须是 1..5000 的整数（毫米）")
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("travel_length 必须是 1..5000 的整数（毫米）") from exc
    if not number.is_integer():
        raise ValueError("travel_length 必须是 1..5000 的整数（毫米）")
    result = int(number)
    if not 1 <= result <= 5000:
        raise ValueError("travel_length 必须是 1..5000 的整数（毫米）")
    return result


def managed_child_key(device_sn: str) -> str:
    safe = re.sub(r"[^a-z0-9]", "", str(device_sn).lower())
    return f"{MANAGED_KEY_PREFIX}{safe}"


def _managed_child_key_matches_device(child_key: str, device_sn: str) -> bool:
    """Whether a mapping key belongs to this opener's managed key namespace.

    The Web used ``<base>_2`` for the second open window with the same serial,
    so a duplicate created after an HA entity_id rename must still be recognized
    as the same physical device.  Only the exact base or a numeric collision
    suffix counts; arbitrary manual keys are not hijacked.
    """

    base = managed_child_key(device_sn)
    if child_key == base:
        return True
    if not child_key.startswith(base + "_"):
        return False
    suffix = child_key[len(base) + 1:]
    return bool(suffix) and suffix.isdigit()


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
        if hvac_modes:
            usable_on_modes = [
                str(mode).strip()
                for mode in hvac_modes
                if isinstance(mode, str)
                and mode.strip()
                and mode.strip() not in {"off", "unknown", "unavailable"}
            ]
            # 首选 cool 保持旧行为；其余常见可开机模式按可使用性兜底。
            # 绝不能把 "off" 当 on_mode：Bridge 的 switch 打开时会直接发
            # set_hvac_mode(off)，用户点"开"反而关机。
            preferred = next(
                (mode for mode in ("cool", "heat", "heat_cool", "auto", "dry", "fan_only")
                 if mode in usable_on_modes),
                None,
            )
            on_mode = preferred or (usable_on_modes[0] if usable_on_modes else "")
            if not on_mode:
                raise ValueError("该空调没有可用的开机模式（只支持 off），无法生成开关映射")
        else:
            on_mode = "cool"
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


def _identity_from_registry_entity(entity: dict[str, Any]) -> dict[str, Any] | None:
    """从 HA 实体注册表条目提取稳定身份（entity_id 是其中会变的一项）。"""

    entity_id = str(entity.get("entity_id") or "")
    if not entity_id or "." not in entity_id:
        return None
    return {
        "entity_id": entity_id,
        "domain": entity_id.split(".", 1)[0],
        "platform": str(entity.get("platform") or ""),
        "unique_id": str(entity.get("unique_id") or ""),
        "device_id": str(entity.get("device_id") or ""),
    }


def _identity_from_overview_device(device: dict[str, Any]) -> dict[str, Any] | None:
    """ha_overview 没带 unique_id 时的兜底身份；至少保留 device_id。"""

    entity_id = str(device.get("entity_id") or "")
    if not entity_id or "." not in entity_id:
        return None
    return {
        "entity_id": entity_id,
        "domain": str(device.get("domain") or entity_id.split(".", 1)[0]),
        "platform": "",
        "unique_id": "",
        "device_id": str(device.get("device_id") or ""),
    }


def _identity_has_stable_key(identity: dict[str, Any]) -> bool:
    platform = str(identity.get("platform") or "")
    unique_id = str(identity.get("unique_id") or "")
    return bool((platform and unique_id) or str(identity.get("device_id") or ""))


def _resolve_identity_entity_id(
    identity: dict[str, Any],
    registry: list[dict[str, Any]],
    registry_by_id: dict[str, dict[str, Any]],
) -> str | None:
    """按稳定身份反查当前 entity_id；找不到（被删/身份失效）返回 None。"""

    if not isinstance(identity, dict):
        return None
    platform = str(identity.get("platform") or "")
    unique_id = str(identity.get("unique_id") or "")
    if platform and unique_id:
        for entry in registry:
            if entry.get("platform") != platform:
                continue
            if str(entry.get("unique_id") or "") != unique_id:
                continue
            entity_id = str(entry.get("entity_id") or "")
            return entity_id or None
        return None
    device_id = str(identity.get("device_id") or "")
    domain = str(identity.get("domain") or "")
    if device_id and domain:
        for entry in registry:
            if str(entry.get("device_id") or "") != device_id:
                continue
            entity_id = str(entry.get("entity_id") or "")
            if entity_id.startswith(domain + "."):
                return entity_id or None
        return None
    original = str(identity.get("entity_id") or "")
    if original and original in registry_by_id:
        return original
    return None


def _related_entity_suffix_for_sid(sid: str) -> str | None:
    """2OY9 关联服务 sid -> HA 实体 unique_id 后缀（speed/strength/battery）。"""

    for spec in PRODUCT_MODELS.values():
        for related in spec.get("related_services") or []:
            if str(related.get("sid") or "") != sid:
                continue
            entity_key = str(related.get("entity_key") or "")
            if entity_key.endswith("_entity_id"):
                return entity_key[: -len("_entity_id")]
    return None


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
        self.restart_marker_path = self.data_dir / "oneconnect_bridge_restart_pending.json"
        self._lock = threading.RLock()

    # ---- 等待重启标记（跨页面刷新保留提示） --------------------------------

    def _restart_pending(self) -> dict[str, Any] | None:
        try:
            value = json.loads(self.restart_marker_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        if not isinstance(value, dict):
            return None
        return {
            "action": str(value.get("action") or "update"),
            "version": str(value.get("version") or ""),
            "at": value.get("at") if isinstance(value.get("at"), (int, float)) else None,
        }

    def _set_restart_pending(self, action: str, version: str) -> None:
        try:
            atomic_write_text(
                self.restart_marker_path,
                json.dumps(
                    {"action": action, "version": version, "at": time.time()},
                    ensure_ascii=False,
                ) + "\n",
            )
        except OSError:
            LOGGER.warning("写入 OneConnect Bridge 待重启标记失败（不影响本次文件同步）", exc_info=True)

    def ack_restart(self) -> dict[str, Any]:
        try:
            self.restart_marker_path.unlink()
        except FileNotFoundError:
            pass
        except OSError as exc:
            raise AgentError(f"清除重启提示失败：{exc}", 500, "restart_ack_failed") from exc
        return {"ok": True, "cleared": not self.restart_marker_path.exists()}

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

    # ---- 映射身份索引（sidecar，不动 Bridge 的 mapping.yaml 格式） ---------

    def _identity_index_path(self) -> Path:
        return self.data_dir / IDENTITY_INDEX_FILENAME

    def _empty_identity_index(self) -> dict[str, Any]:
        return {"version": IDENTITY_INDEX_VERSION, "gateways": {}}

    def _load_identity_index(self) -> dict[str, Any]:
        path = self._identity_index_path()
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return self._empty_identity_index()
        if not isinstance(value, dict):
            return self._empty_identity_index()
        raw_gateways = value.get("gateways")
        if not isinstance(raw_gateways, dict):
            return self._empty_identity_index()
        gateways: dict[str, Any] = {}
        for serial, children in raw_gateways.items():
            if not isinstance(children, dict):
                continue
            clean_children: dict[str, Any] = {}
            for key, entry in children.items():
                if not isinstance(entry, dict):
                    continue
                raw_entities = entry.get("entities")
                if not isinstance(raw_entities, dict):
                    continue
                entities = {
                    str(entity_id): dict(identity)
                    for entity_id, identity in raw_entities.items()
                    if isinstance(identity, dict)
                }
                if not entities:
                    continue
                clean_children[str(key)] = {"entities": entities}
            if clean_children:
                gateways[str(serial)] = clean_children
        return {"version": IDENTITY_INDEX_VERSION, "gateways": gateways}

    def _save_identity_index(self, index: dict[str, Any]) -> None:
        try:
            self.data_dir.mkdir(parents=True, exist_ok=True)
            atomic_write_text(
                self._identity_index_path(),
                json.dumps(index, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                0o600,
            )
        except OSError:
            # 身份索引只是兼容/防重复映射的辅助数据；写失败不能让已落盘的
            # mapping.yaml 回滚，但必须留痕，下一次读取还能靠 entity_id 降级。
            LOGGER.warning("写入 OneConnect 映射身份索引失败（不影响本次映射）", exc_info=True)

    def _merge_identity_entries(
        self, serial: str, updates: dict[str, dict[str, Any]]
    ) -> None:
        if not serial or not updates:
            return
        with self._lock:
            index = self._load_identity_index()
            gateways = index.setdefault("gateways", {})
            children = gateways.get(serial)
            if not isinstance(children, dict):
                children = {}
                gateways[serial] = children
            changed = False
            for key, entities in updates.items():
                if not isinstance(entities, dict) or not entities:
                    continue
                entry = children.get(key)
                if not isinstance(entry, dict):
                    entry = {}
                existing = entry.get("entities")
                merged = dict(existing) if isinstance(existing, dict) else {}
                for mapped_entity_id, identity in entities.items():
                    if not isinstance(identity, dict):
                        continue
                    previous = merged.get(mapped_entity_id)
                    if isinstance(previous, dict) and (
                        _identity_has_stable_key(previous)
                        or not _identity_has_stable_key(identity)
                    ):
                        continue
                    merged[str(mapped_entity_id)] = dict(identity)
                    changed = True
                if merged:
                    entry["entities"] = merged
                    children[str(key)] = entry
            if changed:
                self._save_identity_index(index)

    def _remove_identity_entry(self, serial: str, key: str) -> None:
        if not serial or not key:
            return
        with self._lock:
            index = self._load_identity_index()
            gateways = index.get("gateways")
            if not isinstance(gateways, dict):
                return
            children = gateways.get(serial)
            if not isinstance(children, dict) or key not in children:
                return
            del children[key]
            if not children:
                gateways.pop(serial, None)
            self._save_identity_index(index)

    def _opener_base_for_child(
        self, child_key: str, registry: list[dict[str, Any]]
    ) -> str | None:
        """由 child_key 的 device_sn 找到当前慧尖 cover 的 unique_id 前缀。"""

        if not child_key.startswith(MANAGED_KEY_PREFIX):
            return None
        for entity in registry:
            if entity.get("platform") != WINDOW_DOMAIN:
                continue
            unique_id = str(entity.get("unique_id") or "")
            if not unique_id.endswith("_cover"):
                continue
            base = unique_id[: -len("_cover")]
            _gateway_sn, separator, device_sn = base.rpartition("_")
            if separator and _managed_child_key_matches_device(child_key, device_sn):
                return base
        return None

    def _collect_child_identities(
        self,
        child: dict[str, Any],
        registry: list[dict[str, Any]],
        registry_by_id: dict[str, dict[str, Any]],
        stored_entities: dict[str, Any],
    ) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
        """收集一个 child 各绑定实体的身份；返回 (全部已知, 本次新推断)。"""

        bindings = child.get("bindings") if isinstance(child.get("bindings"), list) else []
        raw_entities = [
            str(item)
            for item in (child.get("entities") or [])
            if isinstance(item, str) and item
        ]
        identities: dict[str, dict[str, Any]] = {}
        inferred: dict[str, dict[str, Any]] = {}
        opener_base = self._opener_base_for_child(str(child.get("key") or ""), registry)
        for raw_entity_id in raw_entities:
            stored = stored_entities.get(raw_entity_id)
            if isinstance(stored, dict):
                identities[raw_entity_id] = stored
                continue
            registry_entry = registry_by_id.get(raw_entity_id)
            if registry_entry is not None:
                identity = _identity_from_registry_entity(registry_entry)
                if identity is not None:
                    identities[raw_entity_id] = identity
                    inferred[raw_entity_id] = identity
                    continue
            if not opener_base:
                continue
            # 旧映射没有 sidecar：绑定里的旧 entity_id 已不在注册表。对慧尖
            # 设备可按 device_sn + 服务 sid 推导当前 unique_id（含 2OY9 的
            # switchSpeed/torque/battery），从而在升级后也能发现过期绑定。
            sids: list[str] = []
            for binding in bindings:
                if not isinstance(binding, dict):
                    continue
                if raw_entity_id not in (binding.get("entities") or []):
                    continue
                sid = str(binding.get("sid") or "")
                if sid and sid not in sids:
                    sids.append(sid)
            targets: list[str] = []
            for sid in sids:
                suffix = _related_entity_suffix_for_sid(sid)
                target = f"{opener_base}_{suffix}" if suffix else f"{opener_base}_cover"
                if target not in targets:
                    targets.append(target)
            if not targets:
                targets.append(f"{opener_base}_cover")
            for target in targets:
                for candidate in registry:
                    if candidate.get("platform") != WINDOW_DOMAIN:
                        continue
                    if str(candidate.get("unique_id") or "") != target:
                        continue
                    identity = _identity_from_registry_entity(candidate)
                    if identity is not None:
                        identities[raw_entity_id] = identity
                        inferred[raw_entity_id] = identity
                    break
                if raw_entity_id in identities:
                    break
        return identities, inferred

    def _decorate_child_identities(
        self,
        child: dict[str, Any],
        registry: list[dict[str, Any]],
        registry_by_id: dict[str, dict[str, Any]],
        stored_entities: dict[str, Any],
    ) -> None:
        """把当前 entity_id 与过期明细挂到 child 上（只读，不写映射文件）。"""

        identities, _inferred = self._collect_child_identities(
            child, registry, registry_by_id, stored_entities
        )
        raw_entities = [
            str(item)
            for item in (child.get("entities") or [])
            if isinstance(item, str) and item
        ]
        bindings = child.get("bindings") if isinstance(child.get("bindings"), list) else []
        resolved: list[str] = []
        stale: list[dict[str, Any]] = []
        seen: set[tuple[str, str, str | None]] = set()
        registry_available = bool(registry)
        for raw_entity_id in raw_entities:
            identity = identities.get(raw_entity_id)
            if not isinstance(identity, dict):
                continue
            current = (
                _resolve_identity_entity_id(identity, registry, registry_by_id)
                if registry_available
                else None
            )
            if current and current not in resolved:
                resolved.append(current)
            if not registry_available:
                continue
            if not _identity_has_stable_key(identity):
                continue
            if current == raw_entity_id:
                continue
            matched_sids: list[str] = []
            for binding in bindings:
                if not isinstance(binding, dict):
                    continue
                if raw_entity_id not in (binding.get("entities") or []):
                    continue
                matched_sids.append(str(binding.get("sid") or ""))
            for sid in matched_sids or [""]:
                marker = (sid, raw_entity_id, current)
                if marker in seen:
                    continue
                seen.add(marker)
                stale.append(
                    {
                        "sid": sid,
                        "mapped_entity_id": raw_entity_id,
                        "current_entity_id": current,
                    }
                )
        child["resolved_entities"] = resolved
        child["stale"] = bool(stale)
        child["stale_bindings"] = stale

    def _identities_for_plan(
        self,
        key: str,
        plan: dict[str, Any],
        registry: list[dict[str, Any]],
        registry_by_id: dict[str, dict[str, Any]],
    ) -> dict[str, dict[str, Any]]:
        child_plan = plan.get("child") if isinstance(plan.get("child"), dict) else plan
        product = (
            child_plan.get("product") if isinstance(child_plan.get("product"), dict) else {}
        )
        bindings = (
            child_plan.get("bindings") if isinstance(child_plan.get("bindings"), list) else []
        )
        entities: list[str] = []
        bindings_payload: list[dict[str, Any]] = []
        for binding in bindings:
            if not isinstance(binding, dict):
                continue
            raw_entities = binding.get("entities")
            if not isinstance(raw_entities, list):
                continue
            ids = [str(item) for item in raw_entities if isinstance(item, str) and item]
            for entity_id in ids:
                if entity_id not in entities:
                    entities.append(entity_id)
            bindings_payload.append({"sid": str(binding.get("sid") or ""), "entities": ids})
        child = {
            "key": key,
            "product_id": str(product.get("prod_id") or ""),
            "entities": entities,
            "bindings": bindings_payload,
        }
        identities, _inferred = self._collect_child_identities(
            child, registry, registry_by_id, {}
        )
        fallback = plan.get("fallback_identity") or child_plan.get("fallback_identity")
        if isinstance(fallback, dict):
            for entity_id in entities:
                if entity_id not in identities:
                    identity = dict(fallback)
                    identity["entity_id"] = entity_id
                    identities[entity_id] = identity
        return identities

    def _merge_plan_identities(
        self,
        gateway_serial: str,
        key_plans: list[tuple[str, dict[str, Any]]],
        snapshot: dict[str, Any],
    ) -> None:
        registry = snapshot.get("registry") or []
        registry_by_id = {
            str(entry.get("entity_id") or ""): entry
            for entry in registry
            if isinstance(entry, dict) and entry.get("entity_id")
        }
        updates: dict[str, dict[str, Any]] = {}
        for key, plan in key_plans:
            identities = self._identities_for_plan(
                key, plan, registry, registry_by_id
            )
            if identities:
                updates[key] = identities
        if updates:
            self._merge_identity_entries(gateway_serial, updates)

    def _backfill_identity_index(self, snapshot: dict[str, Any]) -> None:
        """把旧版本写入的映射按当前注册表/device_sn 补记身份，便于后续改名识别。"""

        registry = snapshot.get("registry") or []
        if not registry:
            return
        registry_by_id = {
            str(entry.get("entity_id") or ""): entry
            for entry in registry
            if isinstance(entry, dict) and entry.get("entity_id")
        }
        index = snapshot.get("identity_index")
        gateways_index = (
            index.get("gateways") if isinstance(index, dict) else {}
        )
        if not isinstance(gateways_index, dict):
            gateways_index = {}
        updates: dict[str, dict[str, dict[str, Any]]] = {}
        for gateway in snapshot.get("gateways") or []:
            serial = str(gateway.get("serial") or "")
            if not serial:
                continue
            stored_gateway = gateways_index.get(serial)
            if not isinstance(stored_gateway, dict):
                stored_gateway = {}
            for child in gateway.get("children") or []:
                if not isinstance(child, dict):
                    continue
                key = str(child.get("key") or "")
                if not key:
                    continue
                entry = stored_gateway.get(key)
                stored_entities = (
                    entry.get("entities")
                    if isinstance(entry, dict) and isinstance(entry.get("entities"), dict)
                    else {}
                )
                _identities, inferred = self._collect_child_identities(
                    child, registry, registry_by_id, stored_entities
                )
                if inferred:
                    updates.setdefault(serial, {})[key] = inferred
        for serial, children_updates in updates.items():
            self._merge_identity_entries(serial, children_updates)

    # ---- Bridge 安装状态 -------------------------------------------------

    def _manifest(self, directory: Path | None) -> dict[str, Any] | None:
        if directory is None:
            return None
        path = directory / "manifest.json"
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        if not isinstance(value, dict):
            return None
        if value.get("domain") != BRIDGE_DOMAIN:
            return None
        version = value.get("version")
        if not isinstance(version, str) or not version.strip():
            return None
        return value

    def _installed_dir(self) -> Path:
        return self.config_dir / "custom_components" / BRIDGE_DOMAIN

    def _dir_digest(self, directory: Path | None) -> str | None:
        """对运行相关文件做稳定指纹，识别同版本号但补丁不同的已安装 Bridge。"""
        if directory is None or not directory.is_dir():
            return None
        digest = hashlib.sha256()
        found = False
        try:
            paths = sorted(directory.rglob("*"))
        except OSError:
            return None
        for path in paths:
            if not path.is_file():
                continue
            relative = path.relative_to(directory)
            if "__pycache__" in relative.parts:
                continue
            if path.suffix.lower() not in BRIDGE_DIGEST_SUFFIXES:
                continue
            try:
                data = path.read_bytes()
            except OSError:
                return None
            found = True
            digest.update(relative.as_posix().encode("utf-8"))
            digest.update(b"\0")
            digest.update(data)
            digest.update(b"\0")
        return digest.hexdigest() if found else None

    def _vendor_info(self) -> dict[str, Any]:
        manifest = self._manifest(self.vendor_dir)
        if not manifest:
            return {"available": False, "version": None}
        return {
            "available": True,
            "version": str(manifest.get("version") or ""),
            "integration_version": str(manifest.get("version") or ""),
            "digest": self._dir_digest(self.vendor_dir),
        }

    def _bridge_entries(self) -> list[dict[str, Any]]:
        entries: list[dict[str, Any]] = []
        for raw in self._read_config_entries():
            if not isinstance(raw, dict) or raw.get("domain") != BRIDGE_DOMAIN:
                continue
            data = raw.get("data") if isinstance(raw.get("data"), dict) else {}
            options = raw.get("options") if isinstance(raw.get("options"), dict) else {}
            serial = str(data.get("serial") or raw.get("title") or raw.get("unique_id") or "")
            entries.append(
                {
                    "entry_id": str(raw.get("entry_id") or ""),
                    "title": str(raw.get("title") or serial),
                    "serial": serial,
                    "disabled": bool(raw.get("disabled_by")),
                    "interface_ip": str(
                        options.get("interface_ip") or data.get("interface_ip") or ""
                    ),
                }
            )
        return entries

    def _config_flow_handlers(self) -> list[str] | None:
        """返回 HA 当前可用的 config flow handler 列表；读不到返回 None。"""
        try:
            handlers = self.ha.request(
                "GET", "/config/config_entries/flow_handlers", timeout=15
            )
        except AgentError:
            return None
        if not isinstance(handlers, list):
            return None
        return [str(item) for item in handlers if isinstance(item, str)]

    # ---- 配对 PIN（经 HA WebSocket 读 persistent notification） -----------

    def _pairing_notifications(self) -> list[dict[str, Any]]:
        if ws_command is None or not isinstance(self.ha, HAClient):
            return []
        try:
            result = ws_command(
                self.ha.base_url,
                self.ha.token,
                {"type": "persistent_notification/get"},
                timeout=8.0,
            )
        except Exception as exc:  # noqa: BLE001 - 明确区分“读取失败”和“无通知”
            raise AgentError(
                "读取 HA 配对通知失败：无法连接 HA WebSocket 或认证/协议异常",
                502,
                "pairing_notifications_unavailable",
            ) from exc
        return [item for item in result if isinstance(item, dict)] if isinstance(result, list) else []

    def refresh_pairing(self, entry_id: Any, reload: bool = False) -> dict[str, Any]:
        if not isinstance(entry_id, str) or not entry_id:
            raise AgentError("缺少 entry_id")
        entry = self._entry_by_id(entry_id)
        if reload:
            self._require_mutation_allowed()
            try:
                self.ha.request(
                    "POST",
                    f"/config/config_entries/entry/{entry_id}/reload",
                    timeout=60,
                )
            except AgentError as exc:
                raise AgentError(
                    f"重新发起 OneConnect Bridge 配对失败：{exc.message}",
                    502,
                    "pairing_reload_failed",
                ) from exc
            time.sleep(1.2)
        pairing = _pairing_from_notifications(
            str(entry.get("serial") or ""), self._pairing_notifications()
        )
        if reload and not pairing:
            for _ in range(8):
                time.sleep(0.5)
                pairing = _pairing_from_notifications(
                    str(entry.get("serial") or ""), self._pairing_notifications()
                )
                if pairing:
                    break
        return {
            "ok": True,
            "entry_id": entry_id,
            "pairing": pairing,
            "pairing_available": bool(pairing),
        }

    # ---- 修改父网关网卡（HA options flow） --------------------------------

    def start_interface_options(self, entry_id: Any) -> dict[str, Any]:
        if not isinstance(entry_id, str) or not entry_id:
            raise AgentError("缺少 entry_id")
        self._require_mutation_allowed()
        self._entry_by_id(entry_id)
        try:
            result = self.ha.request(
                "POST",
                "/config/config_entries/options/flow",
                {"handler": entry_id},
                timeout=30,
            )
        except AgentError as exc:
            raise AgentError(
                f"启动父网关网卡编辑失败：{exc.message}", 502, "options_flow_failed"
            ) from exc
        if not isinstance(result, dict) or result.get("type") != "form" or not result.get("flow_id"):
            raise AgentError(
                f"HA 未返回 OneConnect Bridge 网卡选项：{result!r}",
                502,
                "options_flow_failed",
            )
        options = _extract_interface_options(result.get("data_schema"))
        if not options:
            self.cancel_options_flow(result.get("flow_id"))
            raise AgentError("HA 主机没有可用的 IPv4 局域网接口", 409, "no_interface")
        return {
            "ok": True,
            "entry_id": entry_id,
            "flow_id": str(result["flow_id"]),
            "step_id": str(result.get("step_id") or "init"),
            "options": options,
            "current": _interface_default(result.get("data_schema")),
        }

    def save_interface_options(self, flow_id: Any, interface_ip: Any) -> dict[str, Any]:
        self._require_mutation_allowed()
        if not isinstance(flow_id, str) or not flow_id:
            raise AgentError("缺少 flow_id")
        if not isinstance(interface_ip, str) or not interface_ip.strip():
            raise AgentError("请选择 IPv4 网卡")
        try:
            result = self.ha.request(
                "POST",
                f"/config/config_entries/options/flow/{flow_id}",
                {"interface_ip": interface_ip.strip()},
                timeout=30,
            )
        except AgentError as exc:
            raise AgentError(
                f"保存 OneConnect Bridge 网卡失败：{exc.message}",
                502,
                "options_flow_failed",
            ) from exc
        if isinstance(result, dict) and result.get("errors"):
            raise AgentError(
                f"保存 OneConnect Bridge 网卡失败：{result['errors']}",
                400,
                "options_flow_invalid",
            )
        if not isinstance(result, dict) or result.get("type") not in ("create_entry", "form", "abort"):
            raise AgentError(
                f"OneConnect Bridge 网卡选项响应异常：{result!r}",
                502,
                "options_flow_failed",
            )
        if result.get("type") == "abort":
            raise AgentError(
                f"OneConnect Bridge 网卡选项流程已中止：{result.get('reason')}",
                409,
                "options_flow_aborted",
            )
        return {"ok": True, "saved": True, "interface_ip": interface_ip.strip()}

    def cancel_options_flow(self, flow_id: Any) -> dict[str, Any]:
        if not isinstance(flow_id, str) or not flow_id:
            return {"ok": True, "cancelled": False}
        try:
            self.ha.request(
                "DELETE", f"/config/config_entries/options/flow/{flow_id}", timeout=10
            )
            return {"ok": True, "cancelled": True}
        except AgentError:
            return {"ok": True, "cancelled": False}

    # ---- 在 Web 里一键添加 OneConnect Bridge 集成 --------------------------

    def prepare_bridge_integration(self) -> dict[str, Any]:
        """调用 HA config flow 生成 OneConnect Bridge 条目表单（不创建条目）。"""
        self._require_mutation_allowed()
        existing = self._bridge_entries()
        if existing:
            raise AgentError(
                "OneConnect Bridge 集成已存在，无需重复添加", 409, "already_configured"
            )
        handlers = self._config_flow_handlers()
        if handlers is not None and BRIDGE_DOMAIN not in handlers:
            raise AgentError(
                "Home Assistant 还没有加载 OneConnect Bridge（config flow handler 不可用）。"
                "刚安装/同步 Bridge 后必须先完整重启 Home Assistant，再回来点「一键添加」。",
                409,
                "bridge_not_loaded",
            )
        try:
            flow = self.ha.request(
                "POST",
                "/config/config_entries/flow",
                {"handler": BRIDGE_DOMAIN},
                timeout=30,
            )
        except AgentError as exc:
            if "Invalid handler specified" in exc.message or "HTTP 404" in exc.message:
                raise AgentError(
                    "Home Assistant 还没有加载 OneConnect Bridge（config flow handler 不可用）。"
                    "刚安装/同步 Bridge 后必须先完整重启 Home Assistant，再回来点「一键添加」。",
                    409,
                    "bridge_not_loaded",
                ) from exc
            raise AgentError(
                f"启动 OneConnect Bridge 配置流程失败：{exc.message}",
                502,
                "integration_flow_failed",
            ) from exc
        if not isinstance(flow, dict) or flow.get("type") != "form" or not flow.get("flow_id"):
            raise AgentError(
                f"HA 未返回 OneConnect Bridge 配置表单：{flow!r}",
                502,
                "integration_flow_failed",
            )
        options = _extract_interface_options(flow.get("data_schema"))
        if not options:
            self._abort_integration_flow(flow.get("flow_id"))
            raise AgentError(
                "HA 主机没有可用的 IPv4 局域网接口，OneConnect Bridge 无法启动配对",
                409,
                "no_interface",
            )
        return {
            "ok": True,
            "flow_id": str(flow["flow_id"]),
            "step_id": str(flow.get("step_id") or "user"),
            "options": options,
            "recommended": _recommend_interface(options),
        }

    def _abort_integration_flow(self, flow_id: Any) -> bool:
        if not isinstance(flow_id, str) or not flow_id:
            return False
        try:
            self.ha.request(
                "DELETE", f"/config/config_entries/flow/{flow_id}", timeout=10
            )
            return True
        except AgentError:
            return False

    def complete_bridge_integration(self, flow_id: Any, interface_ip: Any) -> dict[str, Any]:
        """提交 interface_ip，完成 config flow 并创建 OneConnect Bridge 父网关条目。"""
        self._require_mutation_allowed()
        if not isinstance(flow_id, str) or not flow_id:
            raise AgentError("缺少配置流程 ID，请重新发起添加", 400, "flow_id_required")
        if not isinstance(interface_ip, str) or not interface_ip.strip():
            raise AgentError("请选择要与手机同一局域网的 IPv4 网卡", 400, "interface_required")
        interface_ip = interface_ip.strip()
        if self._bridge_entries():
            self._abort_integration_flow(flow_id)
            raise AgentError(
                "OneConnect Bridge 集成已存在，本次配置流程已取消", 409, "already_configured"
            )
        try:
            response = self.ha.request(
                "POST",
                f"/config/config_entries/flow/{flow_id}",
                {"interface_ip": interface_ip},
                timeout=30,
            )
        except AgentError as exc:
            raise AgentError(
                f"添加 OneConnect Bridge 集成失败：{exc.message}",
                502,
                "integration_flow_failed",
            ) from exc
        if not isinstance(response, dict):
            raise AgentError(
                f"HA 配置流程返回异常：{response!r}", 502, "integration_flow_failed"
            )
        if response.get("type") == "form":
            errors = response.get("errors") or {}
            raise AgentError(
                f"OneConnect Bridge 配置未通过：{errors or response}",
                400,
                "integration_flow_invalid",
            )
        if response.get("type") != "create_entry":
            raise AgentError(
                f"OneConnect Bridge 配置未创建条目：{response!r}",
                502,
                "integration_flow_failed",
            )
        entries = self._bridge_entries()
        for _ in range(10):
            if entries:
                break
            time.sleep(0.2)
            entries = self._bridge_entries()
        result = response.get("result") if isinstance(response.get("result"), dict) else {}
        created = entries[-1] if entries else {}
        return {
            "ok": True,
            "created": True,
            "entry_id": str(created.get("entry_id") or result.get("entry_id") or ""),
            "title": str(created.get("title") or response.get("title") or ""),
            "interface_ip": interface_ip,
            "entries": entries,
        }

    def cancel_bridge_flow(self, flow_id: Any) -> dict[str, Any]:
        """关闭弹窗时清理尚未完成的 config flow。"""
        cancelled = self._abort_integration_flow(flow_id)
        return {"ok": True, "cancelled": cancelled}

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
        identity_index: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        serial = entry["serial"]
        store_dir = self.config_dir / ".storage" / BRIDGE_DOMAIN / "gateways" / serial
        mapping_path = store_dir / "mapping.yaml"
        result: dict[str, Any] = {
            "entry_id": entry["entry_id"],
            "title": entry["title"],
            "serial": serial,
            "disabled": entry["disabled"],
            "interface_ip": entry.get("interface_ip") or "",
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
            binary_value = binary_state.get("state")
            if binary_value in ("on", "off"):
                result["online"] = binary_value == "on"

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
        identity_gateways = (
            identity_index.get("gateways") if isinstance(identity_index, dict) else {}
        )
        stored_children = (
            identity_gateways.get(serial)
            if isinstance(identity_gateways, dict)
            else {}
        )
        if not isinstance(stored_children, dict):
            stored_children = {}
        registry_by_id = {
            str(entity.get("entity_id") or ""): entity
            for entity in registry
            if isinstance(entity, dict) and entity.get("entity_id")
        }
        children: list[dict[str, Any]] = []
        mapped: set[str] = set()
        for key, child in data["children"].items():
            if not isinstance(child, dict):
                continue
            product = child.get("product") if isinstance(child.get("product"), dict) else {}
            entities: list[str] = []
            bindings_payload: list[dict[str, Any]] = []
            bindings = child.get("bindings")
            if isinstance(bindings, list):
                for binding in bindings:
                    if not isinstance(binding, dict):
                        continue
                    raw_entities = binding.get("entities")
                    if isinstance(raw_entities, list):
                        ids = [str(e) for e in raw_entities if isinstance(e, str)]
                        entities.extend(ids)
                        bindings_payload.append(
                            {"sid": str(binding.get("sid") or ""), "entities": ids}
                        )
            deduped = list(dict.fromkeys(entities))
            mapped.update(deduped)
            child_payload = {
                "key": str(key),
                "product_id": str(product.get("prod_id") or ""),
                "friendly_name": str(product.get("friendly_name") or ""),
                "entities": deduped,
                "bindings": bindings_payload,
                "managed": str(key).startswith("huijian_"),
            }
            stored_entry = stored_children.get(key)
            stored_entities = (
                stored_entry.get("entities")
                if isinstance(stored_entry, dict)
                and isinstance(stored_entry.get("entities"), dict)
                else {}
            )
            self._decorate_child_identities(
                child_payload, registry, registry_by_id, stored_entities
            )
            children.append(child_payload)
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
        identity_index = self._load_identity_index()
        gateways = [
            self._gateway_payload(entry, registry, states, identity_index)
            for entry in entries
        ]
        return {
            "registry": registry,
            "states": states,
            "registry_error": registry_error,
            "states_error": states_error,
            "version": version,
            "version_ok": version_is_supported(version),
            "gateways": gateways,
            "identity_index": identity_index,
        }

    def _openers_from(
        self, registry: list[dict[str, Any]], states: dict[str, dict[str, Any]],
        gateways: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        mapped: dict[str, list[dict[str, Any]]] = {}
        for gateway in gateways:
            for child in gateway.get("children", []):
                entry = {
                    "entry_id": gateway["entry_id"],
                    "serial": gateway["serial"],
                    "key": child["key"],
                    "product_id": child.get("product_id") or "",
                    "stale": bool(child.get("stale")),
                    "stale_bindings": child.get("stale_bindings") or [],
                }
                for entity_id in list(child.get("entities", [])) + list(
                    child.get("resolved_entities", [])
                ):
                    if not isinstance(entity_id, str) or not entity_id:
                        continue
                    bucket = mapped.setdefault(entity_id, [])
                    if any(
                        existing.get("entry_id") == entry["entry_id"]
                        and existing.get("key") == entry["key"]
                        for existing in bucket
                    ):
                        continue
                    bucket.append(dict(entry))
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
            # Existing mapping is normally indexed by the bound entity_id.  That
            # link breaks when HA renames the entity_id: the managed child key
            # (derived from device_sn) still identifies the same physical opener.
            # Surface those children here so the UI disables a duplicate add and
            # the old mapping can be deleted before re-mapping with the new id.
            item_mapped = list(mapped.get(entity_id, []))
            for gateway in gateways:
                for child in gateway.get("children", []):
                    child_key = str(child.get("key") or "")
                    if not _managed_child_key_matches_device(child_key, device_sn):
                        continue
                    if any(
                        existing.get("entry_id") == gateway["entry_id"]
                        and existing.get("key") == child_key
                        for existing in item_mapped
                    ):
                        continue
                    item_mapped.append(
                        {
                            "entry_id": gateway["entry_id"],
                            "serial": gateway["serial"],
                            "key": child_key,
                            "product_id": child.get("product_id") or "",
                            "stale": bool(child.get("stale")),
                            "stale_bindings": child.get("stale_bindings") or [],
                        }
                    )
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
                    "mapped": item_mapped,
                    "mapping_stale": any(
                        bool(existing.get("stale")) for existing in item_mapped
                    ),
                }
            )
        return items

    # ---- 只读 API ---------------------------------------------------------

    def status(self) -> dict[str, Any]:
        snapshot = self._snapshot()
        installed_dir = self._installed_dir()
        installed_manifest = self._manifest(installed_dir)
        installed_version = (
            str(installed_manifest.get("version") or "") if installed_manifest else None
        )
        vendor = self._vendor_info()
        vendor_version = str(vendor.get("version") or "")
        same_version = bool(
            installed_version
            and vendor_version
            and version_tuple(installed_version) == version_tuple(vendor_version)
        )
        vendor_newer = bool(
            installed_version
            and vendor_version
            and version_tuple(vendor_version) > version_tuple(installed_version)
        )
        installed_digest = self._dir_digest(installed_dir) if installed_manifest else None
        vendor_matches_installed = bool(
            installed_digest and vendor.get("digest") and installed_digest == vendor["digest"]
        )
        entries = snapshot["gateways"]
        notifications: list[dict[str, Any]] = []
        pairing_error: str | None = None
        if entries:
            try:
                notifications = self._pairing_notifications()
            except AgentError as exc:
                pairing_error = exc.message
        for entry in entries:
            entry["pairing"] = _pairing_from_notifications(
                str(entry.get("serial") or ""), notifications
            )
        config_flow_ready = True
        config_flow_error: str | None = None
        if installed_manifest is not None and not entries:
            handlers = self._config_flow_handlers()
            if handlers is not None and BRIDGE_DOMAIN not in handlers:
                config_flow_ready = False
                config_flow_error = (
                    "Home Assistant 还没有加载 OneConnect Bridge（config flow handler 不可用）。"
                    "刚安装/同步 Bridge 后必须先完整重启 Home Assistant，再回来刷新本页。"
                )
        return {
            "ok": True,
            "enabled": self.is_enabled(),
            "min_ha_version": MIN_HA_VERSION,
            "ha_version": snapshot["version"],
            "ha_version_ok": snapshot["version_ok"],
            "ha_api_ok": snapshot["states_error"] is None,
            "ha_api_error": snapshot["states_error"],
            "registry_error": snapshot["registry_error"],
            "pairing_error": pairing_error,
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
                "vendor_matches_installed": vendor_matches_installed,
                "update_available": bool(
                    vendor_newer
                    or (
                        same_version
                        and vendor.get("digest")
                        and not vendor_matches_installed
                    )
                ),
                "config_flow_ready": config_flow_ready,
                "config_flow_error": config_flow_error,
                "restart_pending": self._restart_pending(),
                "entries": entries,
            },
        }

    def openers(self) -> dict[str, Any]:
        snapshot = self._snapshot()
        if self.is_enabled():
            # 只读 GET 仍可被直接调用；功能关闭时坚持“开启前不写文件”。
            self._backfill_identity_index(snapshot)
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
        self, entry_id: str, entity_ids: Any, model: Any = None, travel_length: Any = None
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
            new_plan_pairs: list[tuple[str, dict[str, Any]]] = []
            for entity_id in requested:
                item = allowed[entity_id]
                key = managed_child_key(item["device_sn"])
                suffix = 1
                while key in children or key in new_children:
                    suffix += 1
                    key = f"{managed_child_key(item['device_sn'])}_{suffix}"
                try:
                    new_children[key] = build_child_plan(
                        entity_id,
                        item["name"],
                        model,
                        travel_length=travel_length,
                        speed_entity_id=item.get("speed_entity_id"),
                        strength_entity_id=item.get("strength_entity_id"),
                        battery_entity_id=item.get("battery_entity_id"),
                    )
                except ValueError as exc:
                    raise AgentError(str(exc), 400, "plan_invalid") from exc
                new_order.append(key)
                new_plan_pairs.append((key, new_children[key]))
            if len(children) + len(new_children) > MAX_CHILDREN_PER_GATEWAY:
                raise AgentError(
                    f"父网关最多 {MAX_CHILDREN_PER_GATEWAY} 个子设备，当前已有 {len(children)} 个，"
                    f"无法再添加 {len(new_children)} 个",
                    409,
                    "capacity_exceeded",
                )

            # 优先在文件末尾追加文本块（保留原注释/手工条目）；但只有 children
            # 是最后一个顶层键且是非空块映射时才能安全追加。删除最后一个子设备
            # 后 mapping 是 `children: {}`（flow 空映射），直接追加缩进块会变成
            # 非法 YAML；4 空格手工缩进/flow 非空映射也会追加失败。追加后统一
            # 解析校验，失败则退回整份 safe_dump（会丢注释，结果里如实告知）。
            preserve_comments = (
                list(mapping.keys())[-1:] == ["children"]
                and isinstance(children, dict)
                and len(children) > 0
            )
            parsed: Any = None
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
                try:
                    parsed = yaml.safe_load(new_text)
                except Exception:  # noqa: BLE001 - 追加失败则退回整份重写
                    preserve_comments = False
            if not preserve_comments:
                merged = dict(mapping)
                merged["children"] = {**children, **new_children}
                new_text = yaml.safe_dump(
                    merged, allow_unicode=True, sort_keys=False, default_flow_style=False
                )
                parsed = yaml.safe_load(new_text)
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
            self._backfill_identity_index(snapshot)
            self._merge_plan_identities(entry["serial"], new_plan_pairs, snapshot)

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
                    reload_result["error"] = _reload_error_message(exc.message)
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
                entry = {
                    "entry_id": gateway["entry_id"],
                    "serial": gateway["serial"],
                    "key": child["key"],
                    "product_id": child.get("product_id") or "",
                    "stale": bool(child.get("stale")),
                    "stale_bindings": child.get("stale_bindings") or [],
                }
                # 同时索引映射里写入的旧 entity_id 与按稳定身份反查到的当前
                # entity_id：HA 改名后新 ID 也命中旧映射，避免重复新增。
                for entity_id in list(child.get("entities", [])) + list(
                    child.get("resolved_entities", [])
                ):
                    if not isinstance(entity_id, str) or not entity_id:
                        continue
                    bucket = mapped.setdefault(entity_id, [])
                    if any(
                        existing.get("entry_id") == entry["entry_id"]
                        and existing.get("key") == entry["key"]
                        for existing in bucket
                    ):
                        continue
                    bucket.append(dict(entry))
        return mapped

    def ha_devices(self) -> dict[str, Any]:
        """列出全屋目录里可走 Huawei HA 专属物模型的非开窗器设备。"""

        snapshot = self._snapshot()
        if self.is_enabled():
            self._backfill_identity_index(snapshot)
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
            item_mapped = mapped.get(entity_id, [])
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
                    "mapped": item_mapped,
                    "mapping_stale": any(
                        bool(existing.get("stale")) for existing in item_mapped
                    ),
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
                        "fallback_identity": _identity_from_overview_device(device),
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

            # mapping.yaml 已确认删除该子设备：sidecar 里的身份也一并清掉，
            # 否则以后重新添加时会被旧身份误判。
            self._remove_identity_entry(entry["serial"], child_key)

            reload_entity_id = None
            for gateway in snapshot["gateways"]:
                if gateway["entry_id"] == entry_id:
                    reload_entity_id = gateway.get("reload_entity_id")
                    break
            reload_result: dict[str, Any] = {"called": False, "ok": False, "error": None}
            if not reload_entity_id:
                reload_result["error"] = (
                    "未找到「重载子设备配置」按钮实体（父网关可能尚未上线）"
                    "——映射已删除，可在网关上线后点「重载子设备配置」重试"
                )
            else:
                try:
                    self.ha.request(
                        "POST", "/services/button/press", {"entity_id": reload_entity_id}, timeout=90
                    )
                    reload_result["called"] = True
                except AgentError as exc:
                    reload_result["error"] = (
                        _reload_error_message(exc.message)
                        + "；映射已删除，但云端删除未确认，可点「重载子设备配置」重试"
                    )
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
                    # 不能把“按钮返回 200 + 本地探活失败”当成云端已删除。保留
                    # warning 给前端诊断，同时 ok=False 让结果页保持可重试状态。
                    warning = (
                        "已触发重载且服务返回成功；SMB 二次探活失败，无法确认子设备资料已删除："
                        f"{probe_error}"
                    )
                    reload_result["warning"] = warning
                    reload_result["error"] = (
                        "无法确认子设备资料已删除；映射已删除，"
                        "可点「重载子设备配置」重试"
                    )
                else:
                    reload_result["error"] = (
                        "已触发重载，但子设备资料仍存在（可能还在处理中，或云端删除失败）"
                        "；映射已删除，可点「重载子设备配置」重试"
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
        implementation above so its 9MY5 field contract stays explicit.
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
            key_plan_pairs: list[tuple[str, dict[str, Any]]] = []
            for plan in plans:
                base_key = str(plan["base_key"])
                key = base_key
                suffix = 1
                while key in children or key in new_children:
                    suffix += 1
                    key = f"{base_key}_{suffix}"
                new_children[key] = plan["child"]
                new_order.append(key)
                key_plan_pairs.append((key, plan))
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

            # 与 save_mapping 同一判据：空 children（删除最后一个子设备后的
            # `children: {}`）或 flow/缩进不一致时不能追加文本块，退回整份重写。
            preserve_comments = (
                list(mapping.keys())[-1:] == ["children"]
                and isinstance(children, dict)
                and len(children) > 0
            )
            parsed: Any = None
            if preserve_comments:
                snippet = yaml.safe_dump(
                    new_children, allow_unicode=True, sort_keys=False, default_flow_style=False
                )
                new_text = original_text if original_text.endswith("\n") else original_text + "\n"
                new_text += f"\n  # --- 慧尖 Web「华为智慧生活」生成（{comment_label}） ---\n"
                new_text += _indent_yaml_snippet(snippet)
                try:
                    parsed = yaml.safe_load(new_text)
                except Exception:  # noqa: BLE001 - 追加失败则退回整份重写
                    preserve_comments = False
            if not preserve_comments:
                merged = dict(mapping)
                merged["children"] = {**children, **new_children}
                new_text = yaml.safe_dump(
                    merged, allow_unicode=True, sort_keys=False, default_flow_style=False
                )
                parsed = yaml.safe_load(new_text)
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
            self._backfill_identity_index(snapshot)
            self._merge_plan_identities(entry["serial"], key_plan_pairs, snapshot)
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
                    reload_result["error"] = _reload_error_message(exc.message)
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
        if not self.is_enabled():
            raise AgentError(
                "「华为智慧生活」功能当前为关闭状态，请先勾选免责声明并开启", 403, "disabled"
            )
        if not version_is_supported(self._read_ha_version()):
            raise AgentError(
                f"当前 HA 版本低于 {MIN_HA_VERSION}，不开放此功能", 409, "ha_version_too_old"
            )
        with self._lock:
            target = self._installed_dir()
            target_exists = target.exists()
            installed_manifest = self._manifest(target) if target_exists else None
            if target_exists and installed_manifest is not None:
                raise AgentError(
                    "OneConnect Bridge 已存在于 /config/custom_components/oneconnect_bridge，未做覆盖",
                    409,
                    "already_installed",
                )
            vendor_manifest = self._manifest(self.vendor_dir)
            if not vendor_manifest:
                raise AgentError(
                    "本次镜像未内置 OneConnect Bridge 快照，请按页面提示用 HACS 安装",
                    409,
                    "vendor_missing",
                )
            target.parent.mkdir(parents=True, exist_ok=True)
            temporary = target.parent / f".{BRIDGE_DOMAIN}.installing-{os.getpid()}"
            if temporary.exists():
                shutil.rmtree(temporary)
            ignore = shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo")
            repair_backup = None
            if target_exists:
                # 目录存在但 manifest 缺失/损坏不是可用安装。先备份残留目录再
                # 重装修复，打破“状态显示未安装→点击安装却 already_installed”
                # 的页面死路；有效安装仍然绝不覆盖。
                backup_root = self.data_dir / "oneconnect_bridge_backups"
                backup_root.mkdir(parents=True, exist_ok=True)
                stamp = now_stamp()
                repair_backup = backup_root / f"oneconnect_bridge-invalid-{stamp}"
                counter = 1
                while repair_backup.exists():
                    counter += 1
                    repair_backup = (
                        backup_root / f"oneconnect_bridge-invalid-{stamp}-{counter}"
                    )
                try:
                    shutil.copytree(target, repair_backup, ignore=ignore)
                except OSError as exc:
                    raise AgentError(
                        f"备份损坏的 OneConnect Bridge 目录失败：{exc}",
                        500,
                        "install_failed",
                    ) from exc
            retired = target.parent / f".{BRIDGE_DOMAIN}.installing-old-{os.getpid()}"
            if retired.exists():
                shutil.rmtree(retired, ignore_errors=True)
            try:
                shutil.copytree(
                    self.vendor_dir,
                    temporary,
                    ignore=ignore,
                )
                if target_exists:
                    os.replace(target, retired)
                    try:
                        os.replace(temporary, target)
                    except OSError:
                        if not target.exists() and retired.exists():
                            os.replace(retired, target)
                        raise
                    shutil.rmtree(retired, ignore_errors=True)
                else:
                    os.replace(temporary, target)
            except OSError as exc:
                shutil.rmtree(temporary, ignore_errors=True)
                raise AgentError(f"安装 OneConnect Bridge 失败：{exc}", 500, "install_failed") from exc
            try:
                os.chmod(target, 0o755)
            except OSError:
                pass
        LOGGER.info("已从内置副本安装 OneConnect Bridge %s → %s", vendor_manifest.get("version"), target)
        self._set_restart_pending("install", str(vendor_manifest.get("version") or ""))
        return {
            "ok": True,
            "version": str(vendor_manifest.get("version") or ""),
            "installed_to": str(target),
            "repaired_invalid": bool(target_exists and installed_manifest is None),
            "backup": str(repair_backup) if repair_backup else None,
            "restart_required": True,
        }

    def sync_bridge(self, confirm: Any) -> dict[str, Any]:
        """把加载项内置的 Bridge 快照同步到已安装副本（保留 .storage 配对/映射）。"""
        if confirm is not True:
            raise AgentError("同步前需要显式确认（confirm: true）", 400, "confirm_required")
        if not self.is_enabled():
            raise AgentError(
                "「华为智慧生活」功能当前为关闭状态，请先勾选免责声明并开启", 403, "disabled"
            )
        if not version_is_supported(self._read_ha_version()):
            raise AgentError(
                f"当前 HA 版本低于 {MIN_HA_VERSION}，不开放此功能", 409, "ha_version_too_old"
            )
        vendor_manifest = self._manifest(self.vendor_dir)
        if not vendor_manifest:
            raise AgentError(
                "本次镜像未内置 OneConnect Bridge 快照，无法同步", 409, "vendor_missing"
            )
        with self._lock:
            target = self._installed_dir()
            installed_manifest = self._manifest(target)
            if installed_manifest is None:
                if target.exists():
                    raise AgentError(
                        "已安装的 OneConnect Bridge 目录不完整（缺 manifest.json），请先修复或重装",
                        409,
                        "installed_invalid",
                    )
                raise AgentError(
                    "尚未安装 OneConnect Bridge，请先使用「从内置快照安装」", 409, "not_installed"
                )
            installed_version = str(installed_manifest.get("version") or "")
            version = str(vendor_manifest.get("version") or "")
            if installed_version and version_tuple(installed_version) > version_tuple(version):
                raise AgentError(
                    f"已安装的 OneConnect Bridge v{installed_version} 比内置快照 v{version} 更新，"
                    "拒绝自动降级；如需回退请用 HACS 或手动处理",
                    409,
                    "installed_newer",
                )
            vendor_digest = self._dir_digest(self.vendor_dir)
            installed_digest = self._dir_digest(target)
            if not vendor_digest or vendor_digest == installed_digest:
                return {
                    "ok": True,
                    "changed": False,
                    "version": version,
                    "installed_to": str(target),
                    "restart_required": False,
                }

            backup_root = self.data_dir / "oneconnect_bridge_backups"
            backup_root.mkdir(parents=True, exist_ok=True)
            stamp = now_stamp()
            backup = backup_root / f"oneconnect_bridge-{stamp}"
            counter = 1
            while backup.exists():
                counter += 1
                backup = backup_root / f"oneconnect_bridge-{stamp}-{counter}"

            temporary = target.parent / f".{BRIDGE_DOMAIN}.syncing-{os.getpid()}"
            retired = target.parent / f".{BRIDGE_DOMAIN}.old-{os.getpid()}"
            for stale in (temporary, retired):
                if stale.exists():
                    shutil.rmtree(stale, ignore_errors=True)
            ignore = shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo")
            try:
                shutil.copytree(target, backup, ignore=ignore)
                shutil.copytree(self.vendor_dir, temporary, ignore=ignore)
                os.replace(target, retired)
                try:
                    os.replace(temporary, target)
                except OSError:
                    # 新目录换不进去就把旧目录放回原位，避免 Bridge 代码目录丢失
                    os.replace(retired, target)
                    raise
                shutil.rmtree(retired, ignore_errors=True)
            except OSError as exc:
                shutil.rmtree(temporary, ignore_errors=True)
                if retired.exists() and not target.exists():
                    try:
                        os.replace(retired, target)
                    except OSError:
                        pass
                raise AgentError(
                    f"同步 OneConnect Bridge 失败：{exc}", 500, "sync_failed"
                ) from exc
            try:
                os.chmod(target, 0o755)
            except OSError:
                pass
        LOGGER.info(
            "已同步内置 OneConnect Bridge %s → %s（备份 %s）", version, target, backup
        )
        self._set_restart_pending("sync", version)
        return {
            "ok": True,
            "changed": True,
            "version": version,
            "installed_to": str(target),
            "backup": str(backup),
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
            elif path == "/bridge/restart-ack":
                self._send(200, self.agent.ack_restart())
            elif path == "/mapping":
                self._send(
                    200,
                    self.agent.save_mapping(
                        body.get("entry_id"),
                        body.get("entity_ids"),
                        body.get("model"),
                        body.get("travel_length"),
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
            elif path == "/bridge/sync":
                self._send(200, self.agent.sync_bridge(body.get("confirm")))
            elif path == "/integration/flow/start":
                self._send(200, self.agent.prepare_bridge_integration())
            elif path == "/integration/flow/complete":
                self._send(
                    200,
                    self.agent.complete_bridge_integration(
                        body.get("flow_id"), body.get("interface_ip")
                    ),
                )
            elif path == "/integration/flow/cancel":
                self._send(200, self.agent.cancel_bridge_flow(body.get("flow_id")))
            elif path == "/pairing/refresh":
                self._send(
                    200,
                    self.agent.refresh_pairing(
                        body.get("entry_id"), body.get("reload") is True
                    ),
                )
            elif path == "/options/start":
                self._send(200, self.agent.start_interface_options(body.get("entry_id")))
            elif path == "/options/save":
                self._send(
                    200,
                    self.agent.save_interface_options(
                        body.get("flow_id"), body.get("interface_ip")
                    ),
                )
            elif path == "/options/cancel":
                self._send(200, self.agent.cancel_options_flow(body.get("flow_id")))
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
