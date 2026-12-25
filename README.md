# Codex / Claude Code / Antigravity (Gemini) History Manager

本地 Codex、Claude Code 与 Antigravity (Gemini) 聊天记录管理工具：阅读对话、定位原始记录、修改文字、删除记录和备份恢复。Codex 使用原生 SQLite 投影；Claude Code 使用独立的 JSONL 消息链校验与本地索引更新；Antigravity (Gemini) 使用无损 Protobuf 线格式修补本地 SQLite 会话数据库并同步摘要与全文搜索索引。

**数据保留在自己的电脑上，服务只监听 `127.0.0.1`。本项目不是公共聊天服务，不会自动上传聊天记录。**

## 功能

- 左侧“来源”切换 Codex / Claude Code / Antigravity (Gemini)；项目排序和忽略列表分别保存，切换前保护未保存草稿。
- 对话页显示用户发言和助手文字，隐藏工具、推理和环境上下文，合并重复消息，支持 Markdown 和长消息展开。
- “我的发言”列表、右侧刻度和预览支持跳转，文件代码图标定位 JSONL 原始行。
- 分支会话可读取继承窗口，定位继承消息时打开实际保存它的父会话。
- 项目默认全部收起，可全部展开/收起、拖动排序；先显示最近 5 条对话，再逐批加载。
- 项目右键支持展开、折叠、忽略、项目内搜索；搜索范围为对话标题和 ID。
- “已忽略项目”独立页面支持查找、单独恢复和全部恢复，不删除聊天。
- 在会话行右侧点击「…」或右键单击会话，可归档、取消归档或删除单条会话。
- 原始数据支持单条/完整文件编辑、类型筛选、搜索、批量删除、删除后续记录、撤销和重做。
- 对话、原始数据和对话截选会用橙色 Safeguard 标签标记关键词，兼容 `safeguard` 和 `safaguard` 的单复数及大小写。标记仅供查看，不改变批量删除范围。
- 支持删除当前记录之前或之后的所有记录，保留当前记录；操作按原文件顺序进行，不受筛选影响。
- 顶部橡皮擦图标批量删除当前文件中包含 `safeguards` 或 `cyber` 的记录，以及 `isMeta: true` 的特定隐藏拦截历史提示，确认前预览数量与内容，支持撤销。
- SQLite 页检查会话元数据、轮次、消息和投影游标，并定位对应原始事件。
- 同步保存提供文件锁、外部修改检测、原生索引重建、备份、异常回滚和恢复日志。
- 顶部 **另存为新会话** 按钮支持在任意时刻基于当前会话（含未保存编辑）直接生成独立新会话，适用于 Codex、Claude Code 与 Antigravity (Gemini)，不会修改原会话；同步保存遇到会话写锁时同样可选择转为独立副本。

## 运行要求

| 项目 | 要求 |
| --- | --- |
| 操作系统 | macOS / Linux；Windows 文件锁尚未适配 |
| Python | 3.10+ |
| Python 第三方依赖 | 无，运行时仅使用标准库 |
| Codex CLI | 同步重建索引需要本机可用的 `codex` 命令 |
| 数据库 | 数据目录下的 `state_5.sqlite`、`thread_history_1.sqlite` |
| 浏览器 | 现代浏览器；普通文件直接覆盖能力取决于浏览器文件访问 API |

Codex 数据库结构和原生解析器必须兼容。当前版本不会自动发现其他数据库版本或自定义 `sqlite_home` 目录；校验失败时拒绝写入。仅使用 Claude Code 时不需要 Codex CLI 或 SQLite 数据库。

Windows 路径比较兼容数据库中的 `\\?\C:\...` 与 `C:\...`，以及 `\\?\UNC\server\share\...` 与普通 UNC 路径。此兼容仅统一目录、继承历史和副本路径比较，文件读写保留原始长路径格式，不改数据库中的路径；不代表完整的 Windows 端到端兼容验证。

## 快速开始

```sh
git clone git@github.com:1Maze/codex-history-manager.git
cd codex-history-manager
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python server.py --port 5189
```

打开 `http://127.0.0.1:5189`。

`requirements.txt` 目前仅有说明注释，没有需要下载的运行时包。也可以直接启动：

```sh
python3 server.py
```

数据目录按 `--home` 参数、`CODEX_HOME` 环境变量、当前用户 `~/.codex` 的顺序确定。

```sh
python3 server.py --home /absolute/path/to/codex-home --port 5190
```

Claude Code 目录按 `--claude-home`、`CLAUDE_CONFIG_DIR`、`~/.claude` 的顺序确定：

