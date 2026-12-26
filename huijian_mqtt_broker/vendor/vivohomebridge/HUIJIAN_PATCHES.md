# 慧尖本地补丁说明（vivohomebridge 内置快照）

- 上游仓库：<https://github.com/vivo/ha_vivohomebridge>
- 上游提交：`0cec2e3887d692db212da13f6677e0561d0f0d94`
- 上游版本：`2026.09.22.1790076481`
- 许可：Apache License 2.0（见同目录 `LICENSE`；上游版权与许可声明保留）
- 补丁性质：**仅日志脱敏**。不改配置流程、设备管理、绑定/连接/上报等任何业务逻辑，
  不改接口、不写回 HA 配置、不新增外部网络请求。

## 审计发现（上游原样快照）

上游把用户应视为凭据的数据直接拼进日志，包括但不限于：

| 位置（上游快照） | 原先写进日志的数据 |
| --- | --- |
| `config_flow.py` `async_step_qrcode_show` / `async_step_init` | `img_base64`（整张二维码）、`_qrcode_base64` |
| `config_flow.py` `async_step_qrcode_process` | `bind_code`、`qrcode_str`、完整的 `bcode_dict_result`（含绑定码） |
| `config_flow.py` `async_step_user` | 生成的 bridge mac |
| `config_flow.py` `VHomeBridgeOptionsFlowHandler.__init__` | `config_entry` repr |
| `__init__.py` setup/remove/unload | `entry.data`（含 `user_code`、`mac`、`host_list`） |
| `device_manager.py` 多处 | `bind_code`、`VBridgeDevice` repr（含 `user_code`/`mac`/`host_list`）、
  `entry_data` 全量 `json.dumps`、绑定码云响应全量、host_list 响应全量 |
| `py_vhome/vhome.py` | `_get_bcode` / `_bind` / `_sub_devices_register` 的原始结果 JSON
  （含绑定码/二维码载荷）、`_send_bind_code_to_app` 的 payload、C 侧 Native 日志 |
| `py_vhome/__init__.py` | 状态/数据回调参数（可能含配网数据） |

`VBridgeDevice` 的 dataclass repr 会带 `user_code`、`mac`、`host_list`；原代码在
`async_dm_service_start`、`_async_handle_state_change_event` 等处以 `{bridge_device}` 打印。

## 修复方式（仅日志）

1. 新增 `v_utils/redact.py`（无 HA 依赖，供静态/行为测试单独加载）：
   - `redact_text(value)`：对已知敏感键（`bind_code`/`bindCode`/`ha_bind_code`/
     `user_code`/`userCode`/`qrcode`/`img_base64`/`token`/`password`/`secret`/
     `api_key`/`mac`/`host_list` 等）的 JSON/dict/repr 字段值替换为 `[redacted]`；
     对 `data:image/...;base64,...` 与长度 ≥80 的裸 base64 串做整体脱敏。
   - `safe_summary(value, max_len=400)`：先脱敏再截断，供需要诊断摘要的日志使用。
2. `v_utils/vlog.py` 的 `VLog._log` 在写出前统一调用 `redact_text`，作为第二道防线；
   `py_vhome/vhome.py`、`py_vhome/__init__.py` 使用同一脱敏函数处理自己的 `_LOGGER`。
3. 调用点改成**标准安全摘要**（业务逻辑与分支保持原样）：
   - `__init__.py`：只记录 `entry.data` 的 **键名**，不再打印值。
   - `config_flow.py`：二维码只记录“是否存在 + 字符数”；绑定码只记录“收到（已脱敏）”；
     绑定码云响应只保留 `code` 与 `data` 的键名（新增本地 `_bcode_log_summary`）；
     用户输入只记录键名；`config_entry` 只记录 `entry_id`。
   - `device_manager.py`：`VBridgeDevice` 只记录 name/mac/user_code 是否存在及
     host 数量；绑定/注册结果只记录 `code` + `data` 键名；全量 entry_data 改为
     键名 + 设备数量；事件/回调对象改为键名摘要或计数；不再打印 host_list 值。
   - `py_vhome/*`：Native 日志、C 侧原始结果、配网回调统一经 `redact_text`/
     `safe_summary`（结果 JSON 的敏感字段被替换；不再把 `bindCode` 变量直接拼进日志）。
4. 未修改原生库 `py_vhome/*.so`、证书、`manifest.json` 或任何业务代码；原生库
   日志经 `log_*_callback` 进入 Python logger 时也会过脱敏函数。

## 测试守卫

仓库 `huijian_mqtt_broker/tests/test_vivo_vendor_security.py`：

- 用 AST 扫描 vendor 内所有 `VLog.*` / `_LOGGER.*` 调用，禁止日志表达式直接引用
  `bind_code`/`img_base64`/`qrcode_str`/`entry_data`/`bridge_device`/`user_code`/
  `result_str`/`entry.data` 等敏感变量或属性（安全摘要助手包裹的除外）；
- 直接加载 `v_utils/redact.py`（不依赖 Home Assistant），对绑定码、二维码 base64、
  `VBridgeDevice` repr、`entry_data` JSON、`bindCode` payload、token/password 样例
  做行为断言：输出不得包含原值，且裸 base64 被替换；
- 断言 `VLog._log` 仍调用 `redact_text`（防止去掉中心防线）；
- 断言本文件存在并保留上游 commit / version / Apache-2.0 说明。

## 升级上游时的做法

1. 用新上游的 `custom_components/vivohomebridge/` 覆盖本目录（保留 `LICENSE`、
   `UPSTREAM.md`、`HUIJIAN_PATCHES.md` 并更新版本/commit）。
2. 按本文件“修复方式”重新应用调用点摘要化（至少覆盖表格中所有位置），并保留
   `v_utils/redact.py`、`vlog.py` 的中央脱敏与 `py_vhome` 的接线。
3. 运行 `pytest huijian_mqtt_broker/tests/test_vivo_vendor_security.py`；新增任何
   打印 response/entry/device/QR 的日志前先过安全摘要助手。
