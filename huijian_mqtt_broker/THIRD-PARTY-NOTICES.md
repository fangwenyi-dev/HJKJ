# 第三方组件许可告知（慧尖 LoRa 网关加载项）

本文件告知「慧尖 LoRa 网关」加载项运行时包含的第三方组件及其许可证。
每一行都标明**取证方式**：`[逐字]` ＝ 今天读到过许可原文/官方元数据；
`[元数据]` ＝ 只读到 GitHub/PyPI 的 license 字段；`[待核]` ＝ 本机取不到，核到之前不许当结论用。

取证日期：2026-10-20。载体版本以 `config.yaml` 的 `version: 1.8.7` 与
`requirements.txt` 为准。

## 1. 本加载项自己打包的第三方件

| 组件 | 版本 | 许可 | 取证 |
|---|---|---|---|
| `zeroconf`（mDNS 广播，`mdns_publisher.py` 使用） | `0.132.0`（`requirements.txt` 钉死） | **LGPL-2.1-or-later** | `[逐字]` 上游仓库 `COPYING` @ tag `0.132.0` 正文即 GNU LGPL v2.1；`pyproject.toml` @ 同 tag 写 `license = "LGPL"`；`[元数据]` PyPI `zeroconf/0.132.0` classifiers 含 `License :: OSI Approved :: GNU Lesser General Public License v2 (LGPLv2)` |
| Mosquitto / mosquitto-clients | Alpine 仓库当前版本（未钉） | **EPL-2.0 OR BSD-3-Clause**（双许可） | `[逐字]` `eclipse-mosquitto/mosquitto` 的 `LICENSE.txt`：「dual licensed under the Eclipse Public License 2.0 OR the Eclipse Distribution License 1.0」并带 `SPDX-License-Identifier: EPL-2.0 OR BSD-3-Clause` |
| nginx（Ingress 反代） | Alpine 未钉 | BSD-2-Clause | `[元数据]` `nginx/nginx` license.spdx_id |
| curl | Alpine 未钉 | curl license（MIT 式宽松，需保留版权声明） | `[逐字]` `curl/curl` 的 `COPYING` 开头「COPYRIGHT AND PERMISSION NOTICE / Copyright (c) 1996 - 2026, Daniel Stenberg…」 |
| jq | Alpine 未钉 | MIT（软件）+ CC-BY-3.0（docs 目录） | `[逐字]` `jqlang/jq` 的 `COPYING`：前段为 MIT 原文，末段写明 docs 走 CC BY 3.0 |
| OpenSSL | Alpine 未钉 | Apache-2.0 | `[元数据]` `openssl/openssl` license.spdx_id |
| ca-certificates | Alpine 未钉 | 各 CA 自有证书策略（Mozilla CA 政策系） | `[待核]` |
| python3 / py3-pip | Alpine 未钉 | PSF（CPython）/ MIT（pip） | `[待核]` |
| PyYAML（Alpine 包 `py3-yaml`，`oneconnect_bridge_agent.py` 读写 YAML） | Alpine 仓库当前版本（未钉） | MIT | `[元数据]` PyPI `PyYAML` license MIT；Alpine `py3-yaml` 重新打包 PyYAML |
| Home Assistant base image<br>`ghcr.io/home-assistant/{arch}-base:latest` | **`latest`（未钉）** | Apache-2.0（镜像仓库本体），其内 Alpine 包许可另计 | `[元数据]` `home-assistant/docker` license.spdx_id；`[逐字]` 待核 |

### OneConnect Bridge 内置快照（Apache-2.0，可选安装，含慧尖增量补丁）

