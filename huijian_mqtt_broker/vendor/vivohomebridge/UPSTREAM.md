# vivohomebridge（内置快照）

- 上游仓库：https://github.com/vivo/ha_vivohomebridge
- 快照版本：`2026.09.22.1790076481`（上游 `custom_components/vivohomebridge/manifest.json`）
- 上游提交：`0cec2e3887d692db212da13f6677e0561d0f0d94`（`main`，获取日期 2026-12-26）
- 许可：Apache License 2.0（原文见同目录 `LICENSE`）
- 本仓库位置：`huijian_mqtt_broker/vendor/vivohomebridge/`

本目录基于上游 `custom_components/vivohomebridge/` 源码快照，仅做**日志脱敏**补丁
（见同目录 `HUIJIAN_PATCHES.md`），不改业务逻辑。它只在用户于「vivo智慧生活」页签
显式确认并启用后，由 `vivo_home_agent.py` 复制到
`/config/custom_components/vivohomebridge/`；不会自动安装，也不会随加载项启动
自动覆盖用户已安装的版本。已安装版本高于内置快照时拒绝降级。

上游集成通过 vivo 官方 `py_vhome` 原生库完成设备发现、二维码绑定与本地/云端连接；
用户数据保存在 HA 集成条目与 `.storage`，不在本页或加载项里另存。

如需升级：替换本目录为上游对应版本 `custom_components/vivohomebridge/`
（保留 LICENSE / UPSTREAM.md），重新应用 `HUIJIAN_PATCHES.md` 中的日志脱敏增量，
更新本文件版本号，然后重新构建加载项镜像。上游许可与版权声明必须保留。