```sh
python3 server.py --claude-home /absolute/path/to/claude-config
```

Antigravity (Gemini) 目录按 `--antigravity-home`、`ANTIGRAVITY_HOME`、`~/.gemini/antigravity` 的顺序确定：

```sh
python3 server.py --antigravity-home /absolute/path/to/antigravity
```

## Antigravity (Gemini)

切换左侧来源到 **Antigravity (Gemini)** 后，项目列表按工作区目录分组展示 `conversations/*.db` 主会话（子代理会话不会混成主会话）。

- 对话页可直接编辑用户发言和 Gemini 助手回复文字；工具调用、思考摘要与加密思考签名不会伪装成普通发言，编辑文字时无损保留附件、工具调用和思考签名。
- 原始数据页将每个 Protobuf 步骤投影为 JSONL 记录，支持单条/批量删除、删除之前/之后、关键词清理、修改文本及工具输出，以及撤销和重做。
- 删除步骤时自动重排 `steps.idx`、更新步骤元数据中的步骤编号、重映射 `gen_metadata` 与 `executor_metadata`，勾选“关联消息”时自动清理被删除助手步骤对应的孤立工具结果，并同步更新 `conversation_summaries.db` 摘要与 `conversations_fts` 全文检索索引。
- 写回前会检查 `presence/<id>.lock` 文件锁和会话运行状态；若目标会话正在 Antigravity 中打开或运行，将拒绝原地覆盖并允许保存为独立编辑副本。
- 备份在 `<ANTIGRAVITY_HOME>/backups/chat-sync-workbench/`，通过 SQLite 在线备份 API 保存完整数据库与快照，支持恢复和单个备份删除。

## Claude Code

切换左侧来源到 **Claude Code** 后，项目列表显示 `projects/*/*.jsonl` 主会话。子代理目录不会混成主会话；同一 UUID 在不同项目中以项目路径区分。

- 对话页可直接编辑用户和助手文字；工具结果、系统上下文和思考不会伪装成用户发言。
- 原始数据页支持逐条、批量、删除之前/之后记录，以及撤销和重做。
- 保存自动修复删除后的 `parentUuid` 链。被删除工具调用对应的孤立返回块会移除，未知新工具返回、循环和悬空父引用会拒绝保存。
- 保留消息中的签名思考块不可修改；文字编辑不会改动工具参数、图片或思考签名。
- API 请求诊断快照与请求引用在保存时清理，避免旧文本或失效内容哈希被当作新历史；它们不是正式的对话消息。`last-prompt` 会重新生成。
- 若存在 `sessions-index.json`，只更新选中会话的条目；输入历史只修改同会话、同项目、可精确匹配的发言，不猜测无法匹配的命令或粘贴历史。
- 删除消息时会清理文件回滚元数据；独立副本不复制文件回滚元数据或子代理文件。项目代码文件和原来的 Claude 文件备份不会被修改。

**写回前退出 Claude Code，保存期间不要重新启动。** Claude 不提供与本工具协作的原生文件锁。本工具会检查活动会话标记、Claude 进程、文件版本及自己的写锁；因为输入历史是共享文件，检测到任何 Claude 进程时会保守地拒绝原地写入。独立编辑副本仍可保存，它不改原会话、旧索引或共享输入历史，可使用返回的 `claude --resume UUID` 命令继续。

备份在 `~/.claude/backups/chat-sync-workbench/`，包含原会话、已有项目索引与输入历史快照。恢复只处理选中会话及其匹配的历史条目，不恢复整个旧历史文件或其他聊天。多文件更新不是一个原子事务；普通异常会回滚，未完成日志会阻止再次写入，需要先检查备份。

Claude 不使用 Codex 的 SQLite 页。验证针对本地 JSONL 结构、消息链和工具关系，不启动模型，也不保证任意手动改写后的历史一定能通过模型服务校验。

确认 CLI 可用：

```sh
command -v codex
codex --version
```

CLI 不可用时不能完成原生索引重建。查看数据不需要模型 API 调用，本项目不需要 OpenAI API key。

## 使用方式

选择项目和会话进入对话页。“我的发言”和右侧刻度提供跳转；文件代码图标选中原始记录。长消息可展开，不改变文件。

文件名右侧的终端图标可复制继续当前会话的 CLI 命令，悬停可预览。支持 Codex 和 Claude Code，自动带上原项目目录并转义路径中的特殊字符；普通文件和 Antigravity 不显示。复制不保存或执行命令，CLI 读取的是磁盘上已保存的记录。

