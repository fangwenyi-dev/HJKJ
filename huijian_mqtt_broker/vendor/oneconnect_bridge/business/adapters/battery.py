"""Huawei ``battery`` service —— 慧尖增量适配器（非上游 2026.11.27 自带）。

把 HA 的 12V 电池*电压*传感器线性估算成 Huawei ``level``（0..100）。
适配器只上报 ``level``；``charging`` / ``alarm`` 没有可靠 HA 来源，暂不填。

contract（可选）
    voltage_min / voltage_max : 0% / 100% 对应的电压，默认 9.5 / 12.6（12V 锂电）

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
        unknown = set(dict(service.contract)) - {"voltage_min", "voltage_max"}
        if unknown:
            raise ValueError(
                f"battery has unsupported contract keys: {', '.join(sorted(unknown))}"
            )
        _limits(service)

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
        percent = max(0, min(100, int(percent)))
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
