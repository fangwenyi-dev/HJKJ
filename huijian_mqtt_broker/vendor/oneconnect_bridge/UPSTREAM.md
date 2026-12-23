# OneConnect Bridge（内置快照）

- 上游仓库：https://github.com/duanyudan86/ha-oneconnect-bridge
- 快照版本：`2026.11.27`（取自上游 `custom_components/oneconnect_bridge/manifest.json`）
- 获取日期：2026-12-23
- 许可：Apache License 2.0（原文见同目录 `LICENSE`）
- 本仓库位置：`huijian_mqtt_broker/vendor/oneconnect_bridge/`

本目录基于**上游 2026.11.27 源码快照**，另含少量慧尖增量适配器与
`action`/`status` 适配器扩展（见同目录 `HUIJIAN_PATCHES.md`）。仅在用户于
「华为智慧生活」页签显式确认后，由 `oneconnect_bridge_agent.py` 复制到
`/config/custom_components/oneconnect_bridge/`；不会自动安装，也不会随
加载项启动自动覆盖用户已安装的版本。

如需升级：替换本目录为上游对应版本的 `custom_components/oneconnect_bridge/`，
重新应用 `HUIJIAN_PATCHES.md` 中的增量，并更新本文件中的版本号，然后重新
构建加载项镜像。上游的许可与版权声明必须随源码一起保留。