每条消息的铅笔图标可直接编辑发言或助手文字，**保存修改** 仍经过确认、备份和 SQLite 同步流程，不必跳转到原始数据。取消编辑不改变草稿，编辑时也可用保存快捷键。

**原始数据** 页提供编辑；**SQLite** 页检查：

```text
threads
thread_turns
thread_items
thread_history_projection_state
thread_realtime_items
```

SQLite 单元格只读。请编辑 JSONL 后使用 **同步保存** 重建派生历史数据。`state_5.sqlite` 会话元数据不直接修改，`session_meta` 受保护；本工具不是通用 SQL 编辑器。

项目刷新后默认全部收起。**显示更多** 每次加载 5 条，**收起更多** 回到前 5 条。排序和忽略列表存于浏览器本地，不改变 Codex 的项目顺序。侧栏底部可进入 **已忽略项目** 页面；关闭搜索范围标记可退出项目内搜索。

**关联消息** 默认联动已确认的消息副本。同一轮次中关联明确的 `task_complete.last_agent_message` 摘要也会更新；不会按文本相同批量修改无关消息或工具输出。副本文本或摘要存在冲突时会拒绝修改，需要在原始数据中确认。

对话内编辑会保留附件与输入上下文。原始数据保存的自动联动仍主要针对同 ID、单段文本记录，不能保证所有多段文本或不同 ID 的副本都自动关联。需要精确按行修改时取消该选项。编辑继承消息会提示打开父会话，修改父会话可能影响其他分支，不会自动修复分支的继承边界。

结构编辑后重新连续编号 `ordinal`；分支从继承边界开始编号，未变化的行尽量保留格式。使用 **打开文件** 打开的普通 JSONL 不关联 SQLite。

**删除之前所有记录** 会保留当前记录及后续数据。关联 Codex 会话时，首行 `session_meta` 不会删除。删除必要的任务上下文可能导致原生同步校验失败，此时不会写回；可撤销或选择更合适的边界。

**删除包含 safeguards 或 cyber 的记录** 使用顶部橡皮擦图标，Codex、Claude Code 和普通 JSONL 文件均可使用。匹配当前文件的整条 JSON 记录，忽略大小写、支持 JSON Unicode 转义，采用包含匹配（如 `cybersecurity` 也会命中），不受搜索、type、分页或勾选影响。确认框显示总数及前 5 条匹配内容；取消不删除，确认后只修改网页草稿，可在原始数据页撤销/重做，仍需点击保存才写入磁盘。关联会话的 `session_meta`、只读继承历史及其他会话不受影响；同步保存保留原有锁、备份、关联消息及消息链校验，删除必要结构时可能被拒绝写回。

同一按钮也匹配 Claude 中 `type: "user"`、`isMeta: true` 且正文以 `Your response above was stopped by a safety classifier` 开头的隐藏历史提示，支持字符串和 `text` 内容块。它们不显示为普通对话气泡，但仍参与删除预览，并单独统计隐藏条数。不会因此删除其他 `isMeta` 上下文，或仅引用这句话的普通消息、工具输出；原有 `safeguards` / `cyber` 包含匹配规则不变。保存仍执行消息链修复和自动备份，不改变运行中的模型服务或拦截机制。

## 保存与恢复

### 归档和删除会话

归档后可在左侧「归档」分组中打开会话或取消归档。Codex 会移动当前会话文件并更新本机 SQLite 的归档状态，取消归档后回到原项目。Claude Code 和 Antigravity 的归档仅影响工作台分组，标记保存在各自配置目录的 `.chat-sync-archive` 中。

删除前请核对标题和会话 ID，输入或粘贴完整的「删除会话」并点击「确认删除」。不接受额外空格，输入框中按回车不会提交。当前会话有未保存的修改时，请先保存或撤销。关闭正在使用的目标会话，Claude Code 需完全退出。

删除会移除选中的本机会话文件和相关索引。Codex 会同时处理这条会话自己的继承分段，其他会话引用这些分段时拒绝删除。Claude 仅清理当前项目的匹配输入历史。子代理记录和项目文件不随会话删除。删除前自动保留快照，可在备份管理中复制路径。原地恢复要求原会话仍存在，删除会话后无法直接从页面撤销。

### 历史分段

同一会话可能对应多个 `rollout-...-会话ID_分段ID.jsonl` 文件。继承引用按具体分段文件定位，不要求每个分段在 `threads` 表中有独立会话行；真正的循环按文件路径检测，不再把同一会话的旧分段误判为自引用。

