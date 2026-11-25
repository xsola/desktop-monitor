# Desktop Monitor

Desktop Monitor 将用户主动录制的 Windows 应用操作整理为活动时间线和可追溯的 Markdown／JSON 报告。

桌面客户端完成采集与前处理，服务端按批理解活动，并在需要时用截图核验证据。项目提供离线演示和 DeepSeek 模式。

## 系统组成

| 组件 | 职责 |
| --- | --- |
| Monitor Client | 在 Windows 主屏采集操作，压缩密集事件，关联并挑选截图。 |
| Desktop MCP | 本机服务。维护有界帧缓冲，并按用户点击的事件时间返回前帧。整屏采集需要支持显示器采集的 0.3.0 或更新版本。 |
| Monitor Server | 接收活动摘要与证据，通过 DeepSeek 分批分析并生成报告。 |

客户端用 WebSocket 发送活动摘要和证据引用。分析或报告需要尚未缓存的图片时，服务端按引用向客户端请求，客户端通过 HTTP 上传。报告保留总体摘要、异常发现和带审查附件的操作明细。

## 快速开始

需要 Python 3.11 或更新版本。真实桌面采集需要 Windows，离线演示可用合成数据运行。用选定的 Python 安装依赖后，即可从源码启动。

```powershell
python -m pip install -r requirements.txt
python run_monitor.py serve --demo
```

另开一个终端，在同一项目目录运行：

```powershell
python run_monitor.py demo
```

报告写到 `outputs/report.md`、`outputs/report.json`，图片在相邻的 `report.evidence` 目录。演示模式用固定模型响应走通 WebSocket、按需传图和报告生成。

### Windows 采集与 DeepSeek

将 `.env.example` 复制到本机 `.env`，为服务端填写 `DEEPSEEK_API_KEY`，再用 `python run_monitor.py serve` 启动真实模型。若想先验证 Windows 采集，可以继续使用 `serve --demo`。选图后由服务端发送给配置的模型，`MONITOR_VISION_ENABLED=false` 可停用视觉复核。

```powershell
python -m pip install -r ..\desktop-mcp\requirements.txt
python run_monitor.py record
```

默认持续录制整个 Windows 主屏。回到启动录制的终端按 `Ctrl+C` 停止采集并等待报告。需要沿用一小时的产品上限时，加 `--duration 3600`，单位是秒。切换应用不影响采集，窗口名用于报告上下文。需要限定到单个窗口时，先用 `python run_monitor.py windows` 找句柄，再显式传 `--window`。

省略 `--mcp-script` 时，Monitor 依次检查项目内的 `vendor/desktop-mcp/run_mcp.py`、同级仓库的 `../desktop-mcp/run_mcp.py`，以及当前 Python 环境中已安装的 Desktop MCP。它通过 stdio 启动找到的服务。其他布局可用 `--mcp-script` 覆盖路径，单独的 MCP 虚拟环境可用 `--mcp-python` 指定。

主屏模式只记录主屏上的鼠标操作和主屏前台窗口的键盘活动。指定单窗口时，该窗口需完整位于主屏且处于前台。服务默认绑定回环地址，跨机器部署需设置 `MONITOR_TOKEN` 并通过 HTTPS／WSS 反向代理。

### GitHub 仓库布局

两个并排的源码仓库适合日常联调。给读者提供可复现的联合演示时，可以在发布 Desktop MCP 后，把它作为 `vendor/desktop-mcp` 子模块，固定在包含 `run_mcp.py` 的已发布提交。维护者执行下面的命令，将占位符换成 Desktop MCP 的仓库 URL。

```powershell
git submodule add <Desktop-MCP-仓库-URL> vendor/desktop-mcp
```

提交 `.gitmodules` 和子模块引用后，读者用 `git clone --recurse-submodules` 克隆 Monitor。已克隆的仓库可执行 `git submodule update --init --recursive`。随后安装两套依赖，启动服务端和采集客户端。 [Git 子模块](https://git-scm.com/docs/gitsubmodules) · [递归克隆](https://git-scm.com/docs/git-clone)

```powershell
python -m pip install -r requirements.txt -r vendor/desktop-mcp/requirements.txt
python run_monitor.py record
```

## 证据图配置

在 [config.toml](config.toml) 的 `[evidence_image]` 设置尺寸、JPEG 质量和单张大小。默认按比例缩到 `1600×900` 以内，质量 `85`，单张上限 `1024 KiB`。更改后重启客户端和服务端。跨机器部署时使用相同配置，也可用 `python run_monitor.py --config path/to/config.toml serve` 指定文件，客户端同样支持该参数。

Desktop MCP 仓库的 `desktop-mcp.toml` 控制历史采集的目标帧率、尺寸、内存和回看时间。Monitor 默认使用 MCP 配置的帧率，可用 `python run_monitor.py record --fps 8` 为本次录制覆盖。要提高证据分辨率，采集上限也要相应调整。

## 设计与开发

- [系统架构](docs/architecture.md) — 模块图、会话协议、数据流与实现顺序。
- [处理细节](docs/processing.md) — 采样与批次参数、图片处理、模型输入输出和验收用例。
- [环境变量模板](.env.example) — 服务端 DeepSeek 配置。

```powershell
python -m pip install -r requirements.txt "pytest>=8,<10" "ruff>=0.11,<1"
python -m pytest -q
python -m ruff check run_monitor.py src tests
```
