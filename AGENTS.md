# AGENTS.md

供 AI 编程工具接手时阅读。面向用户的安装使用说明见 [README.md](README.md)，逐版本更新说明见 [CHANGELOG.md](CHANGELOG.md)。

## 项目目标与约束

- 把上游 0xShug0/audio.cpp 的正式 Release 打成飞牛 fnOS 原生 `.fpk`，为 Home Assistant 提供中文 TTS（CosyVoice3）和 STT（SenseVoice）。NAS 直接运行原生二进制，不依赖 Docker。
- 仅 Vulkan 后端（CUDA 暂缓）；纯 API `--no-ui`，端口 58009。
- 版本号固定 `X.Y.Z-NNN`，tag 为 `vX.Y.Z-NNN`；只从上游正式 Release 构建，不用 main、pre-release 和专项版本。

## 实测环境（2026-12 用户 NAS）

- fnOS 底座是 Debian 12 bookworm：glibc 2.36、Python 3.11.2。内核 6.18、Mesa 26.1.6、Vulkan loader 1.4.341 比 Debian 12 新，但它们只在运行时参与，编译基线仍是 Debian 12。
- 目标显卡是 AMD Radeon 核显（RADV）。audio.cpp 要求驱动支持 Vulkan 1.2 和 16 位存储，否则报 `Unsupported device`，不会回退 CPU。
- 官方预编译二进制要求 glibc 2.39，在 fnOS 上无法运行，所以必须自行编译。
- 飞牛没有官方 SDK 或开发容器，用 `debian:12` 镜像编译即可。网上的第三方 fnOS 镜像都非官方且需要特权运行，不要使用。

## 构建配方及原因

- Debian 12 容器内用 conda 的 GCC 13.4 和 glibc 2.34 sysroot：bookworm apt 只有 GCC 12，上游需要 GCC 13。
- Vulkan-Headers v1.3.290 装进 conda sysroot：bookworm 的 `libvulkan-dev` 版本太旧。
- 随包携带 libstdc++、libgcc_s、libgomp，RPATH 为 `$ORIGIN`；`tools/check_payload.py` 检查所有 ELF 的 GLIBC 要求不高于 2.36。
- 国内网络：apt、Miniconda、conda-forge 换清华镜像，否则 apt 可能长时间停滞。已有环境变量 `AUDIOCPP_CONDA_CHANNEL`、`AUDIOCPP_MINICONDA_URL`、`FNPACK_URL`。

## 打包与发布规则

- 必须用官方 fnpack（固定 1.3.4 并校验 SHA256）。手工拼 tar 的包会被应用中心以“应用包格式不符合系统版本要求”拒装。
- fnpack 自 1.3.3 起默认要求开发者证书，本项目固定加 `--nosign`。产物不能提交开发者中心上架，手动安装时会有“未经验证应用”提示。
- 不移动已有 tag，不覆盖已发布附件；重新构建已发布版本必须递增修订号。
- 发布链：`watch-upstream-release`（每日自动，手动运行时勾 `force=true` 强制重编并发布）调用 `build-fpk.yml` 再调用 `moo-json.yml`。单独手动运行 `build-fpk.yml` 只产出 artifact，不发布。
- 更新说明只写在 `CHANGELOG.md`：首段进应用清单，整节进 `moo.json`。
- 本机没有 gh 登录或 PAT：触发 workflow 要请用户在网页操作。运行和步骤状态可用公开 API 读，详细日志需要登录。不要让用户把 token 贴进聊天。

## fnOS 应用包的坑

- 包内必须有 9 个 `cmd/` 生命周期脚本，缺一个 fnpack 就打包失败。
- 给应用用户附加组用 `config/privilege` 的 `join-groups`，`extra-groups` 会被静默忽略。
- 用户可改的配置放共享目录（文件管理可见），不放 `etc/`；升级时按原字节保留。
- `/var/apps/<app>` 是安装入口，其中 `target`、`var`、`etc` 等是指向存储卷的链接，卷号由 fnOS 决定，命令统一写 `/var/apps/audiocpp/...`。
- 应用用户的家目录不可写，Mesa 着色器缓存要在 `service.py` 里用 `MESA_GLSL_CACHE_DIR` 指到 `var/mesa-cache`。

## 验证

```bash
python3 -m unittest discover -s tests
```

- CI 的 Check packager 另外运行 `actionlint` 和 `shellcheck`，本地有条件时一并运行。
- 打包后用 `tools/check_payload.py` 检查包结构、版本和 GLIBC 要求。
- 安装、显卡枚举、真实推理只能在 NAS 上验证，CI 的冒烟检查只是 CPU 后端启动。

## 工作约定

- 涉及目标环境的事实（硬件、驱动版本、目录布局）不确定时，先给只读探测命令请用户在 NAS 上执行，不要猜。
- 每项改动用最便宜的充分检查验证一次；涉及发行版兼容性的问题在本地同版本容器里验证，不交给 CI 试错。
- 改动前先给方案和目标清单，确认后再动手；多项修改一次做完再提交。
- 修改本仓库后说“提交”即提交并推送 main。
