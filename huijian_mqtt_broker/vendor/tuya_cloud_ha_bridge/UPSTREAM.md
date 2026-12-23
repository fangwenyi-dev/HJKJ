# Tuya Cloud HA Bridge（内置快照）

- 上游仓库：https://github.com/tuya/tuya_cloud_ha_bridge
- 快照版本：`1.1.2`（取自上游 `custom_components/tuya_cloud_ha_bridge/manifest.json`）
- 获取日期：2026-12-23（上游 `master` 分支，最后推送 2026-09-03）
- 许可：MIT License（原文见同目录 `LICENSE`）
- 本仓库位置：`huijian_mqtt_broker/vendor/tuya_cloud_ha_bridge/`

本目录是上游 `custom_components/tuya_cloud_ha_bridge/` 源码快照的**原样副本**，
未作慧尖修改；仅额外附带本说明与上游根目录的 `LICENSE`。它只在用户于
「涂鸦 / 智能生活」页签显式确认后，由 `tuya_cloud_agent.py` 复制到
`/config/custom_components/tuya_cloud_ha_bridge/`；不会自动安装，也不会随
加载项启动自动覆盖用户已安装的版本（已存在时助手直接拒绝）。

上游集成的工作方式：在 HA 配置流里创建「涂鸦虚拟网关」→ 生成二维码 →
用涂鸦 App 扫码绑定 → 在 App 的网关面板里把 HA 设备挂为子设备 → 通过
Tuya Link MQTT 双向同步。慧尖加载项只负责安装引导与状态展示，不读取、
不保存涂鸦 API Key、虚拟网关密钥或 App 账号凭据。

如需升级：替换本目录为上游对应版本的 `custom_components/tuya_cloud_ha_bridge/`
（保留上游 LICENSE / UPSTREAM.md），更新本文件版本号并重新构建加载项镜像。
上游的许可与版权声明必须随源码一起保留。
