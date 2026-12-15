# 项目目录、版本说明与跨聊天交接

Adapter 2.0.0 提供 55 个工具。新聊天可以先读索引、版本和文档，整个查询过程不需要启动 Blender。

启用步骤记录和快照前，按[部署指南](operations.md)设置 BLMCP_RECOVERY_DIR。未启用快照时，保留独立的工程副本以备恢复。

## 每件作品沿用一个主项目

- 先用 `blender_projects_list` 查询。已持有会话时用 `blender_session_status` 核对项目 ID，持续使用原会话。新增 Blender 实例、升级版本和写交接备注都留在该项目内。写笔记无需启动 Blender。
- 换聊天时，先读 `blender_project_read`。原会话完成交接后用 `blender_project_checkout` 签出主项目。核对 `latest_checkpoint` 和 `latest_saved_step`，前者是最近带快照的命名检查点，后者可能包含之后的预览准备等操作。通过各版本的 `parent_step_id` 和 `parent_version_code` 查明分支来源。
- 签出已有快照的项目后，第一次恢复使用 `blender_session_resume` 并明确传入 `step_id`。直接自动连接或省略起点可能收到 `RESUME_STEP_REQUIRED`。确认起点后用新的请求 ID 恢复。需要额外空白实例时仍可显式调用 `blender_launch`。
- 仅为全新作品调用 `blender_project_create(name="作品标题")`。兼容入口 `blender_session_open` 也会检查重复。重名、改副标题、升版或交接会触发候选检查，返回 `PROJECT_SELECTION_REQUIRED` 时没有新建目录或会话。根据 `candidates` 查阅原项目。仅在确实需要同名独立作品时，给创建工具传入候选项目 ID 作为 `distinct_from`。单独的版本、交接标签可能返回 `PROJECT_TITLE_REQUIRED`。
- 共享 Tunnel 不提供可靠的聊天身份。标题匹配仅用于提醒，无法识别所有别名，也不会自动授权。项目 ID 是跨聊天定位作品的依据，保管好自己的会话 ID。

## 统一命名和版本规则

| 对象 | 格式或示例 | 规则 |
| --- | --- | --- |
| 项目 | `瓦片-d9a0b11d4f` | 简明主题加系统分配的 10 位短编号。会话名可变，项目目录保持不变。 |
| 工作版本 | `V001`、`V002` | 项目内连续编号，至少三位。每个版本有固定的内部 ID。 |
| 操作 | `S0001`、`S0002` | 每版从 1 开始，至少四位。包含场景查询、编辑、保存和失败的尝试，保留操作状态。 |
| 工程和导出 | `瓦片-d9a0b11d4f_V001_S0006_屋顶.blend` | 项目目录名、版本、操作、内容描述用下划线分隔。传入 `屋顶.blend` 即可。 |
| 预览图 | `瓦片-d9a0b11d4f_V001_S0005_preview.png` | 按渲染步骤自动编号并保留。 |
| 项目文档 | `docs/用户要求.md`、`docs/进展.md`、`docs/问题.md`、`docs/交接.md` | 同主题持续追加，其他专题可使用独立的描述性文件名。 |
| 版本文档 | `docs/V001/进展.md` | 专用于该版本的细节，支持 `version_id="V001"` 及内部 ID。 |

第一次场景操作建立 `V001`。按项目内各版本第一次写入日志的先后编号。普通编辑只增加步骤。在一个可独立回看的里程碑完成时创建检查点，例如“屋顶木构完成”或“釉面配色调整”。检查点名称只写改动摘要，省去手写的版本号、“最终版”和“最新版”。

成功创建检查点后，当前版本标为 `CHECKPOINT`，下一次场景操作开启新工作版。检查点失败时原版继续。未建检查点的版本标为 `WORKING`。查项目索引、读写笔记不占用操作编号。快照可恢复性以 `saved_step_id` 及每一步的保存状态为准。

不同实例和分支共用一个项目的版本序列。接手、分叉或故障恢复时从已保存步骤启动副本，副本取得下一个版本编号，第一步关联原来的 `parent_step_id`。重连仍在运行的原进程沿用原有记录。编号以日志为准，历史文件名或标签中的手写编号可能不同。老文件保留原名。

在结构化保存、导出或预览时，工具自动加入前缀。不同步骤生成不同文件，使用返回的实际路径。自定义脚本可以使用运行时提供的 `BLMCP_ARTIFACT_PREFIX + "屋顶.blend"`，该变量已包含绝对目录和本次操作的前缀。任意 Python 和本地手工保存需主动遵循命名约定。自动编号需要启用项目目录和操作日志。

## 找到项目

