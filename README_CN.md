# LLM Manager

在自己电脑上运行 AI 模型的网页控制面板。用按钮启动/停止模型，实时查看 GPU 状态，在浏览器里用 Hermes agent 会话和模型聊天，用真实数字为任何运行中的模型做基准测试，在一张图上看到磁盘上的所有模型与数据，还能从同一个页面一键安装你需要的工具（vLLM、Radiance、Hermes、ComfyUI）—— 无需打开终端。借助 Radiance，你甚至可以让一个模型以 tensor-parallel 方式跨多块 AMD GPU 运行，上下文长度最高 100 万 token。

<div align="center">

[![Python](https://img.shields.io/badge/Python-3.8+-blue.svg)]()
[![Flask](https://img.shields.io/badge/Flask-3.0+-green.svg)]()
[![License](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Fork of](https://img.shields.io/badge/fork%20of-vllm%20model%20manager-brightgreen)](https://github.com/shihaohou/vllm-model-manager-)
[![Reddit](https://img.shields.io/badge/reddit-r%2FLLmManager-orange.svg)](https://www.reddit.com/r/LLmManager/)

**[English](README.md)** | 简体中文

</div>

**[快速开始](#快速开始)** • [功能](#功能) •
[支持的后端](#支持的后端) • [故障排查](#故障排查) •
[开发者指南](#开发者指南)

---

## 截图

**管理器仪表盘** —— 模型服务卡片、实时系统监控、生成吞吐量，以及一键安装器：

<img src="docs/screenshots/llm-manager-slideshow.gif" alt="LLM Manager 仪表盘 — 自动轮播">

**Hermes 网页界面** —— 管理器聊天按钮打开的 agent 工作区（会话、定时任务、配置文件和模型聊天）：

<img src="docs/screenshots/hermes-slideshow.gif" alt="Hermes 网页界面 — 自动轮播">

**用箭头浏览所有截图** —— [GitHub Pages 主页](https://sliverfold.github.io/LLM-Manager/) 上的交互式画廊：

- LLM Manager 截图
- Hermes 截图

**添加截图**（给贡献者）：把图片放进 `docs/screenshots/llm-manager/` 或
`docs/screenshots/hermes/`，重新生成 manifest 和 README 轮播，然后一起提交：

```bash
python scripts/screenshot-manifest.py
python scripts/make-slideshow-gif.py llm-manager
python scripts/make-slideshow-gif.py hermes
```

---

## 快速开始

三步：

```bash
git clone https://github.com/SliverFold/LLM-Manager.git
cd LLM-Manager
./setup.sh
```

然后在浏览器打开 **http://127.0.0.1:3000**。

就这样。`setup.sh` 会安装好一切（Python 环境、前端、以及让管理器持续运行的后台服务），完成后显示 "ready"。管理器会在电脑开机时自动启动。

**要求：** 带 systemd 的 Linux 系统、Python 3.8+、Node.js 18+、git，以及一块 GPU —— AMD（ROCm）与 NVIDIA（CUDA）为一线支持，Intel 显卡在部分后端上受支持（有限，见[支持的后端](#支持的后端)下的 Intel 说明）。不需要其他任何东西 —— vLLM、Hermes、ComfyUI 都可以从界面里直接安装（见下文）。

### AppImage（便携版 —— 无需安装 Python 或 Node）

不想安装任何东西？[Releases](https://github.com/SliverFold/LLM-Manager/releases)
页面有预构建的 `LLM-Manager-x86_64.AppImage`，也可以用 `scripts/build_appimage.sh` 自行构建。
无论哪种方式，它都是一个自包含的单文件，自带 Python 和 Node。它在任何机器上的行为完全相同 ——
自动检测 GPU、驱动系统里已安装的东西，和服务版一模一样。控制台顶部的**聊天标签页**
在同一个窗口里直接与模型和云端端点对话 —— 聊天同样不需要任何外部程序。

```bash
# 从 Releases 下载，或自行构建：
./scripts/build_appimage.sh          # 需要先构建前端（setup.sh 会自动做）
./LLM-Manager-x86_64.AppImage        # 打开控制台窗口（无桌面的服务器：后台启动，
                                     #  然后打开 http://localhost:3100）
```

首次运行时的初始设置只问一次（仅桌面）如何开机常驻 —— **安装为服务**（登录即启动，
与仓库安装一致）、**菜单 + autostart**（保持单文件便携，登录时自动打开窗口）或
**什么都不保留**。无论怎么选，AppImage 运行期间它本身就是运行中的 Manager：
后端和控制台都作为后台进程被它启动，窗口只是查看它们的视图（若检测到已有的
经典 Manager 正在运行，则直接附加，不会启动第二个后端）。无桌面环境不会被打扰；
脚本可用 `LLM_MANAGER_FIRST_RUN=run|autostart|service` 预设初始设置答案。

其他命令：`stop`、`status`、`logs`、`start`（刻意后台启动）、`gui`（强制打开
窗口）、`ports <后端> <前端>`（默认已是 **9100/3100**，不会与经典安装的 9000/3000
冲突；此命令用于永久改端口），以及
`install-service` —— 最后这个会切换为
开机自启的后台服务，和 `setup.sh` 相同。停止 AppImage（关窗口、`stop` 或停止服务）
会一并卸载它管理的模型、容器和 venv 进程 —— AppImage 全权负责自己这一整套。首次运行会解压到 `~/.local/share/llm-manager`
（配置和日志都在那里；删除即可重置）。Ubuntu 24.04+ 需在前面加
`APPIMAGE_EXTRACT_AND_RUN=1`（系统缺少 libfuse2）。

---

## 功能

### 启动、停止、监控你的模型

每个模型服务是一张卡片，带 **启动（Start）**、**停止（Stop）**、**日志（Logs）** 按钮，以及实时的 **运行中 / 已停止** 状态徽章。用 **全部卸载（Unload all）** 可以一次停止所有模型。左侧边栏是实时系统监控：每块 GPU 的显存、利用率、温度、功耗，以及 CPU、内存、磁盘。

每张卡片还有一个 **% of total VRAM to use for Model + Context** 滑块（0–100%，上限 97%），用于设置模型可以使用的 GPU 显存比例，以及（取决于后端）KV 缓存和上下文长度控制（KV 缓存量化、最大上下文长度）。

滑块下方是可折叠的 **Flags/Options（参数/选项）** 区域：各后端的额外参数（KV 缓存量化、CPU 线程、experts-in-RAM、draft layers 等），带一个 **Default（默认）** 开关一键恢复默认值。卡片上还显示该引擎的 **硬件徽章**（NVIDIA / AMD / Intel / CPU，各自厂商配色；你的机器实际具备的厂商会以高亮色点亮，运行中的服务会点亮它实际运行的硬件），下方附有针对你的硬件的厂商专属参数片段（AMD 用 ROCm 架构参数、NVIDIA 用 CUDA 参数、Intel 用 SYCL/Vulkan 参数），可直接复制粘贴。

**Generation Throughput（生成吞吐量）** 卡片会计量所有能上报指标的后端 —— 预填充/生成速度（tokens/sec）、首 token 时间（TTFT）、缓存命中率、token 总量，并有实时曲线图；同时计量功耗：服务所用 GPU 的实时瓦数（最多 4 卡求和）、本次会话的瓦时，以及（输入一次电费单价后）会话的实时电费。

### 和你的模型聊天

侧边栏的 **模型聊天（Model chats）** 列表可以为每个正在运行的模型打开聊天 —— 无需额外配置。聊天会在 **Hermes 网页界面** 中打开，并通过一次性登录链接自动登录，因此每次模型聊天都是真正的 agent 会话：历史、profile、工具和记忆一应俱全。每张服务卡片还可以把聊天切换到其他 **聊天框架（chat harness）** —— **OpenCode**、**OpenClaw** 或 **OpenHands**（实验性）—— 都可以在安装器区一键安装，预先接入同一套 OpenViking 长期记忆，并打开该框架自己的、挂接到该服务的 Web UI。带网页界面的运行中媒体引擎（KoboldCpp、ComfyUI、Radiance、Paiton 等）也会出现在同一个侧边栏列表里，点击即打开各自的界面。

### 添加新模型

点击 **添加服务（Add Service）**，选择后端（如 vLLM）、模型和要使用的 GPU。管理器会自动帮你找到模型（它会扫描你的模型目录）并自动生成启动/停止脚本。你也可以浏览文件系统，指向扫描没找到的模型。

### 一键安装工具

页面底部的 **安装器（Installers）** 区域可以安装：

- **vLLM** —— 高性能 LLM 推理引擎。安装器会自动为你的 GPU 选择正确的 wheel（AMD ROCm 或 NVIDIA CUDA）。AMD 用户还可以加装 Paiton 插件（提升量化模型性能），以及可选的 Qwen 工具（Qwen-Agent + Qwen Code，指向本地端点）。vLLM 卡片还有 **下载 vLLM 模型（Download a vLLM model）** 下拉菜单 —— 从精选的最新模型列表（Qwen 3.5/3.8、Gemma 4 等）中选择 Q4/4-bit 量化版本，一键下载。
- **Hermes Agent + Web UI** —— AI 助手及其浏览器工作区（端口 9120）。
- **OpenViking —— Hermes 记忆** —— Hermes 的长期记忆：OpenViking 服务器（端口 1934）、CPU 嵌入服务（bge-small-en-v1.5 GGUF 经 llama.cpp，端口 8091，零 VRAM）、Hermes 记忆插件以及 Hermes 记忆配置。全部以 systemd 用户服务运行，自动重启。
- **ComfyUI** —— AI 图像/视频生成框架。安装后，ComfyUI 卡片（服务区域下方）有 **启动（Start）** / **停止（Stop）** 按钮：启动时弹出 GPU 选择器让你选择运行在哪张卡上，**打开 UI（Open UI）** 在新标签页中打开 Web 界面。
- **LM Studio + Beledarian Suite** —— LM Studio 应用（任意 Linux 发行版）外加 Beledarian 工具箱（agentic AI 工具套件）。LM Studio 卡片还有 **下载 LM Studio 模型（Download an LM Studio model）** 下拉菜单 —— 从精选的 GGUF 模型列表（Qwen 3.5/3.8、Gemma 4 等）中选择 Q4 量化版本，一键下载。
- **Paiton（发布模型）** —— 以 Docker 容器方式运行任何 Paiton 发布模型：从下拉菜单中选择（Qwen4 35B-A3B（3-bit W3A8 或 4-bit W4A8）、Qwen3.8 27B（3-bit W3A4 或 MXFP4）、GPT-OSS 20B、MiniCPM5 2B、Ornith 1.5 35B、Qwen3-Coder 30B、Qwen3.8 NEO CODER MAX），安装器会拉取固定的 Paiton vLLM 镜像并启动服务器。卡片上有一个 **下载（Download）** 按钮，可以拉取镜像并下载模型权重（不启动容器），模型下拉菜单会显示每个模型的量化位数和下载大小。需要 Docker 和 AMD GPU。

- **Hermes VCC —— 即时压缩** —— Hermes Agent 的确定性上下文压缩引擎（零 LLM 调用、毫秒级），可选择安装到哪个 profile，切换 **VCC engine** 开关后重启网关生效。
- **Radiance（AMD 多卡）** —— 高吞吐推理引擎：一个模型以 tensor-parallel 方式跨多块 AMD GPU 运行，上下文最长 100 万 token。安装器拉取 Radiance Docker 镜像；卡片上的 **下载（Download）** 按钮从精选列表获取模型。需要 Docker 和 AMD GPU。
- **llama.cpp（llama-server）** —— 从源码为你的 GPU 厂商构建（AMD 上用检测到的 `gfx*` 架构启用 ROCm，NVIDIA 上用 CUDA，其余用 CPU）；双卡时默认按层切分管线并行。卡片带 **下载 GGUF 模型（Download a GGUF model）** 下拉菜单（Qwen4 35B-A3B 等多种量化），下载到 llama.cpp 与 Ollama 共享的 `~/models/gguf` 目录，GGUF 下载不重复。
- **Ollama** —— 官方 linux-amd64 发行版，捆绑 ROCm 与 CUDA 运行时并在 serve 时自动选择；OpenAI 兼容 API（端口 11434）。卡片带与 llama.cpp 相同的共享 **下载 GGUF 模型** 下拉菜单。
- **Speed（GuideLLM 基准测试）** —— 服务卡片 **Benchmark（基准）** 按钮背后的负载测试引擎：安装进专用 venv，不运行时不占资源。

每张卡片显示该工具是否已安装，并有一个小的 **Website（网站）** 链接，点击后在新标签页中打开项目官网，安装前可以先看看这个工具是什么。安装、更新或模型下载进行中时，卡片会原地跟踪：**日志（Logs）** 打开实时日志对话框（可随意关闭再打开 —— 任务在后台继续运行），**停止（Stop）** 可中途取消正在进行的任务（包括下载）。

### 卸载工具

每张卡片都有一个 **卸载（Uninstall）** 按钮（带确认对话框），可以撤销安装：

- **vLLM** —— 移除 venv 及其包（勾选"删除 venv"可一并删除文件夹）。
- **Hermes** —— "卸载"会安全地禁用 webapp，不会移除正在运行的 agent。
- **OpenViking** —— 停止并移除服务器 + 嵌入服务以及 Hermes 插件，并重置 Hermes 记忆配置。除非勾选"删除记忆数据"，否则你的记忆数据（`~/.openviking`）会被保留。
- **ComfyUI** —— 移除 venv 及其包（勾选"删除 checkout"可一并移除包含自定义节点、输出和配置的 checkout）。
- **LM Studio + Beledarian Suite** —— 移除应用和 Beledarian Suite 克隆。你的模型（`~/.lmstudio/models`）和设置会被保留。

### 卸载管理器本身

要从系统中移除管理器（逆转 `setup.sh`），在仓库目录中运行：

```bash
./uninstall_manager.sh            # 停止 + 禁用服务，移除 units
./uninstall_manager.sh --remove-venv   # 同时删除 Python venv
```

这**不会**删除仓库本身（你的克隆、`config/` 和 `services.json`）—— 完全清除需手动删除文件夹。已安装的 AI 工具（vLLM venv、Hermes、ComfyUI、LM Studio）和你的模型绝不会被触碰。

---

## 支持的后端

| 后端 | 说明 |
|------|------|
| **vLLM** | 高性能 LLM 推理（大多数用户的首选） |
| **Radiance** | 高吞吐多卡推理 —— 一个模型 tensor-parallel 跨多块 AMD GPU，上下文最长 100 万 token |
| **Paiton** | 快速量化模型服务，发布模型以 Docker 容器运行 |
| **Strata** | 本地 AI 引擎（聊天、代码、图像），OpenAI / Anthropic 兼容 API，以 Docker 容器提供服务 —— 按你的 GPU 家族选择镜像 |
| **Ollama** | 流行的本地 LLM 运行器 |
| **LM Studio** | 带内置服务器的 GUI LLM 运行器 |
| **llama.cpp** | 轻量级 CPU/GPU LLM 推理 |

任何有启动/停止脚本和端口的服务都可以管理 —— 上面列出的后端有额外的集成（模型扫描、聊天等）。

> **Intel 显卡：受支持，但有限。** 管理器会检测 Intel 显卡，并在每张卡片上点亮 Intel 徽章；部分后端可使用它：llama.cpp（SYCL/Vulkan）、LM Studio、Strata（SYCL 镜像），以及 SGLang、InvokeAI、llamafile、Fugue 等媒体后端。Ollama 的 Intel 路径依赖社区构建。AMD（ROCm）与 NVIDIA（CUDA）路径仍是一线支持 —— 安装 wheel、按厂商划分的性能预设和指标都围绕它们构建 —— 而 Radiance、Paiton 仅限 AMD，TensorRT-LLM 仅限 NVIDIA。

> **注意：** 界面里的 **安装器** 覆盖 vLLM（含可选 Paiton 插件）、Paiton 发布模型、Radiance、Hermes、Hermes VCC、ComfyUI、OpenViking、LM Studio + Beledarian Suite、Speed（GuideLLM）、llama.cpp、Ollama，以及模型工具（Codex CLI、Aider、Qwen 工具）。

---

## 故障排查

**页面白屏或样式丢失。**
前端构建没有完成静态资源拷贝。运行
`cd frontend && bash build.sh` 然后刷新页面。

**GPU 信息不显示。**
确认终端里能运行 `rocm-smi`（AMD）或 `nvidia-smi`（NVIDIA），且当前用户有权限运行。

**某个服务启动不了。**
先看该服务的 **日志** 按钮 —— 错误几乎都在里面。常见原因：端口已被占用、GPU 正被其他模型占用、模型路径错误。

**改了配置文件但没生效。**
管理器只在启动时读取 `config/services.json`。点击侧边栏底部的 **重启管理器（Restart Manager）**（或用 *添加服务* 对话框，它会自动重启）。

**改了配置后界面空白 / 显示旧的服务。**
同样 —— 点 **重启管理器**。

---

## 开发者指南

### 手动安装

```bash
pip install -r requirements.txt
cd frontend && npm ci && cd ..

# 构建前端（把静态资源拷进 standalone 包并重启前端服务 ——
# 不要直接运行 `npx next build`）
cd frontend && bash build.sh && cd ..
```

端点：**UI** 在 http://localhost:3000，**后端 API** 在
http://localhost:9000。

### systemd

`setup.sh` 安装两个 **用户级** 服务（`vllm-manager-backend`、
`vllm-manager-frontend`）并启用 linger，让它们在注销后继续运行。
仓库里也有系统级 unit（`vllm-manager-{backend,frontend}.service`），
如果你更喜欢 root 级服务。

```bash
systemctl --user status vllm-manager-backend
systemctl --user restart vllm-manager-frontend
```

### 配置

服务定义在 `config/services.json`（见
`config/services.json.example`）。每个条目：

```json
{
    "my-model": {
        "name": "我的模型",
        "port": 8000,
        "start_script": "/path/to/start.sh",
        "stop_script": "/path/to/stop.sh",
        "log_file": "/path/to/log.log",
        "process_pattern": "vllm serve.*MyModel",
        "gpus": [0]
    }
}
```

> **提示：** `process_pattern` 用 `pgrep -f` 匹配，必须能唯一识别*本*服务的进程。如果两个服务运行同一个二进制（例如两个 Paiton `paiton-qwen38 serve` 实例在不同端口），请用端口限定模式——`paiton-qwen38 serve.*--port 8000`——否则仪表盘会在另一个服务运行时错误地显示本服务为"运行中"。

界面里的 **添加服务** 对话框会自动生成这样的条目。

### 后端 API（速查）

| 端点 | 用途 |
|------|------|
| `GET /api/services` | 所有服务 + 实时状态（运行/停止、PID、CPU、内存） |
| `POST /api/service/{key}/start` · `/stop` | 启动或停止服务 |
| `GET /api/service/{key}/logs?lines=200` | 最近的日志行 |
| `GET /api/gpu` | 每块 GPU 的信息（显存、利用率、温度、功耗） |
| `GET /api/system` | CPU / 内存 / 磁盘使用 |
| `GET /api/models` | 已安装模型扫描（HF 缓存、GGUF 目录、loader API） |
| `GET /api/models/browse?dir=/path` | 列出目录（手动选模型） |
| `GET /api/installer/status` · `POST /api/installer/{vllm,hermes,comfyui,lmstudio,openviking,paiton}` · `POST /api/installer/uninstall`（kind: vllm, hermes, comfyui, lmstudio, openviking） | 安装器 |
| `POST /api/installer/paiton-download`（body: `{"model": "<slug>"}`） | Paiton 模型权重下载器（拉取镜像 + 下载权重，不启动容器） |
| `GET /api/comfyui/status` · `POST /api/comfyui/start`（body: `{"gpu": <index>}`）· `POST /api/comfyui/stop` · `GET /api/comfyui/logs` | ComfyUI 启动/停止 + 日志 |
| `GET /api/hermes/webapp-link?profile=<name>` | Hermes Web UI 的一次性链接 |

### 项目结构

```
LLM-Manager/
├── app.py                     # Flask 后端 (:9000)
├── installer.py               # 安装/卸载任务运行器
├── loaders/                   # 后端加载器 (vllm, ollama, lmstudio, llama_cpp)
├── frontend/                  # Next.js 前端 (:3000)
│   └── build.sh               # 构建 + 拷贝静态资源 + 重启服务
├── templates/                 # 每个模型的网页聊天
├── config/
│   ├── services.json          # 你的服务配置
│   └── platform.json          # 模型扫描目录 + 端口
├── scripts/                   # 生成的启动/停止 + 安装器脚本
├── setup.sh                   # 首次运行安装器
└── vllm-manager-*.service     # systemd unit（系统 + 用户模板）
```

---

## 贡献

欢迎提交 Issue 和 Pull Request —— 见
[Issues](https://github.com/SliverFold/LLM-Manager/issues)。

## 致谢

本项目是 [Hou Shihao](https://github.com/shihaohou) 的
[vllm-model-manager](https://github.com/shihaohou/vllm-model-manager-) 的 fork，
感谢原作者的出色工作。

## License

MIT —— 见 [LICENSE](LICENSE)。

## 更新日志

- 0.5.408–0.5.437 (2026-12-10):**AppImage 打磨 + 新增印地语** —— 聊天标签现在以引擎命名(Strata、ComfyUI、Ollama……),若该 Web UI 已在运行则直接复用;升级 AppImage 后下次启动真正生效(修复静态清单陈旧问题);窗口改用持久化 WebEngine 配置文件(磁盘缓存 + GPU 光栅化 —— 聊天标签约 0.6 秒打开,原约 1.5 秒);新增语言:**印地语(हिन्दी)**,完整 938 键翻译(第 10 种语言)。详见 [CHANGELOG.md](CHANGELOG.md)。
- 0.5.377 (2026-12-07):**修复三个无法启动的媒体后端,并修正「打开界面」的错误跳转。** MusicGPT 原先以
  `-p <端口>` 启动,而它把 `-p` 解析为提示词参数(报「unexpected argument -p found」),现改用 `--ui-port` 与
  `--ui-no-open`。Llamafile 同样是该参数错误(llama.cpp 的 `-p` 是提示词,端口应为 `--port`),并标记为
  **「实验性」**:通用 llamafile 是 APE 二进制,系统缺少 binfmt APE 处理器时内核会把它交给 Wine,于是弹出
  Wine/.NET 安装提示后毫无动静。Fugue 的生成辅助程序报「execve: Permission denied. Install fugue (it has
  fugue-helper-vulkan)」,因为 `FUGUE_HELPER` 指向的是解压出的**目录**而非其中的可执行文件;现已解析为真实文件
  (优先使用上游的 `~/.local/share/fugue/helper`)。媒体卡上的「打开界面」此前对已安装后端会打开项目主页
  (KoboldCpp → GitHub,LocalAI → localai.io),现与侧边栏一致打开本地 UI 端口,仅对无网页界面的后端保留主页。
- 0.5.376 (2026-12-07): **Radiance 与 Paiton 媒体引擎加上「实验性」标记** —— 引擎选择器旁多了一枚琥珀色标签,
  说明文字下方另有一行通俗说明(「启动、停止与日志可用,但管理器内没有该引擎的界面 —— 生成需通过其自身的 API,结果随响应返回,
  不会进入画廊。可能会有不完善之处。」),下拉菜单两项也带上同样的提示文字,侧边栏对应行改为「实验性」标签。ComfyUI 与已安装的
  媒体后端保持原有标签:它们自带界面,且已在本机验证。该标记由 `/api/media/status` 提供,要按引擎取消只需改后端一行。九种语言均已本地化。
- 0.5.375 (2026-12-06): **「日志」按钮移出「快速上手」面板**,改放到侧边栏顶部、LLM Manager 图标下方,
  查看管理器自身日志从「两步藏在帮助面板里」变成「任意位置一键可达」。
- 0.5.374 (2026-12-06): **侧边栏新增「日志」按钮**(位于 LLM Manager 图标下方) —— 在仪表盘里直接查看管理器自身日志(systemd 用户日志),
  可在「后端 / 网页界面」之间切换并实时跟踪,排查启动失败不再需要开终端;新增 `/api/manager/logs` 端点
  (单元白名单、行数上限)。轮询器不再每 5 秒输出一行(此前占后端日志 65%),仅在状态变化时记录。
  更新检查的提交与差异列表上限 200 行,仓库落后过多时不会向卡片推送 133 KB 载荷。

- 0.5.373 (2026-12-05): **后端性能全面优化** —— 仪表盘稳态 CPU 降低约 5 倍(约 1.3 → 0.26 核),所有卡片响应更快。GPU 指标直接读取 sysfs/hwmon —— 每次轮询不再启动 rocm-smi 子进程(显卡名称缓存 1 小时,利用率/温度/功耗/频率逐卡直读,AMD 功耗上限探测每小时一次,不再反复改写 pp_dpm_sclk);服务 CPU/内存共用一次 psutil 快照;逐进程显存探测去重(5 秒 TTL);LM Studio 端口探测改用 urllib,不再调用 curl。前端轮询的所有端点都加了短 TTL 缓存:模型扫描 15 秒并与模型地图共用、加载器检测 30 秒、安装器检测按下拉组合各缓存 30 秒(两个标签页不再互相挤掉缓存)、媒体状态 3 秒两个轮询器共用、Strata monitor 快照 1 秒内去重。vLLM 版本探测改为读取 pip 元数据,不再 import vllm+torch —— 5 CPU 秒降至 0.04 秒。API 改用多线程 waitress 替代 Flask 开发服务器:模型加载期间不再出现单线程导致的「connection failed」闪烁。
- 0.5.372 (2026-12-05): **顶栏新增「全部更新」按钮**(位于 Manager 样式切换左侧)—— 一键按顺序更新所有已安装工具,每个工具走自己卡片的更新路径:pip/uv 工具留在各自 venv,vLLM 保持检测到的 wheel 通道,Strata 检查 GitHub 发布并拉取新的 ROCm 镜像(显示旧→新标签),Paiton 拉取仓库,已安装的媒体后端重跑安装脚本。刻意串行执行(同一 venv 内两个解析器会冲突),页面刷新不影响,弹窗实时记录每个工具的结果 —— 已更新 / 已是最新 / 已重装 / 失败 / 已跳过 —— 并以解析器的 'Successfully installed …' 行作为备注。「当前工具完成后停止」在工具之间安全中断,绝不会杀死半完成的 pip 升级。
- 0.5.371 (2026-12-05): **Qwen4 35B-A3B 上线 Paiton 与 Strata 下载卡片** —— 补齐 Qwen4 全后端覆盖(KoboldCpp、Llamafile、SGLang、TensorRT-LLM、Basalt、Radiance、vLLM、LM Studio 此前已有):Paiton 卡片现在以官方 `Qwen4-35B-A3B-rocm10-vllm029-20261205-r1` 发布领头 —— **3-bit W3A8**(~41 GB,285 tok/s 解码,500K 上下文,默认)与 **4-bit W4A8**(~45 GB,精度最高,262K 上下文),均排在下拉首项,并进入添加服务目录。权重由镜像自身在首次启动时校验下载到 `~/paiton-models/qwen4-35b`,服务经发布自带的 `run-qwen4-35b.sh` 启动器(`--weights 3bit|4bit` 切换),显存估算已识别新的上下文上限(499712 / 262144)。Strata 卡片镜像 **0.2.24 → 0.2.27**(首个发布带 Qwen4 引擎的 `rocm-gfx120x` 构建;0.2.26 跳过了 gfx120x),模型选择器新增五个 Qwen4 版本置顶:Strata 自有 **Compact / Balanced / Ultra** `.strata` v1.2 包,以及 Unsloth 的 **UD-Q4_K_XL / UD-IQ4_XS** GGUF —— 大小为容器自身的下载数学(已验证:gfx120x 试跑可启动 `qwen4-35b-a3b/Compact`,自动拉取 384 MB 的 `strata-q4-lite` 引擎,Compact 报 33.6 GB)。
- 0.5.370 (2026-12-05): **顶栏新增"模型"下拉菜单** —— HuggingFace 按钮改为"模型":点击展开下拉,首项是 Hugging Face,下面列出入门弹窗里的全部来源(ModelScope、Civitai、Ollama、Kaggle、GitHub、NGC、LiblibAI、Tensor.Art),点击任意项在新标签页打开。另外:模型地图每个展开分区现在是短小的可滚动列表(最多约10行),不再把卡片撑出屏幕。
- 0.5.369 (2026-12-05): **媒体策展:帧序列默认折叠** —— 帧序列列表(动辄十几组帧转储)现在默认折叠,标题行显示数量;开合选择会被记住(存储键已升版,每个浏览器都会先获得一次新默认值)。
- 0.5.368 (2026-12-05): **模型地图:系统数据可折叠** —— Docker/venv/内存/聊天区块与其他分区一样带折叠箭头,默认折叠;标题行仍显示条目数与总大小,开合选择会被记住。
- 0.5.367 (2026-12-05): **模型地图:rogue 模型默认折叠** —— 所有分区(位置、rogue、系统组)现在默认折叠;手动打开的分区会保持打开,选择按浏览器及仪表盘设置存储记忆。
- 0.5.366 (2026-12-05): **模型地图:紧凑布局 + 路径点击打开文件管理器** —— 各位置的容量条形图合并为位置标题内的迷你条;模型条目压缩为单行(名称 · 路径 · 格式 · 大小);点击任意路径(模型文件、rogue 文件、venv、OpenViking 数据)或位置的文件夹图标,即通过新增的 `/api/models/map/reveal` 端点在桌面文件管理器中打开其所在文件夹(路径须存在,文件打开其父文件夹;仅限回环地址)。
- 0.5.365 (2026-12-05): **所有后端真实吞吐指标 + 零摩擦智能体聊天 + 全部 76 条安全公告清零** —— 吞吐卡片现在会在 llama.cpp 系引擎前运行一个轻量**指标 shim**（端口 = 服务端口 + 1000；默认关闭，LM Studio 卡片默认开启）：所有请求原样转发，同时实测**TTFT**（首个流式 token）、由引擎自身 token 计数推算的 **prefill 速度**和解码 tok/s —— 此前只显示解码速度的 llama.cpp / Strata 卡片现在也有 TTFT 与 prefill。**缓存命中只在后端真实上报时才计入**：按各引擎 `/metrics` 输出自动分类（vLLM、Paiton、Strata 上报；llama.cpp 从不输出该指标），不上报的引擎显示**破折号**，并从卡片与账本的每一级平均中剔除——缺失指标不再以隐形零值拉低缓存平均值。卡片提供 **shim 开/关按钮**（展开箭头旁的电源图标，悬停说明其仅做测量、不缓存、不改流量），关闭后 tok/s 回退到原始后端路径。**平均缓存命中率**现为按服务持久化账本（累计 cached/已知输入 token），同时显示在吞吐卡片与 Totals 卡片；**云端对比按实测命中率混合各厂商的缓存输入折扣价**，并在混合价格旁标注系统缓存均值。**所有聊天路径均已计量** —— Hermes 聊天会话 token 汇入同一账本。智能体聊天开箱即用：**OpenClaw** 网关免回环鉴权运行、安装器将其模型固定为所点服务卡片（此前默认指向不存在的 OpenAI 模型，回复总以「nothing returned」失败）；**OpenHands Agent Canvas** 每次点击聊天时**预置 LLM 配置档**（`openai/<实时模型 id>` 指向卡片端点，shim 端口在监听时优先），其「Add LLM API key」清单步骤自动完成；**opencode** 按服务自动创建临时工作区（`~/opencode-workspaces/<service>`），项目选择器不再阻塞首次聊天；**OpenViking MCP 在启动后自动接入全部四个聊天框架**（Hermes 配置档经插件配置+网关重启、opencode `mcp.openviking`、OpenClaw `gateway.mcp.servers.openviking`、OpenHands `/api/settings/mcp/openviking`），Manager 的 OpenViking 密钥绝不写入任何框架配置文件。**安全：默认分支全部 76 条 Dependabot 告警清零**（5 critical、33 high —— `next` 16.1.4 → 16.4.5 及全部传递依赖修复：sharp、postcss、nanoid、js-yaml、cross-spawn 等）；`npm audit` 报告 0 漏洞，Python 侧无公告。
- 0.5.364 (2026-12-04): **媒体卡片：内联 GPU 选择器、LLM 提示、端口移至底部** —— 媒体生成卡片上的每个引擎（ComfyUI、Radiance、Paiton 及已安装的 Web 后端，含 AppImage——同样通过固定的 HIP/CUDA_VISIBLE_DEVICES 生效）都带有内联**硬件下拉框**：列出每张卡及其空闲显存，默认预选最空的卡；Radiance 额外提供**双卡 · TP2** 组合（目前唯一支持张量并行的引擎）。旧的 Start 弹窗已移除。卡片自上而下的阅读顺序：硬件徽章 → **GPU 选择器** → **⚡「让你的 LLM 替你运行它们」**提示 → 描述 → 模型选择器（如需要）→ 计数；**API :端口** 位于底部左侧，与右侧的 Generated: 计数相对（Fugue 这类无端口应用不显示）。所有「未运行 / 先安装 / 启动后查看统计」之类的文字已移除——Stopped 徽章与 Start 按钮已经说明了状态。卡片头部现在会换行，不再把控件挤出卡片。硬件徽章下方新增**照片/视频/音频能力徽章行**（照片黄色、视频紫色、音频橙色；支持时高亮加描边，不支持时为浅色底）——由各引擎的模型目录实时推导（Paiton/Radiance 的 kind、后端目录的 `kind` 字段），不会与应用实际能力脱节。能力徽章与硬件徽章同处一行（厂商居左、能力居右），且底部左侧的 **API :端口** 现在对每个有端口的应用**即使停止也照常显示**（ComfyUI 回退到默认 :8188，Paiton 显示所选启动器的端口）——直接列出各应用占用的端口，便于在建服务卡片前避开冲突；两个真正无端口的应用（Fugue 桌面应用、DiffRhythm 脚本）不显示。侧边栏**模型聊天**列表：行列表固定的 12rem 滚动框改为**视口自适应上限**（`calc(100dvh - 34rem)`），列表只占用 GPU 与系统监视器卡片之外的剩余空间——它们不会被挤出屏幕；正常高度下所有启动器行一次性全部可见（仅超长列表在列表内部滚动），已安装且有 Web UI 的应用即使停止也保留该行（灰显）。完全没有 Web UI 的应用（Fugue AppImage、DiffRhythm 脚本）不再显示侧边栏行——无从启动。每一行（无论服务还是媒体）都带有 **↑** 上移按钮，保存的顺序（config/chat_order.json）现在混合了服务键与媒体键（`comfyui`、`radiance`、`paiton-<slug>`、`backend-<slug>`），媒体启动器可在聊天按钮之间上移。侧边栏底部：**Restart Manager** 按钮现在紧贴底部区块（不再浮在监视卡片之后），「最后更新」标签改为**「刷新速度」**——1/2/3 圆点即可选的轮询速度（右侧时钟仍显示最近一次刷新时间），与 Restart 按钮几乎贴合。**系统监视器**标题为**粘性定位**——GPU/内存/存储行在其下方滚动时，标题始终固定在面板顶部。侧边栏各滚动区（聊天列表、监视面板、入门弹窗）均加了 **overscroll-contain**——滚到尽头后鼠标滚轮不再「外溢」带动旁边的主面板。**主窗口卡片现可排序**：除服务卡片（始终固定在最上方）外，每张卡片右上角带一个小 **↑** 按钮，与上方卡片互换——左列可任意排列媒体生成、后端/前端/系统安装器卡片与媒体管理卡片（展开的安装器始终跟随其选择卡片），右列可排列 Totals、吞吐、基准与 LiveBench。顺序保存在后端（config/card_order.json，/api/card-order），随仪表盘进入任何浏览器。**↑** 按钮现位于卡片**内部**左上角、标题图标正下方（卡片内容左侧留白略增，避免被遮挡）；**所有折叠卡片的高度与 Totals 卡折叠时一致**——整行统一，完全折叠时按钮仍有空间。**媒体生成卡片现也可折叠**（标题行带折叠箭头；引擎选择器、Running 徽章与 Start/Logs/Stop 保留在标题行，状态记忆）。折叠卡片现在整行观感统一：每张卡内容**沿 Y 轴居中**（标题不再顶格、下方留空），所有卡片标题统一为粗体显示字体（此前 Media Curation、LiveBench、Benchmark Scores、Model Map 为细体），图标/标题/搜索框**紧贴 ↑ 按钮**（标题行左内边距减半——内容从按钮右侧 4px 处开始），并且**每张主窗口卡片右缘都有可点击的折叠箭头**——三个安装器选择卡也新增了该箭头（展开时收起安装器卡片；折叠时打开安装器选择器）。侧边栏 **Restart Manager** 按钮**高度降低**（宽度不变）。**服务卡片**折叠后也与其他卡片同高：固定为 **89px**，Start/Stop、聊天工具选择、Logs、Benchmark 排成一行——上下文数值与 **删除服务** 仅在展开时出现（破坏性操作不应紧贴折叠态的快捷按钮）。折叠/展开现在**零位移**：每张卡片拥有固定的头部区域（89px 行内的 73px，内容垂直居中），标题、搜索框、箭头与 ↑ 按钮在折叠或展开时始终停留在同一像素位置 —— 卡片只向下增长。媒体生成卡片的折叠箭头不再换行（固定在标题行右缘）。三个安装器选择卡**跨刷新记住打开的安装器**（不再强制展开）。前端安装器下拉选项去掉版本号（仅保留标签），媒体管理卡的搜索框移入标题行（折叠/展开均可见），媒体徽章位于筛选按钮下方。README 更新日志：较早版本收起在“历史版本”折叠块内。
- 0.5.363 (2026-12-04): **真实硬件容量** —— 服务卡片的 **本机（This machine）** 区块（及其所有容量标签）此前按字节 ÷ 1e9 换算，32 GB 的 R9700 显示为 34.2，16 GB 的 9070 显示为 17.1，64 GB 内存显示为 65.8。现在内存与所有显卡（rocm-smi、nvidia-smi、PCI/DRM 回退）都按产品标称容量报告：先换算为二进制 GiB，当测量值能解释 ≥90% 的标准档位时就向上取整到最近的标准容量（驱动和内核会保留一部分，64 GB 的机器如实报告 62.7）；异常的读数保持原样、不强行套用。本机现在显示 64 GB 内存 + 2 卡共 48 GB 显存（32 + 16），约 112 GB 可驻留。实时用量仪表（系统监视器内存条、空闲显存选择器、容量估算）刻意仍按真实字节计量——它们度量的是实际存在的东西，而非包装标称。
- 0.5.362 (2026-12-04): **媒体管理卡片** —— System Information 之下新增可折叠卡片（同宽、默认收起），汇总所有媒体生成器产出：ComfyUI 输出目录、每个已安装媒体后端的输出目录，以及平台配置 `media_gallery_dirs` 中额外添加的文件夹。零散文件以懒加载缩略图磁贴展示（图片用 Pillow 抽帧，视频用 ffmpeg 首帧），灯箱可播放图片/视频/音频并用左右方向键切换；含 100 个以上编号文件的文件夹（帧转储）折叠为单行，附样例缩略图、数量与大小。可按类型/应用/名称过滤，按最新/最早/最大排序，支持多选；任何条目可移入桌面回收站（可还原，绝不 rm）或在文件管理器中定位。扫描结果带 60 秒 TTL 缓存并有手动重扫按钮；缩略图存放于 config/media-thumbs，以路径+时间戳为键，按月清理。

<details><summary><b>历史版本</b>（点击展开）</summary>

- 0.5.361 (2026-12-04): **模型扫描覆盖所有硬盘** —— 模型地图现在除了配置的模型目录，还会遍历所有已挂载的数据盘（`/run/media` 下的设备：机械硬盘、闲置 NVMe、U 盘），卡片上每块盘显示容量/剩余并提供 **扫描已挂载磁盘** 的单独开关，无需卸载即可排除某块盘。llama.cpp/Ollama 的 **下载 GGUF 模型** 卡片新增 **下载到** 选择器，数据来自同一组扫描根 —— 可选择新 GGUF 落到哪块盘，而不再固定 `~/models/gguf`。磁盘遍历会跳过重量级目录（Steam 游戏库、缓存、点目录），一块 931 GB 游戏盘的地图扫描从 4 分多钟变为瞬间完成；llama.cpp 下载状态检查也把每个模型的递归搜索改为一次索引遍历（同一块盘上 60 秒以上 → 约 20 毫秒）。
- 0.5.350–0.5.360 (2026-12-04)：**基准测试上下文** —— 每次基准测试在启动时把自身配置烙印进报告：实际使用的 GPU 卡（型号、显存、**功率上限 W**——超频/降压会改变结果）、CPU 型号、非默认的 Flags/Options，以及本次运行使用的 tokenizer。该上下文以硬件徽章出现在 **Recent Runs（历史运行）** 每一行（完整细节见悬浮提示），出现在 Benchmark 卡片 **Run（运行选择）** 下拉的每个选项上、柱状图悬浮提示里，以及对比表格的元信息行。运行选择器现在对**两个**对比列都生效，且适用于**任意**模型组合——可以把同一模型在不同显卡上的历史运行并排比较，而不再只是"最新 vs 上一次"。AMD 功率上限读取显卡 sysfs `power1_cap`（rocm-smi 不输出上限），NVIDIA 读取 nvidia-smi `power.limit`。 **系统监视器磁盘** —— 磁盘行改为每块物理硬盘一行：所有真实块设备（NVMe/SATA/……），无论是否挂载，均显示型号、挂载点与已用/总量；未挂载的盘以暗淡行显示，闲置容量一目了然。硬盘经 /sys/class/block 发现，挂载按父设备归并，因此 btrfs 多子卷挂载也只算一块盘。（0.5.360）
- 0.5.289–0.5.349 (2026-12-04)：**后端深度** —— 服务卡片新增可折叠的 **Flags/Options（参数/选项）**（带 **Default** 一键复位）、厂商配色的 **硬件徽章**（本机的厂商高亮；运行中的服务点亮其实际硬件）与厂商专属参数片段；llama.cpp/Ollama 卡片新增共享的 **下载 GGUF 模型** 下拉菜单（精选 Qwen4 35B-A3B 等多种量化，下载进共享的 `~/models/gguf`），并新增 **停止（Stop）** 按钮可中途取消安装/更新/下载；**Generation Throughput** 现在计量所有能上报指标的后端（llama.cpp 经 Prometheus `--metrics`：缓存命中率、token 计数、队列指标；Strata、Paiton、Radiance 同样支持；Ollama 上游没有指标接口，其卡片只显示模型 + 显存）；GuideLLM 安装卡片更名为 **Speed**；前端安装器选择器把 **Hermes VCC** 缩进归到 Hermes 之下并标注 (Chat/Agent)；Chat 选择器的上下位置现在会保存，**Logs**、**Benchmark** 与上下文读数移到了它旁边；服务卡片现在会 **记住你选中的卡片**（刷新或 Set/Start/Stop 后不再跳回最上面的服务）；快速速度基准测试把 tokenizer 一行标注为 **closest local match**（精确的 tokenizer 不一定在磁盘上——例如 GGUF 内置 tokenizer）；**Hermes Profiles** 卡片现在也把 **default** 根档案计入总数，与 `hermes profile list` 一致。
- 0.5.287–0.5.288 (2026-12-01)：**Ollama + llama.cpp 安装器** —— 所有第一方后端现在都可以在 UI 中安装；llama.cpp 按 GPU 厂商从源码构建，双卡默认按层切分管线并行；两者均支持 Install / Update / Uninstall，并符号链接到 `~/.local/bin`。
- 0.5.04 (2026-11-29)：每服务 VRAM 利用率滑块（0–100%，上限 97%）+ `POST /api/service/{key}/vram` 端点；服务卡片现在显示模型名称；Paiton Qwen3.8 27B 从 "big brain" 更名为 "3-bit W3A4"。
- 0.5.03 (2026-11-27)：所有后端的启动卡片上增加 KV 缓存 + 上下文长度控制；Paiton 卡片下载按钮（拉取镜像 + 下载权重，不启动容器）+ 模型下拉菜单显示量化位数/大小；Qwen3.8 27B MXFP4 权重选项；安装器按钮布局标准化；vLLM + LM Studio 目录新增 GPT-OSS 20B；端口限定 `process_pattern` 提示。
- 0.5.02 (2026-11-26)：模型下载器（vLLM + LM Studio，精选最新模型 Q4/4-bit 量化）、Paiton 发布模型安装器（任意模型，不仅 Qwen3.8）、恢复 fork-of 徽章。
- 0.5.01 (2026-11-26)：ComfyUI 启动/停止 + GPU 选择器、Open UI 按钮、OpenViking + LM Studio 安装器、LLM 管理器更新器。
</details>

