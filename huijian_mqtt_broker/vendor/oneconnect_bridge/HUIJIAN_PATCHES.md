# 慧尖增量补丁（基于上游 2026.11.27）

本目录除上游源码外，包含以下慧尖专用增量（应用时需随上游升级一起复核）：

> 2026-12-24（2.6.4）：2R8R / 2QKP / 2OY9 三个 OEM 物模型已下架——其官方 H5
> 面板依赖 switch/mode/travel 状态才解除操作 mask，且 battery/switchSpeed/torque
> 语义与 HA 实体不等价。以下适配器能力（tilt、gear、battery、openStatus）
> 仍保留在 Bridge 源码中以备未来有真实等价实体时再用；Web 端只生成 9MY5
> 的 leftAction + opener，或简化型 02C 2ACW 的 action + opener（invert:true），
> 不再写入这些服务。

## 修改

| 文件 | 变更 | 目的 |
|---|---|---|
| `business/adapters/action.py` | 新增 `tilt` 角色、`contract.tilt_entity`（`button.*` 实体）；`apply_command` 收到 `tilt` 角色时调用 `button.press`，其余角色行为不变 | 让 `2QKP` 的 `action=102（内倒/外悬）` 能驱动慧尖开窗器的“④ 内倒”按钮（`unique_id = …_a`） |
| `business/adapters/status.py` | `aliases` 增加 `openStatus` | 让 `2R8R` 的只读 `openStatus.status` 走现有 status 适配器（关闭/内开/内倒三态可上报；慧尖当前 HA 状态只区分 closed/open） |

## 新增

| 文件 | service_id / aliases | HA 绑定 | 说明 |
|---|---|---|---|
| `business/adapters/battery.py` | `battery` | `sensor.*`（电压） | contract `voltage_min`/`voltage_max`（默认 9.5/12.6）→ `level` 线性估算；可选 `level_min`/`level_max`（默认 0/100，2OY9 用下限 1）；只读，不报 charging/alarm |
| `business/adapters/gear.py` | `switchSpeed`，alias `torque` | `number.*`（0..100%） | contract `max_gear`（默认 9）：percent ↔ 0..9 档位换算，驱动 `number.set_value` |

## 约束

- 仅随慧尖 2.5.8+ 加载项分发；上游升级时需重新应用补丁并做真机验证。
- `tilt` 角色缺少可用 `button.*` 实体时会告警并跳过，不会误控其他实体。
- 2026-12-23 在本机 live HA（Bridge 2026.11.27）上修补并重启 HA 验证：
  `单内倒 开窗器` 的 2R8R 六服务映射重载成功；`下1 开窗器` 的 2QKP
  （含 102 内倒角色 + `tilt_entity`）注册成功；另测 9MU7 灯、9MXO 空调注册成功。
  注意：改完适配器文件必须**重启 HA**（reload config entry 不会重新导入 Python 模块）。
