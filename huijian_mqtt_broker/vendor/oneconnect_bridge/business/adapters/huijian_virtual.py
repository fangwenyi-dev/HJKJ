"""慧尖虚拟辅助服务适配器（非上游自带）。

背景：2OY9 等 OEM 物模型的华为官方 H5 控制面板在
``isActive = travel.length && mode.mode && switch.on`` 不成立时会盖一层
``mask`` 拦截全部操作；但慧尖 HA 里没有设备开关/运行模式/行程这三个
等价实体。本适配器让 mapping 用 ``contract.virtual`` 提供**只读/内存级**
的虚拟字段，仅用于满足 H5 的启用条件，不伪造 battery / speed / torque。

使用方式（mapping.yaml）::

    - st: switch
      sid: switch
      contract:
        virtual: {on: 1}
    bindings:
    - sid: switch
      entities: [cover.xxx]

``virtual`` 是唯一允许的 contract 键；服务类型/服务 ID 仍用 Profile 的
真实值（switch/mode/travel），以便 devInfoSync 和云端 dataSync 对应。

行为：
  * ``read_state`` 返回 contract 的默认虚拟值（首次），之后返回内存里的最新值；
  * ``apply_command`` 只更新已知的虚拟字段（例如 H5 的开关/行程写入），
    不调用任何 HA 服务，也不影响真实 cover；
  * 运行时状态仅保存在进程内存；reload/重启回到 contract 默认值。
"""

from __future__ import annotations

import threading
from typing import Any


class HuijianVirtualServiceAdapter:
    service_id = "huijianVirtual"
    aliases = ()

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._state: dict[tuple[str, str], dict[str, Any]] = {}

    def validate_service(self, service) -> None:
        unknown = set(dict(service.contract)) - {"virtual"}
        if unknown:
            raise ValueError(
                "virtual service has unsupported contract keys: "
                + ", ".join(sorted(unknown))
            )
        virtual = service.contract_value("virtual")
        if not isinstance(virtual, dict) or not virtual:
            raise ValueError("virtual service requires a non-empty contract.virtual mapping")
        for key, value in virtual.items():
            if not isinstance(key, str) or not key:
                raise ValueError("virtual service keys must be non-empty text")
            if not isinstance(value, (bool, int, float, str)):
                raise ValueError(
                    "virtual service values must be scalar (bool/int/float/str)"
                )

    def validate_entities(self, entity_ids: tuple[str, ...]) -> None:
        # 虚拟服务的 binding 只是把它挂到对应子设备上；实体本身不参与读写。
        if len(entity_ids) != 1 or "." not in entity_ids[0]:
            raise ValueError("virtual service requires exactly one bound entity")

    def _ensure_state(self, service, entity_id: str) -> dict[str, Any]:
        key = (service.service_id, entity_id)
        state = self._state.get(key)
        if state is None:
            state = dict(service.contract_value("virtual"))
            self._state[key] = state
        return state

    async def read_state(self, hass, service, entity_ids: tuple[str, ...]) -> dict[str, object]:
        self.validate_service(service)
        self.validate_entities(entity_ids)
        with self._lock:
            return dict(self._ensure_state(service, entity_ids[0]))

    async def apply_command(
        self, hass, service, entity_ids: tuple[str, ...], payload: dict[str, object]
    ) -> None:
        self.validate_service(service)
        self.validate_entities(entity_ids)
        if not isinstance(payload, dict):
            return
        with self._lock:
            state = self._ensure_state(service, entity_ids[0])
            for key, value in payload.items():
                if key not in state:
                    continue
                if not isinstance(value, (bool, int, float, str)):
                    continue
                state[key] = value
            # H5 行程设置发 setLength；让 length 跟随，保持 isActive 与显示一致。
            if "setLength" in payload and "length" in state:
                value = payload.get("setLength")
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    state["length"] = value


ADAPTER = HuijianVirtualServiceAdapter()