自 v2.5.8 起，加载项镜像内的 `vendor/oneconnect_bridge/` 是上游
[`duanyudan86/ha-oneconnect-bridge`](https://github.com/duanyudan86/ha-oneconnect-bridge)
`custom_components/oneconnect_bridge` 的 **2026.11.27 源码快照**，并附加慧尖增量适配器
（`battery.py`、`gear.py`，以及 `action.py`/`status.py` 的小扩展，详见同目录
`HUIJIAN_PATCHES.md`）；许可为 **Apache License 2.0**，许可原文在同目录 `LICENSE`，
来源说明在 `UPSTREAM.md`。慧尖增量部分随本加载项 MIT 发布，不改变上游原许可。

- 它**不会自动安装**：只有用户在「华为智慧生活」页签显式确认后，助手才把这个目录
  原样复制到 `/config/custom_components/oneconnect_bridge/`；已存在则不覆盖。
- 复制到 HA 配置目录后，该目录是用户环境里的第三方组件，其版权与许可仍归上游；
  本加载项的 MIT 许可不适用于它。
- 上游对华为私有协议的使用为社区实现、非华为官方授权；相关风险见页签内风险说明。

### Tuya Cloud HA Bridge 内置快照（MIT，可选安装）

自 v2.6.3 起，加载项镜像内的 `vendor/tuya_cloud_ha_bridge/` 是上游
[`tuya/tuya_cloud_ha_bridge`](https://github.com/tuya/tuya_cloud_ha_bridge)
`custom_components/tuya_cloud_ha_bridge` 的 **1.1.2 源码快照**（2026-12-23 获取），
许可为 **MIT License**，许可原文在同目录 `LICENSE`，来源说明在 `UPSTREAM.md`。

- 它**不会自动安装**：只有用户在「涂鸦 / 智能生活」页签显式确认后，助手才把这个
  目录复制到 `/config/custom_components/tuya_cloud_ha_bridge/`；已存在则不覆盖。
- 复制到 HA 配置目录后，该目录是用户环境里的第三方组件，其版权与许可仍归上游；
  本加载项的 MIT 许可不适用于它。
- 这是涂鸦官方账号发布的 Home Assistant 自定义集成，使用涂鸦云（Tuya Link MQTT）
  做双向同步；使用前需用户自行准备涂鸦 API Key 并在 App 中绑定虚拟网关。

### vivohomebridge 内置快照（Apache-2.0，可选安装，仅日志脱敏补丁）

自 v2.9.0 起，加载项镜像内的 `vendor/vivohomebridge/` 是上游
[`vivo/ha_vivohomebridge`](https://github.com/vivo/ha_vivohomebridge)
`custom_components/vivohomebridge` 的 **2026.09.22.1790076481 源码快照**
（提交 `0cec2e3887d692db212da13f6677e0561d0f0d94`，2026-12-26 获取），
许可为 **Apache License 2.0**，原文在同目录 `LICENSE`，来源与修改说明见
`UPSTREAM.md` 与 `HUIJIAN_PATCHES.md`。慧尖只对日志增加了脱敏补丁，未修改业务逻辑
与原生库；脱敏部分随本加载项 MIT 发布，不改变上游原许可。

- 它**不会自动安装**：只有用户在「vivo智慧生活」页签显式确认后，才把该目录复制到
  `/config/custom_components/vivohomebridge/`；已有有效安装时不覆盖，已安装版本更高时
  拒绝降级。同步前备份旧目录，完成后需完整重启 Home Assistant。
- 复制到 HA 配置目录后，该目录是用户环境里的第三方组件，版权与许可仍归上游；
  本加载项的 MIT 许可不适用于它。上游集成包含 `py_vhome` 原生 `.so`（x86_64/aarch64）。
- 该集成由 vivo 发布并通过 vivo 云/账号完成设备绑定，第三方 Web 页仅代理 HA 配置流；
  使用前请自行评估账号、云端与设备数据共享范围。

### 关于 `zeroconf` 是 LGPL 这件事

常见误传是"python-zeroconf 是 Apache-2.0"。**本加载项锁定的 0.132.0 不是**：上游正在走
LGPL-2.1 → Apache-2.0 的**重许可流程**（`RELICENSING.md`，2026-08 起征集同意书），并且该文件
自己写明「Nothing already released changes license」——已经发布的版本不换许可。
所以 0.132.0 这一版按 LGPL-2.1-or-later 交付。

LGPL-2.1 对"随整机分发的容器应用"通常意味着：随附本许可文本、允许用户替换该库、
不为调试修改而禁止逆向。本加载项满足前两条的路径是现成的（加载项源码在公开仓、
`zeroconf` 由 `pip` 装入容器、用户可自行重建镜像替换该库）；
**是否还有别的义务，请交付方法务确认，本文件不下法律结论。**

## 2. 由用户侧 HA 提供、不随本加载项分发的件

| 组件 | 许可 | 说明 |
|---|---|---|
| Home Assistant Core（`mqtt`/`http`/`repairs` 等平台） | Apache-2.0 | `[元数据]` `home-assistant/core`。本加载项的集成代码调用它，但不把它打进镜像 |

## 3. 本仓自写、无第三方许可义务的前端件

`www/js/huijian.js`、`www/js/qr.js`、`www/js/starsky.js`、`www/js/huawei-life.js`、`www/js/tuya-life.js`、`www/js/vivo-life.js`、
`www/css/huijian.css`、`www/css/huawei-life.css`、`www/css/tuya-life.css`、`www/css/vivo-life.css`、`www/index.html`、`oneconnect_bridge_agent.py`、`tuya_cloud_agent.py`、`vivo_home_agent.py`
均为本仓自写。其中 `qr.js` 是**自带实现的零依赖二维码编码器**
（v1.7.38 定案：Ingress 有 CSP、前端从不连外网，因此不引 CDN 库，也不 import/fetch 任何外部资源）。
这些文件随本仓 MIT 许可分发。

## 4. 未决与复跑命令

1. `[待核]` Alpine 侧各包的实际授权（Alpine 重新打包时可能补自己的包装条款）。
   复跑：
   ```bash
   docker run --rm ghcr.io/home-assistant/amd64-base:latest \
     apk add --no-cache mosquitto nginx curl jq openssl ca-certificates python3 py3-pip >/dev/null && \
     apk info -L mosquitto nginx curl jq openssl ca-certificates python3 py3-pip
   ```
2. `[待核]` Home Assistant base image 自身的 LICENSE 原文（`latest` 未钉版本）。
   复跑：`gh api repos/home-assistant/docker/contents/LICENSE --jq .content | base64 -d | head`
3. `[待核]` PyPI 上 `zeroconf/0.132.0` 除 LGPLv2 之外还挂了一个
   `License :: Other/Proprietary License` 分类，含义不明，需要读上游发布说明或提 issue 问。
4. **风险提示（决策项，非缺陷）**：`Dockerfile` 用 `FROM ghcr.io/home-assistant/{arch}-base:latest`，
   Alpine 侧组件一律不钉版本 ⇒ 同一个 `version` tag 的镜像在重新构建时内容会变，
   已发布出去的镜像与其"许可清单"可能不再一致。要在商用侧把这件事做硬，需要
   ① base 镜像钉 digest、② apk 包钉版本、③ 每次构建产出这份许可清单的快照进 Release 附件。

## 5. 与本加载项无关、但常被一起问到的两件事

- 本加载项**不含**大模型/语音模型（语音是另一个加载项「慧尖HA语音插件」，其模型的第三方告知
  由语音侧自己维护，不在本文件范围）。
- 本加载项**不含** ESP32 固件二进制；网关固件由固件仓独立发布，其第三方告知不在本文件范围。