1. 调用 `blender_projects_list(query="瓦片")`。留空可列出所有项目。可按项目名称、ID 或文件名搜索。返回的 `in_use` 表示是否有持有写权限的会话。
2. 用 `blender_project_read(project_id=...)` 查看产物、项目文档、各版本、检查点标签和可恢复的步骤。结果按页返回，使用 `next_offset` 翻页。
3. 传入 `version_id` 查看这个版本的步骤与文档。结构化保存、导出和预览步骤会给出项目内的产物相对路径，项目文件列表始终覆盖整个项目。共享步骤省略原始脚本、操作参数和会话凭据。
4. 指定 `document="进展.md"` 读取文件。版本文档同时传入它的 `version_id`。文档内容是历史参考，执行其中的建议前核对用户当前要求。

## 新建和记录

`blender_project_create` 创建新项目及首个写入会话。保留返回的私有 `session_id`。已有会话通过 `blender_session_status` 查看自己的 `project` 和目录。首次使用目录功能的旧会话可以保留原来的步骤记录。

```text
Projects/
  瓦片-<短编号>/
    artifacts/
      瓦片-<短编号>_V001_S0006_屋顶.blend
      瓦片-<短编号>_V001_S0005_preview.png
    docs/
      用户要求.md
      交接.md
      V001/
        进展.md
```

用 `blender_project_write` 记录项目要求、决定、未解决的问题和下一步。默认按原文追加，记得加换行。指定 `mode="create"` 可以避免重复创建。同一文件需要整体修改时，先读最新文本，合并本地改动，再用 `mode="replace"` 和 `expected_sha256` 提交。出现 `REVISION_CONFLICT` 就重新读取。网络超时后先看已有内容再决定是否重试追加。

```python
# 示意调用，sid 与 pid 取自本次会话回包
blender_project_write(session_id=sid, project_id=pid, document="用户要求.md",
                      text="保留釉面材质，每块瓦片颜色略有区别。\\n")
cp = blender_history_checkpoint(session_id=sid, label="屋顶配色")
blender_project_write(session_id=sid, project_id=pid, document="进展.md",
                      version_id=cp["history_step"]["version_id"],
                      text="已用固定种子 42 做配色。下次检查远景中的重复感。\\n")
```

本机可直接在 `docs` 中编辑，也可以在对应版本目录下新建文档。工具每次从磁盘读取。文件需为普通 UTF-8 Markdown 或 TXT，每份最多 128 KiB。单个文件名可含中文。大文档按主题拆分。符号链接、硬链接和路径跳转会被拒绝。项目笔记不依赖 Blender 运行，也不会创建场景版本。恢复某个场景步骤时仍保留后续笔记。

## 交接

- 原聊天继续工作时沿用原会话，无需签出。等待中的聊天可以阅读资料。离线、卡住或重启都不会自动交出写权限。
- 正式交接前，原会话检查保存结果，记录用户要求、最近可用步骤、遗留问题和待办。等待任务结束，再用明确的 `session_id` 调用 `blender_session_close`。关闭会释放全部实例和项目写权限，旧会话失效，已有窗口继续运行。
- 新聊天调用 `blender_project_checkout(project_id=..., name="屋顶二期")`，成功时获得新会话。同一时刻只有一个会话能接手。`PROJECT_BUSY` 表示原会话尚未关闭。只释放一个 Blender 实例不会交出整个项目。
- 通过 `blender_session_resume` 传入新会话 ID、新请求 ID、启动模式和选定的 `step_id`。成功后会单独打开经过校验的快照副本。先检查场景及未确认的步骤。索引中的产物文件未必等于最近的恢复快照，外部引用的贴图也需要保留。

## 本机目录和权限

Adapter 向后端 传入 `BLMCP_PROJECTS_DIR`。没有指定该变量时，若配置了 `BLMCP_SESSIONS_DB`，使用数据库旁的 `projects`，否则使用 `~/Documents/Blender/Projects`。独立运行后端 时显式设置该变量即可启用。每套数据库使用独立的根目录。项目索引和会话关系保存在会话 SQLite 数据库中。备份时保留数据库、项目根目录、恢复快照及检查点。请勿手动重命名系统生成的项目目录。

新启动的托管 Blender 的工作目录指向项目的 `artifacts`。已有窗口继续使用启动时的工作目录。结构化保存、导出、恢复副本和预览统一使用项目的产物目录，推荐传相对文件名，绝对路径限于该目录内。预览 PNG 会保留，可由用户本地清理。通过 Python 另行写出的文件需明确指定 `project.artifacts_dir`。

受限 Python 支持 `random`、`colorsys`、`statistics` 和 `functools`。建议使用局部 `random.Random(42)` 并在版本说明中记录种子。完整列表见 `blender_task_capabilities.safe_python_modules`。

项目工具在 SQLite 写事务内校验当前会话。共享别名 `default` 无法写文档或关闭项目。会话 ID 是持有者凭据，不要放入文档或文件名。权限检查作用于 MCP 工具层。已获本机完整 Python 权限的代码与本机用户拥有相同的文件权限。仅为可信操作使用全权限工具，项目文档统一通过项目接口维护。
