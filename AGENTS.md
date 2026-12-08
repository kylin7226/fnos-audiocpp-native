# AGENTS.md

供 AI 编程工具接手时阅读。面向用户的安装使用说明见 [README.md](README.md)，逐版本更新说明见 [CHANGELOG.md](CHANGELOG.md)。

## 项目目标与约束

- 把上游 0xShug0/audio.cpp 的正式 Release 打成飞牛 fnOS 原生 `.fpk`，为 Home Assistant 提供本地语音能力。NAS 直接运行原生二进制，“原生”指不依赖容器。
- 默认预置中文 TTS（CosyVoice3）和 STT（SenseVoice）只是当前的起步选择，不是项目定位。引擎带有 161 个模型加载器，用户可以在共享 `server.json` 里登记其他模型，上游每个版本都在增删模型。设计、写文档、改下载器和排查问题时不要把范围限定在这两个模型上。
- 仅 Vulkan 后端（CUDA 等成熟后再加）；纯 API `--no-ui`，端口 58009。
- 版本号固定 `X.Y.Z-NNN`，tag 为 `vX.Y.Z-NNN`；只从上游正式 Release 构建，不用 main、pre-release 和专项版本。
- 产物必须可移植：CI runner 的 CPU 和 NAS 不同，构建固定 `ENGINE_ENABLE_NATIVE_CPU=OFF`、`ENGINE_ENABLE_CPU_ALL_VARIANTS=ON`，不能用 `-march=native`，否则在用户机器上会 SIGILL。
- 通过 Moo 应用源分发，用户要的是应用中心里能装的包。发布是全自动无人值守的：上游出正式版后每日自动构建、发布、更新 `moo.json`；历史 Release 保留，供手动回退。

## 面向用户的体验要求

- 安装后自动下载默认模型，不要求用户手工放置文件。
- 用户可改的配置放共享目录（文件管理可见），不放 `etc/`；升级时按原字节保留。
- 文档必须带验证步骤，说明怎样确认服务真的在工作，而不只是构建和安装步骤。
- 尽量复用官方工具和现成的库；一个补丁方案改了两轮还要返工，就提议重写而不是继续打补丁。

## 实测环境（2026-12 用户 NAS）

- fnOS 底座是 Debian 12 bookworm：glibc 2.36、Python 3.11.2。内核 6.18、Mesa 26.1.6、Vulkan loader 1.4.341 比 Debian 12 新，但它们只在运行时参与，编译基线仍是 Debian 12。
- 目标显卡是 AMD Radeon 核显（RADV）。audio.cpp 要求驱动支持 Vulkan 1.2 和 16 位存储，否则报 `Unsupported device`，不会回退 CPU。
- 官方预编译二进制要求 glibc 2.39，在 fnOS 上无法运行，所以必须自行编译。
- 飞牛没有官方 SDK 或开发容器，用 `debian:12` 镜像编译即可。网上的第三方 fnOS 镜像都非官方且需要特权运行，不要使用。

## 模型下载

- 默认从 ModelScope 下载，可用 `AUDIOCPP_MODEL_SOURCE` 切到 hf、hf-mirror。两个 GGUF 在 HuggingFace 是 Xet 存储，hf-mirror 仍会跳转到海外 CDN，不能当国内加速。
- SenseVoice 文件 `sensevoice-small-q8-audiocpp-v1.gguf` 的 ModelScope 副本在个人仓库 `callxxa/SenseVoiceSmall-GGUF-audiocpp`，这是需要留意的脆弱点；引擎不认官方的 `sensevoice-small-q8.gguf`。
- 下载和校验由 `payload/bin/provision-models.py` 完成，锁定内容在 `payload/etc/models.lock.json`。
- 下载器按 `server.json` 办：两个默认模型按包内锁定的 SHA256 校验；写了 `download` 来源的模型先向源站 API 取大小和 SHA256，再下载校验，查不到就换源，不做无校验下载；其他条目不管理也不报错。只支持单个 GGUF 文件，整目录的模型包不在范围内。用法见 README 的“添加其他模型”。
- 查某个模型支持什么：上游 `model_specs/<family>.json` 有语言、文件清单和下载仓库，`docs/models/<family>.md` 有用法；包内引擎实际编入的加载器用 `audiocpp_cli --list-loaders` 查。文档里不要复制全量模型列表，会随上游过时。
- 登记和自动下载其他模型的做法已在包内二进制上验证过（Kokoro 从 ModelScope 下载校验，CPU 和 Vulkan 后端各合成一次）。测试机的显卡与 NAS 不同，NAS 上没有验证过，写文档时要如实区分。

## 构建配方及原因

- Debian 12 容器内用 conda 的 GCC 13.4 和 glibc 2.34 sysroot：上游 CI 用 GCC 13，而 bookworm apt 只有 GCC 12。
- Vulkan-Headers v1.3.290 装进 conda sysroot：bookworm 的 `libvulkan-dev` 版本太旧。
- 随包携带 libstdc++、libgcc_s、libgomp，RPATH 为 `$ORIGIN`；`tools/check_payload.py` 检查所有 ELF 的 GLIBC 要求不高于 2.36。
- 国内网络：apt、Miniconda、conda-forge 换清华镜像，否则 apt 可能长时间停滞。已有环境变量 `AUDIOCPP_CONDA_CHANNEL`、`AUDIOCPP_MINICONDA_URL`、`FNPACK_URL`。
- 构建前 `tools/upstream_drift.py` 把上游源码和本仓库逐项对比，结果写进任务摘要：编译开关、系统依赖、资源路径和构建目标、默认模型的文件名与仓库、模板里的模型族和配置项。它只报告，不修改参数，也不拦构建。报告里有需要处理的条目时，按条目改 `scripts/build-audiocpp.sh`、`payload/etc/models.lock.json` 或模板。体检查不到模型哈希、依赖在 Debian 12 上能否安装、服务器命令行参数的变化。

