"""Huawei ``battery`` service —— 慧尖增量适配器（非上游 2026.11.27 自带）。

把 HA 的 12V 电池*电压*传感器线性估算成 Huawei ``level``（0..100）。
适配器只上报 ``level``；``charging`` / ``alarm`` 没有可靠 HA 来源，暂不填。

contract（可选）
    voltage_min / voltage_max : 0% / 100% 对应的电压，默认 9.5 / 12.6（12V 锂电）
    level_min / level_max : 上报 level 的边界，默认 0 / 100（2OY9 Profile 下限为 1）

注意：这是按电压估算的电量百分比，不是库仑计；不同电芯/负载下会有偏差。
Huawei Profile 的 battery.level 是 int 0..100。
"""

from __future__ import annotations

import logging
import math

from ..models import ServiceRef

_LOGGER = logging.getLogger(__name__)


class BatteryServiceAdapter:
    service_id = "battery"
    aliases = ()

    def validate_service(self, service: ServiceRef) -> None:
        if service.service_type != "battery":
            raise ValueError("battery requires st: battery")
        unknown = set(dict(service.contract)) - {
            "voltage_min", "voltage_max", "level_min", "level_max"
        }
        if unknown:
            raise ValueError(
                f"battery has unsupported contract keys: {', '.join(sorted(unknown))}"
            )
        _limits(service)
        _level_bounds(service)

    def validate_entities(self, entity_ids: tuple[str, ...]) -> None:
        if len(entity_ids) != 1 or not entity_ids[0].startswith("sensor."):
            raise ValueError("battery requires exactly one sensor entity")

    async def read_state(
        self, hass, service: ServiceRef, entity_ids: tuple[str, ...]
    ) -> dict[str, object]:
        self.validate_service(service)
        self.validate_entities(entity_ids)
        state = hass.states.get(entity_ids[0])
        if state is None or state.state in {"unknown", "unavailable"}:
            return {}
        try:
            voltage = float(state.state)
        except (TypeError, ValueError, OverflowError):
            return {}
        if not math.isfinite(voltage):
            return {}
        minimum, maximum = _limits(service)
        percent = round((voltage - minimum) * 100 / (maximum - minimum))
        level_min, level_max = _level_bounds(service)
        percent = max(level_min, min(level_max, int(percent)))
        return {"level": percent}

    async def apply_command(
        self,
        hass,
        service: ServiceRef,
        entity_ids: tuple[str, ...],
        payload: dict[str, object],
    ) -> None:
        # battery 在 Profile 里是只读（R）；云端不会下发可写字段。
        return


ADAPTER = BatteryServiceAdapter()


def _limits(service: ServiceRef) -> tuple[float, float]:
    minimum = service.contract_value("voltage_min", 9.5)
    maximum = service.contract_value("voltage_max", 12.6)
    if any(
        isinstance(value, bool) or not isinstance(value, (int, float))
        for value in (minimum, maximum)
    ):
        raise ValueError("battery contract voltage_min/voltage_max must be numeric")
    minimum = float(minimum)
    maximum = float(maximum)
    if not math.isfinite(minimum) or not math.isfinite(maximum) or minimum >= maximum:
        raise ValueError("battery contract requires finite voltage_min < voltage_max")
    return minimum, maximum


def _level_bounds(service: ServiceRef) -> tuple[int, int]:
    bounds: list[int] = []
    for key, default in (("level_min", 0), ("level_max", 100)):
        value = service.contract_value(key, default)
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"battery contract {key} must be an integer")
        if not 0 <= value <= 100:
            raise ValueError("battery contract level bounds must be within 0..100")
        bounds.append(value)
    low, high = bounds
    if low >= high:
        raise ValueError("battery contract requires level_min < level_max")
    return low, high