对话页会合并展示继承记录。已轮换的历史文件标为 **历史分段 · 只读**，原始数据按钮可查看该条历史记录，不会跳到当前文件的同一行并误编辑。SQLite 页及同步索引使用当前物理分段 ID，只更新当前分段，保留旧分段索引。

继承前缀必须存在、位于允许的会话目录内且满足字节边界；重复文件无法消除歧义时拒绝猜测。整体编辑数据仍限于 180 MiB，继承链资源上限为 1024 个分段。聊天在网页读取后发生轮换时，独立编辑副本仍使用读取时冻结的历史，不混入后来的分段。

### 手动备份

右上角的备份图标可随时备份当前会话的磁盘数据，包括 JSONL、关联 SQLite 数据库与继承记录。未保存的网页编辑不会进入备份。

**备份管理** 可查看手动备份及保存前的自动备份，复制路径、按当前会话筛选和恢复。恢复只替换所选会话的 JSONL，并原生重建索引，不恢复整个数据库、不回滚其他聊天；恢复前会再次备份当前状态。备份损坏、版本冲突、写入锁或继承窗口变化时拒绝恢复。

备份显示名称为 **文件夹名 · 会话 ID · 最后一次用户发言的前 20 个字符**，从备份快照生成，不随当前会话变化；旧备份同样适用，不修改原来的目录名或恢复标识。发言中的换行与连续空白合并为空格，不把隐藏上下文、工具输出和助手回答作为用户发言；缺少数据时显示“未知文件夹”或“无用户发言”。

每行的垃圾桶图标支持删除该备份，操作前会确认完整名称。删除仅移除所选备份目录及其中的快照，不影响原会话、未保存草稿或其他备份；删除后不能通过本工具恢复。未完成的保存/恢复日志和独立副本安装日志禁止删除，后端会再次校验目录、日志状态及同源访问令牌。

### 对话截选

进入 **对话截选** 页会自动列出提问和回复摘要。勾选旁边的复选框即可更新预览，可跨轮选择最多 20 个完整轮次，也可快速选中最近几轮。未完成的轮次会标灰。导出文本可用于手工开启新的空白聊天。

**生成独立副本** 默认使用 **原始对话截选**：保留最近完整轮次的用户与助手消息、推理记录、工具调用及返回值，保持原有角色、顺序和上下文配置。预览按角色展示消息，工具可展开查看；预览中的长文本会节选，但副本的所选消息和工具输出不截断。默认保留最近 1 个完整轮次。

三个来源均支持截选、导出和创建副本。创建前自动备份原会话，工具不会重新执行。

- Codex 通过本机原生 API 在隔离目录解析并核对索引。副本不继承 `history_base` 或旧的压缩检查点。
- Claude Code 按用户正文划分轮次，跳过隐藏上下文和旁支。工具返回不单独起一轮。副本保留选中消息的内容块并修复父消息引用。
- Antigravity 按用户输入步骤划分轮次，副本重新编号步骤并更新摘要与搜索索引。预览大小按导出的 JSONL 计算。

Claude Code 和 Antigravity 依据助手文字回复和工具配对判断轮次是否完整。缺少工具返回或最终回复的轮次不参与截选。

**单条续聊文本** 是可选模式，将可编辑的整理文本作为一条用户消息，不保留工具记录，也不伪造助手回复。**导出文本** 只下载 Markdown，不能保留真实对话角色，亦不会自动注册 Codex 会话。

保留大量工具输出仍可能超过模型上下文限制，请参考预览中的原始大小并减少轮次。创建与原生解析成功不等于已验证模型续聊。网页自动打开副本，Codex 侧可能需要刷新会话列表。

续聊文本不是 AI 自动总结，模板中的目标、约束和验证状态需要确认；每条摘录超过 3000 字符时会明确标记节选。续聊文本限制为 64 KiB，不是精确 token 统计。没有模型调用验证，因此创建成功不保证上下文错误一定消失。

独立副本注册涉及两个 SQLite 数据库及文件，不是一个跨文件的原子事务。创建日志用于检测崩溃边界；发现未完成安装会阻止继续操作相应副本，需要人工检查日志。

**先停止目标聊天并关闭它，再同步保存。** Codex 可能保留内存中的旧历史，外部修改后应重新打开聊天。

同步因 Codex 持有会话写锁而失败时，会询问是否 **保存独立副本**。确认后，将本次准备同步的完整草稿注册成“编辑副本”，保留用户、助手、工具调用与返回值，并展开原有分支的继承记录；不覆盖原会话，也不释放它的锁。原会话在网页读取后追加的消息不会混入副本，复制的未结束轮次会标记为中断，不会重新执行工具。

