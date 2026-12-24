# 慧尖增量补丁（基于上游 2026.11.27）

本目录除上游源码外，包含以下慧尖专用增量（应用时需随上游升级一起复核）：

> 2026-12-24（2.6.5）：2R8R / 2QKP 因 H5 mask 且 OEM battery/档位语义与 HA 不等价
> 下架；2ACW/2C5R 因华为云目录缺 accessType/uriInfo、App 不展示而下架。
> 2OY9 重新上线：通过新增的 virtual 服务适配器为 switch/mode/travel 提供
> 内存虚拟值解锁 H5；只声明 action/opener + virtual 三服务，不报 battery/
> switchSpeed/torque。Web 端默认仍是 9MY5。

## 修改

| 文件 | 变更 | 目的 |
|---|---|---|
| `business/adapters/action.py` | 新增 `tilt` 角色、`contract.tilt_entity`（`button.*` 实体）；`apply_command` 收到 `tilt` 角色时调用 `button.press`，其余角色行为不变 | 让 `2QKP` 的 `action=102（内倒/外悬）` 能驱动慧尖开窗器的“④ 内倒”按钮（`unique_id = …_a`） |
| `business/adapters/status.py` | `aliases` 增加 `openStatus` | 让 `2R8R` 的只读 `openStatus.status` 走现有 status 适配器（关闭/内开/内倒三态可上报；慧尖当前 HA 状态只区分 closed/open） |
| `business/adapters/__init__.py` | 新增 `get_service_adapter_for(service)`：contract 含 `virtual` 时优先路由到 `huijianVirtual` 适配器；否则保持原 `service_id` 查表 | 让 2OY9 的 switch/mode/travel 可走虚拟值，同时不改变上游原 adapter 行为 |
| `business/mapping_config.py` | 服务/绑定校验改用 `get_service_adapter_for(service)` | 允许 `contract.virtual` 通过校验，并校验虚拟绑定实体 |
| `ha_adapter.py` | 读状态/执行命令改用 `get_service_adapter_for(service)` | 让 virtual 服务参与 dataSync 与 H5 命令处理 |

## 新增

| 文件 | service_id / aliases | HA 绑定 | 说明 |
|---|---|---|---|
| `business/adapters/battery.py` | `battery` | `sensor.*`（电压） | contract `voltage_min`/`voltage_max`（默认 9.5/12.6）→ `level` 线性估算；可选 `level_min`/`level_max`（默认 0/100，2OY9 用下限 1）；只读，不报 charging/alarm |
| `business/adapters/gear.py` | `switchSpeed`，alias `torque` | `number.*`（0..100%） | 旧 contract `max_gear`（默认 9）：percent ↔ 0..9 档位换算；2OY9 用新 `levels: 10, min_percent: 10`：action enum 0..9 ↔ 1档(10%)..10档(100%)，驱动 `number.set_value` |
| `business/adapters/huijian_virtual.py` | `huijianVirtual`（由 `contract.virtual` 路由） | 任意单个绑定实体（2OY9 绑 cover） | `contract.virtual` 非空且值必须为标量；`read_state` 返回内存默认值；`apply_command` 只更新已知虚拟字段、不调 HA 服务；`setLength` 同步更新 `length` |

## 约束

- 仅随慧尖 2.5.8+ 加载项分发；上游升级时需重新应用补丁并做真机验证。
- `tilt` 角色缺少可用 `button.*` 实体时会告警并跳过，不会误控其他实体。
- 2.6.5：`huijianVirtual` 只在 mapping 的 contract 写 `virtual:` 时启用；普通
  switch/mode/travel 仍走上游原 adapter。2OY9 的虚拟值是内存态，reload/重启
  回落到 mapping contract 默认值（switch=1 / mode=1 / travel=500，可由 Web 修改）。
- 2.6.6：加载项升级不会自动覆盖 `/config/custom_components/oneconnect_bridge`；
  Web「连接状态」按内容指纹检测 Bridge 补丁差异，可点「同步内置 Bridge 补丁…」
  备份并原子替换，之后必须**重启 HA** 才会加载新 Python 模块。同步不会动
  `/config/.storage/oneconnect_bridge` 的配对/子设备/mapping。
- 2026-12-23 在本机 live HA（Bridge 2026.11.27）上修补并重启 HA 验证：
  `单内倒 开窗器` 的 2R8R 六服务映射重载成功；`下1 开窗器` 的 2QKP
  （含 102 内倒角色 + `tilt_entity`）注册成功；另测 9MU7 灯、9MXO 空调注册成功。
  注意：改完适配器文件必须**重启 HA**（reload config entry 不会重新导入 Python 模块）。