## 打包与发布规则

- 必须用官方 fnpack（固定 1.3.4 并校验 SHA256）。手工拼 tar 的包会被应用中心以“应用包格式不符合系统版本要求”拒装。
- fnpack 自 1.3.3 起默认要求开发者证书，本项目固定加 `--nosign`。产物不能提交开发者中心上架，手动安装时会有“未经验证应用”提示。
- 不移动已有 tag，不覆盖已发布附件；重新构建已发布版本必须递增修订号。
- 二进制只放 GitHub Release，不进 git 树。
- 发布链：`watch-upstream-release`（每日自动，手动运行时勾 `force=true` 强制重编并发布）调用 `build-fpk.yml` 再调用 `moo-json.yml`。单独手动运行 `build-fpk.yml` 只产出 artifact，不发布。
- 链路用 `workflow_call`，因为 `GITHUB_TOKEN` 推的 tag 不会触发新运行；调用方要声明 `contents: write` 供嵌套工作流继承。
- CI 的 docker 以 root 运行，本机的 `docker` 实为 rootless podman，容器写出文件的属主不同。本地打包通过不代表 CI 通过，工作流在打包前先 `sudo chown`。
- 更新说明只写在 `CHANGELOG.md`：首段进应用清单，整节进 `moo.json`。

## fnOS 应用包的坑

- 包内必须有 9 个 `cmd/` 生命周期脚本，缺一个 fnpack 就打包失败。
- 给应用用户附加组用 `config/privilege` 的 `join-groups`，`extra-groups` 会被静默忽略。没有 render 组时服务能启动，但所有推理请求都失败。
- `/var/apps/<app>` 是安装入口，其中 `target`、`var`、`etc` 等是指向存储卷的链接，卷号由 fnOS 决定，命令统一写 `/var/apps/audiocpp/...`。
- 应用用户的家目录不可写，Mesa 着色器缓存要在 `service.py` 里用 `MESA_GLSL_CACHE_DIR` 指到 `var/mesa-cache`。
- 生命周期脚本的环境里可能没有 `PATH`（按 0.9.7-005 升级失败的报错推断，NAS 上 `env -i bash -c 'python3 ...'` 实测）：bash 仍能按名字找到 `python3`，但 `sys.executable` 是空串，拿它再启动 Python 报 `[Errno 13] Permission denied: ''`。入口脚本统一先取 `/usr/bin/python3`，并通过 `AUDIOCPP_PYTHON` 传给 `service.py`；不要用 `sys.executable` 或按名字重新调用 Python。
- 上游 `--log`/`--log-file` 是总开关、没有级别，打开后每个请求都写 `[TRACE]`、`[SERVER_HTTP_DEBUG]`。`service.py` 只在共享 `server.json` 顶层 `"debug_log": true` 时才加 `--log`，不要写死。
- 手动以应用用户测试用 `sudo -H -u audiocpp`；不带 `-H` 会保留 `HOME=/root`，出现无关的报错。

## 本机限制

- 没有 gh 和 PAT，Git 走 SSH。触发 workflow 要请用户在网页操作，不要让用户把 token 贴进聊天。
- `sudo` 需要交互密码，不要规划需要 root 的步骤；只有 mawk，没有 gawk。
- 运行和步骤状态可用公开 API 读，详细日志需要登录。经用户授权时可以用已登录的浏览器读日志，不要提取 cookie。

## 验证

```bash
python3 -m unittest discover -s tests
```

- CI 的 Check packager 另外运行 `actionlint` 和 `shellcheck`，本地有条件时一并运行。
- 打包后用 `tools/check_payload.py` 检查包结构、版本和 GLIBC 要求。
- 安装、显卡枚举、真实推理只能在 NAS 上验证，CI 的冒烟检查只是 CPU 后端启动。
- 运行成功、tag、Release 草稿、附件、Moo 索引是不同的状态，要核对到最终结果，不能把推送成功当作发布完成。

## 工作约定

- 涉及目标环境的事实（硬件、驱动版本、目录布局）不确定时，先给只读探测命令请用户在 NAS 上执行，不要猜。
- 改动前先给方案和目标清单，确认后再动手；多项修改一次做完再提交。改完后做一轮全面检查再汇报。
- 用户给编号清单时按字面执行，标了“先不要做”的不做。查找外部资源要限时，第二次失败就报告阻塞点和可选项，不要纠结。
- 每项改动用最便宜的充分检查验证一次。
- 本地卡在网络或缺少工具时可以转到 GitHub Actions；但涉及目标发行版兼容性的构建问题必须在本地同版本容器里复现，换清华镜像加速，不改基础镜像，不交给 CI 试错。
- 用户报告“CI 又报错”时，先查最新一次运行和对应提交，他看到的可能是旧的失败运行。
- 修改本仓库后说“提交”即提交并推送 main。