取消弹窗或创建失败都会保留当前草稿。创建成功后网页打开新副本，原始编辑快照和处理后的草稿保存在副本日志目录中。其他同步错误仍显示原错误，不自动改存副本；没有修改原会话或验证实际模型续聊。

保存流程：

1. 获取会话写入锁，检查文件、缓存、元数据和继承窗口的外部变化。
2. 校验 UTF-8、JSONL、会话身份和不可变元数据。
3. 将副本放入临时 `CODEX_HOME`，用 Codex CLI 的分支准备流程生成原生投影；临时分支会删除，不启动模型任务。
4. 验证字节偏移和事件编号，备份文件与数据库。
5. 在 SQLite 事务中替换当前会话的历史行，原子替换 JSONL，再提交事务。

JSONL 和 SQLite 无法组成同一个原子事务。普通异常会恢复文件并回滚数据库；崩溃或断电发生在写入边界时需要检查恢复日志。重启后，待恢复会话会被禁止再次写入。

**不要在 Codex 正在运行时恢复整个旧数据库。** 其他聊天可能已有新变化；恢复时只处理受影响会话的文件和历史行。

备份位置：

```text
<CODEX_HOME>/backups/chat-sync-workbench/<timestamp>-<id>/
├── rollout.before.jsonl
├── thread_history.before.sqlite
├── state.before.sqlite
└── journal.json
```

默认在 `~/.codex/backups/chat-sync-workbench/`。文件栏的备份图标可复制最近一次备份路径。

每次保存会复制数据库用于隔离校验和备份，需保留足够磁盘空间。当前会话及继承记录合计上限为 180 MiB。

## 安全与限制

- 只绑定回环地址，校验 Host、Origin 和 API token，不开放跨站 CORS。
- **不要通过反向代理、隧道或公网端口暴露本服务。**
- 仅允许读取已登记会话，并写入当前数据目录下的会话文件。
- 数据表允许列表、参数化 SQL；Markdown 原始 HTML 转义，远程图片不自动加载，链接协议受限制。
- 浏览器设置只属于本机当前浏览器，不代表跨设备同步。
- 尚未实现 Windows 支持、公共多用户服务、云端同步或自动适配未来数据库版本。

聊天和工具输出可能含路径、账号或密钥。仓库不应包含真实 JSONL、SQLite、HAR、备份、日志或聊天截图。

## 开发与测试

Python 测试需要本机兼容的 Codex 数据库和 CLI。只读取数据库结构和迁移信息，在临时目录生成虚构聊天，不复制实际聊天内容、不写回真实数据库。

```sh
python3 -m unittest -v test_store.py
python3 -m unittest -v test_recovery.py
python3 -m unittest -v test_server.py
python3 -m unittest -v test_claude_store.py
python3 -m unittest -v test_backup_management.py
python3 -m unittest -v test_windows_paths.py
python3 -m unittest -v test_session_actions.py
node --check static/app.js
node test_transcript.cjs
```

浏览器测试额外需要 Node.js 20+ 和 Playwright：

```sh
npm install
npx playwright install chromium
```

另开终端运行本机服务，再执行：

```sh
node test_browser.cjs
node test_conversation.cjs
node test_sort.cjs
node test_sidebar.cjs
node test_project_menu.cjs
node test_inline_edit.cjs
node test_delete_before.cjs
node test_backup_recovery.cjs
node test_backup_management.cjs
node test_resume_command.cjs
node test_session_actions.cjs
node test_save_copy.cjs
node test_delete_keywords.cjs
node test_segments.cjs
node test_claude.cjs
```

默认使用 Playwright Chromium。`PLAYWRIGHT_BROWSER_CHANNEL=chrome` 可指定已安装的 Chrome，`PLAYWRIGHT_MODULE` 可指定现有模块路径。测试截图保存到 `qa/`，不提交到 Git。

## 文件结构

```text
server.py              HTTP 服务与访问控制
store.py               校验、原生重建、备份与同步
recovery.py            手动备份管理与独立对话截选/文本续聊副本
claude_store.py        Claude JSONL、消息链、项目索引、输入历史及备份恢复
static/                网页、样式、对话解析与前端库
test_*.py / test_*.cjs  后端、解析和浏览器测试
requirements.txt       Python 运行依赖说明
package.json           可选浏览器测试依赖
```

前端已提供 Lucide 和 Marked，无需在运行时下载。第三方许可证保留在 `static/LUCIDE-LICENSE` 和 `static/MARKED-LICENSE`。
