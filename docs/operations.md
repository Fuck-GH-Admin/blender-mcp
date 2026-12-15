# Blender MCP 2.0.0 安装与维护

## 安装或升级

本版在 Linux 和 Blender 5.3 上验证。使用 Python 3.10 或更高版本和 uv。按需启动和快照恢复面向 Linux。启用图形界面还需要可用的桌面会话。

1. 升级前先保存原工程，备份外部资源、插件配置、历史目录和已使用的数据库。保留旧安装以便回退。
2. 从 [v2.0.0 发布页](https://github.com/Fuck-GH-Admin/blender-mcp/releases/tag/v2.0.0) 下载 `mcp-2.0.0.zip`。在 Blender 偏好设置的插件菜单中选择从磁盘安装，启用 Blender MCP。扩展 ID 沿用 `mcp`，安装到默认用户扩展库。托管启动会加载 `bl_ext.user_default.mcp`。
3. 下载同一版本的源码并解压，在仓库根目录执行以下命令。

```sh
uv sync --project mcp --locked
uv sync --project gpt_adapter --locked
```

安装完毕后参考[客户端配置](../readme.md#quick-start)。服务端包名为 `super-blender-mcp`，命令也可用 `blender-mcp`。请重启升级过的组件并刷新客户端工具目录。使用共享适配器时，检查 `blender_adapter_status` 的两端版本均为 2.0.0，工具数为 55。

## 运行方式

- 共享适配器通过 stdio 提供跨会话的项目和任务工具。客户端启动命令为 `uv run --locked --project gpt_adapter blender-gpt-mcp`。
- 本地原生接口可用 `uv run --locked --project mcp super-blender-mcp --profile core`。原生接口支持 `core`、`creator`、`asset`、`full` 和上游兼容的 `official`。使用项目目录时显式指定 `BLMCP_PROJECTS_DIR`。
- 使用已打开的 Blender 时先启动扩展服务，指定本机端口，调用实例列表核实目标后按实例 ID 获取。保持桥接服务仅供受信任的本机客户端访问。

| 环境变量 | 用途 |
| --- | --- |
| `BLENDER_PATH` | 本机 Blender 可执行文件路径 |
| `BLMCP_LAUNCH_MODES` | 设为 `background`、`gui` 或 `background,gui`。默认不启用托管启动 |
| `BLMCP_LAUNCH_PORTS` | 托管实例端口范围，例如 `9882-9887` |
| `BLMCP_LAUNCH_LIMIT` | 两种模式共用的托管实例上限，默认 6 |
| `BLENDER_MCP_PORT` | 已运行的扩展服务端口 |
| `BLMCP_SESSIONS_DB` 和 `BLMCP_JOBS_DB` | 分别指定会话索引和任务队列数据库 |
| `BLMCP_HISTORY_DIR` | 命名检查点存储目录 |
| `BLMCP_RECOVERY_DIR` | 启用逐步恢复记录和快照，指定独立目录 |
| `BLMCP_PROJECTS_DIR` | 工程产物与项目备注根目录 |

为不同部署使用独立的状态目录。保留旧文件路径，避免在两个运行中的服务间共用数据库。受限 Python 会检查可用操作，仍需核实脚本来源。原生兼容与开发选项可具有完整的本机权限。

## 交接与恢复

先用 `blender_projects_list` 查询作品，再核对版本、产物和快照。项目写入权同一时刻属于一个会话。正式交接时先查看最后的保存状态，等待任务结束，再关闭写入会话。关闭会话会释放其全部实例，保留进程和工程文件。接手流程见[项目交接指南](projects-and-handoffs.md)。

同一会话重启后可用原会话 ID 和新的请求 ID 调用 `blender_session_resume`。恢复到指定步骤时使用确认过的 `step_id`，检查恢复副本后再修改。出现结果未知的操作时先核对实际场景。快照可能占用大量磁盘，检查步骤回包中的 `snapshot` 和 `warning`。外部贴图、链接库与未保存的修改需要单独保护。

## 验证

在仓库根目录执行离线测试。完整依赖与 CI 步骤见[工作流](../.github/workflows/session-ownership.yml)。

```sh
uv run --locked --project mcp --with pytest python -m pytest -q tests --ignore=tests/integration --ignore=tests/test_blender_mcp_with_blender.py
uv run --locked --project gpt_adapter --with pytest python -m pytest -q gpt_adapter/tests
```

以下可选验收需要已安装匹配扩展的 Linux Blender，并使用新的测试目录。它会启动两个后台进程、创建样例、渲染预览、保存、交接和恢复。脚本结束时只清理测试启动的进程。

```sh
BLENDER_PATH="$(command -v blender)" gpt_adapter/.venv/bin/python scripts/validate_projects.py --isolated-test ./build/check-projects
```
