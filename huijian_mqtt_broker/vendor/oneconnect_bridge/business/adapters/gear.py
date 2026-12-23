"""Huawei ``switchSpeed`` / ``torque`` —— 慧尖增量适配器（非上游 2026.11.27 自带）。

Profile 这两个服务都用 ``action`` 枚举 0..9（1档..10档）；HA 是 0..100% 的
number 实体（慧尖集成的 speed / strength）。这里按线性档位换算：
  * 上报：percent -> round(percent / 100 * max_gear)
  * 下发：gear -> round(gear / max_gear * 100)

contract（可选）
    max_gear : 最高档，默认 9（0..9 共 10 档）
"""

from __future__ import annotations

import math

from ..models import ServiceRef


class GearServiceAdapter:
    service_id = "switchSpeed"
    aliases = ("torque",)

    def validate_service(self, service: ServiceRef) -> None:
        if service.service_type != "action":
            raise ValueError("switchSpeed/torque requires st: action")
        unknown = set(dict(service.contract)) - {"max_gear"}
        if unknown:
            raise ValueError(
                f"{service.service_id} has unsupported contract keys: {', '.join(sorted(unknown))}"
            )
        _max_gear(service)

    def validate_entities(self, entity_ids: tuple[str, ...]) -> None:
        if len(entity_ids) != 1 or not entity_ids[0].startswith("number."):
            raise ValueError("switchSpeed/torque requires exactly one number entity")

    async def read_state(
        self, hass, service: ServiceRef, entity_ids: tuple[str, ...]
    ) -> dict[str, object]:
        self.validate_service(service)
        self.validate_entities(entity_ids)
        state = hass.states.get(entity_ids[0])
        if state is None or state.state in {"unknown", "unavailable"}:
            return {}
        try:
            percent = float(state.state)
        except (TypeError, ValueError, OverflowError):
            return {}
        if not math.isfinite(percent) or not 0 <= percent <= 100:
            return {}
        maximum = _max_gear(service)
        gear = round(percent * maximum / 100)
        return {"action": max(0, min(maximum, int(gear)))}

    async def apply_command(
        self,
        hass,
        service: ServiceRef,
        entity_ids: tuple[str, ...],
        payload: dict[str, object],
    ) -> None:
        self.validate_service(service)
        self.validate_entities(entity_ids)
        raw = payload.get("action")
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            return
        if isinstance(raw, float) and (not math.isfinite(raw) or not raw.is_integer()):
            return
        gear = int(raw)
        maximum = _max_gear(service)
        if not 0 <= gear <= maximum:
            return
        percent = max(0, min(100, round(gear * 100 / maximum)))
        await hass.services.async_call(
            "number",
            "set_value",
            {"entity_id": entity_ids[0], "value": percent},
            blocking=True,
        )


ADAPTER = GearServiceAdapter()


def _max_gear(service: ServiceRef) -> int:
    value = service.contract_value("max_gear", 9)
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 100:
        raise ValueError("gear contract max_gear must be an integer within 1..100")
    return value
