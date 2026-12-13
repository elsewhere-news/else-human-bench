# 历史归档 · IDE 和云端编程 agent 日志覆盖核对

> 下文保留核查当日的格式和测试结果。各入口按原生记录、格式标识和上游文档区分。后续更新见[现行来源合同](l1-source-contract.md)。

核对日期为 2026-11-25。CLI、编辑器转录和办公类 agent 的适配状态见对应条目。表内区分产品界面、底层 agent 和日志版本。同一个编辑器可以运行多个 agent。只有相应的历史数据实际落到本机，并且数据结构、角色和时间能被识别，才有进入报告的依据。

## 主流编辑器

| agent 入口与原生格式 | 厂商证据 | 核查时的读取能力 |
|---|---|---|
| 编辑器聊天（`vscode_chat`） | 该编辑器支持导出 JSON。其源码同时识别旧版 JSON 及新版 JSONL，后者需要按顺序回放初始状态和修改操作；启用会话索引时还有独立的本地 SQLite 数据。[官方历史及导出说明](https://code.visualstudio.com/docs/agents/run/sessions/session-history) · [2026-10-14 版存储源码](https://github.com/microsoft/vscode/blob/56fbe952be272d6339245835320ee4e794967d5a/src/vs/workbench/contrib/chat/common/model/chatSessionStore.ts) | **部分支持。** 已用合成样本验证旧 `chatSessions/*.json` 里的 `sessionId + requests[]` 和旧 `interactive.sessions` 键，可读人类正文、部分回复及已有时间。新版编辑器 JSONL 被原生读取器登记为不支持并跳过，也没有聊天索引库专用读取器。独立 CLI（`github_copilot_cli`） 的事件流已由另一原生适配器读取。旧 JSON 离开预期目录后不能仅靠 `--source` 恢复。工具和用量字段未经此读取器核实。 |
| 项目转录（`agent-transcripts`） | 官方支持团队在 2026-11 的 3.29 讨论中确认，本地历史正文位于项目的 `agent-transcripts` JSONL；聊天列表另有数据库索引。另有本地聊天 Markdown 导出功能。[支持答复](https://forum.cursor.com/t/all-chat-threads-and-historical-data-lost-after-3-29-15-update/177907) · [原生 JSONL 消息示例及团队答复](https://forum.cursor.com/t/afteragentthought-hook-cutting-off-start-of-message/161788) · [导出说明](https://forum.cursor.com/t/dump-to-md-file-menu-entry-gone/156366) | **原生缺口。** 仓库没有这个 agent 的逐条事件或专用数据库读取器。通用读取器暂不支持外层 `role`、内层 `message.content` 的项目转录 JSONL。Markdown 只在具体角色标题等字段匹配通用规则时有机会恢复，导出兼容性待真实样本验证。 |
| 更名后的桌面工作区与 ACP | 2026-06-02 的更名公告同时宣布更换本地执行组件，并支持通过 ACP 运行三种外部 agent。[更名与架构公告](https://devin.ai/blog/windsurf-is-now-devin-desktop) | **本地原生缺口。** 新旧执行组件都没有专用读取器。只有底层 agent 留下兼容日志（`claude_code`、`codex` 或 `opencode`）的会话，才能按其来源计入。 |
| 内置 CLI 的编辑器扩展（`gemini_cli`） | 官方文档说明，编辑器的 agent 模式会调用底层 CLI。IDE 普通聊天和历史另有产品入口。个人版和 Pro/Ultra 套餐自 2026-06-18 停止通过原消费者授权提供服务，Standard/Enterprise 自 10 月 9 日停止新购，已有订阅按官方时间表过渡。[agent 模式](https://docs.cloud.google.com/gemini/docs/codeassist/use-agentic-chat-pair-programmer) · [IDE 历史](https://docs.cloud.google.com/gemini/docs/codeassist/chat-gemini) · [个人版公告](https://developers.google.com/gemini-code-assist/docs/deprecations/code-assist-individuals) · [企业订阅公告](https://docs.cloud.google.com/gemini/docs/codeassist/sunset) | **CLI 格式有条件支持，IDE 原生未验收。** 若编辑器的底层执行留下可辨认的 `gemini_cli` 会话，可进入现有解析器。另一类 IDE、历史聊天列表及普通 IDE 聊天均缺独立验收。桌面应用（`gemini_desktop`）属于另一个来源。 |
| 按项目保存的工作区 XML 与插件任务 | 编辑器按项目保存聊天。上游针对 2026.1 部分版本说明了从 IDE 配置目录的 workspace XML 导出 Markdown 的办法。插件旧任务还可以迁入聊天面板或 CLI，迁移产生的副本需去重。[聊天导出说明](https://youtrack.jetbrains.com/projects/JUNIE/articles/SUPPORT-A-4167/Export-AI-Assistant-chat-history-to-Markdown) · [官方插件记录](https://plugins.jetbrains.com/plugin/26104-junie-the-ai-coding-agent-by-jetbrains) | **原生缺口。** 没有这个工作区 XML 或插件任务的专用解析器。IDE 导出需要单独验证角色、时间、步骤和用量。其他 agent 留下的日志按其自身格式处理。 |

## 其他编辑器与插件

| agent 入口 | 已知历史载体及本项目状态 |
|---|---|
| 任务管理扩展（`docs.cline.bot`） | 官方说明每个 task 自动保存在本机，带对话、执行记录和用量。现有代码未将同一 task 的 UI、人类输入、模型消息和工具回执组合成统一会话。仅看 role 数组无法保证人类轮次或费用正确。[官方任务说明](https://docs.cline.bot/core-workflows/task-management) |
| 历史扩展（`api_conversation_history.json`） | 原扩展、云产品和 Router 于 2026-05-15 结束服务；已留存的旧记录仍可独立审计。上游列出 `api_conversation_history.json`、`ui_messages.json` 等文件。本项目没有相应的任务级合并器。[官方终止说明](https://github.com/RooCodeInc/Roo-Code-Docs/blob/main/docs/sunset.md) · [原生文件名](https://github.com/RooCodeInc/Roo-Code/blob/main/src/shared/globalFileNames.ts) |
| 编辑器会话库（`kilo.db`） | 2026-04-02 正式发布的新版编辑器扩展基于 `opencode` 服务；官方故障指南列出保存会话的 `kilo.db`。本项目按表结构探测 `opencode` 库，原生 `kilo.db` 与旧扩展任务需要各自的导入验证。[新版公告](https://blog.kilo.ai/p/new-kilo-for-vs-code-is-live) · [本地数据库](https://kilo.ai/docs/getting-started/troubleshooting/troubleshooting-extension) |
| 历史对象（`history[].message`） | 上游按会话 ID 写 JSON，正文放在 `history`，可另带 usage，sessions 列表保存索引。通用读取器暂不支持这种会话结构。[会话存储源码](https://github.com/continuedev/continue/blob/ae32a1b865002c5438fa5e08d0141f33a7c3b034/core/util/history.ts) · [路径源码](https://github.com/continuedev/continue/blob/main/core/util/paths.ts) |
| 独立应用与编辑器转录（`antigravity_transcript`） | 上游于 2026-05-19 发布独立 App 2.0，并保留独立 IDE 形态；App/CLI 的官方 hook 文档给出每个会话的 `brain/<conversationId>/.system_generated/logs/transcript.jsonl` 路径。当时已有的 `gemini_cli` 解析器只识别自身协议，其他入口的正文、工具与多 agent 记录仍需验证。[产品形态](https://antigravity.google/blog/introducing-google-antigravity-2-0) · [官方日志路径](https://antigravity.google/docs/hooks) |
| 支持手动导出的双入口（`docs.trae.cn`） | 2026-03-26 的官方版本记录确认两种入口均可导出历史对话。当前缺少对应原生或官方导出样本的验收；诊断日志和 SessionID 本身不能证明可恢复会话正文。[发布记录](https://docs.trae.cn/ide_changelog) · [诊断文件说明](https://docs.trae.cn/ide_get-logs-or-session-id) |
| 迁移前后的 Markdown 与 HTML 导出 | 新入口提供 Markdown 对话导出，原入口支持 Markdown、HTML。现有通用 Markdown 读取器要求角色标题符合约定；官方导出均未实机验收，HTML 没有通用对话读取器。[新入口导出说明](https://kiro.dev/docs/ide/chat/) · [原入口导出说明](https://docs.aws.amazon.com/amazonq/latest/qdeveloper-ug/ide-chat-conversation.html) |
| 原生线程与外部 ACP 导入 | 编辑器保存线程历史，并可导入外部 agent 的线程；历史恢复与 token 展示能力随外部集成变化。原生线程存储没有专用读取器；外部原始日志只有在实际存在时才按其协议读取。[agent 面板](https://zed.dev/docs/ai/agent-panel) · [导入外部线程](https://zed.dev/docs/ai/external-agents) |
| 历史账号迁移后的 IDE 转录（`qoder_ide`） | 迁移公告说明原产品自 2026-09-15 停止新购，升级后原账号的会话历史可保留。已按官方 `transcript` 协议接入 IDE 的人类消息、回复、工具调用和结果，并通过构造样本；缺少原生用量证据时金额留空。旧数据及同系列 CLI 须按各自格式验证。[官方协议](https://docs.qoder.com/extensions/hooks) · [读取器](../parsers/qoder.py) · [迁移公告](https://help.aliyun.com/zh/lingma/notice-of-discontinuation-of-new-purchases-and-service-support-for-yuanling-code) |
| 导出备份与历史面板 | 一种编辑器允许将历史对话导出备份至本地，另一种有历史面板。这两种入口的角色、时间及原生用量仍待独立验证。[本地备份说明](https://cloud.tencent.com/document/product/1749/123665) · [历史面板说明](https://comate.baidu.com/docs/IDE%E5%8A%9F%E8%83%BD/%E6%99%BA%E8%83%BD%E4%BD%93/%E6%A6%82%E8%A7%88/) |

## 云端会话

| agent 入口 | 服务端及本机之间的边界 |
|---|---|
| 托管平台的远程会话与 PR | 代码托管平台提供远程会话日志及进度视图；PR、提交或本地仓库克隆只能证明代码活动。现有程序不会自动取得账户内全部会话，也未验证云端恢复到终端后的日志兼容性。[会话管理](https://docs.github.com/en/copilot/how-tos/copilot-on-github/use-copilot-agents/manage-and-track-agents) |
| 云端会话迁回终端（`--teleport`） | 官方 `--teleport` 可将选中的云会话带回本地终端，本机随后拥有独立副本。能观察到、且满足 `claude_code` 格式的本地记录可经既有解析器进入，纯云端会话无账户级采集器。[官方云端与本地衔接说明](https://code.claude.com/docs/en/claude-code-on-the-web) |
| 按权限获取的云端任务转录 | 官方服务可取得用户有权查看的 run 及 transcript；本项目没有此账户连接器。本地 agent 导出入口与云端 transcript 权限分别核查。[云端能力](https://cursor.com/docs/cloud-agent/capabilities) |
| 终端引导的云端会话 | CLI 可以创建、查看和引导云会话。程序未接入该云端账号；本机若仅有 PR、会话 URL 或状态，无法据此重建用户发言或模型回执。[云端命令说明](https://docs.devin.ai/cli/cloud) |

## 复核方法与验收优先级

通过当时的[默认发现和导入入口](../parsers/registry.py)，在隔离的临时主目录同时放入 5 份合成记录，并显式指定下载目录里的 JSON 为额外来源。只有第 1 项产出可归属、带时间的人类会话。

| 合成输入 | 实际结果 |
|---|---|
| 编辑器原生 `chatSessions/old.json`，含 `sessionId` 与一条带时间的 `requests[]` | 1 个会话、1 轮；人类正文和回复可读 |
| 同位置 `new.jsonl`，含 `kind: 0` 的日志初始状态 | 0 个会话，读取器登记 1 个不支持的文件 |
| 项目转录的外层 `role` 与内层 `message.content[]` 结构，另附一种扩展的 `history[].message` | 两个来源分别为 0；第一种嵌套正文没有单独角色字段，第二种的顶层 history 没有匹配读取器 |
| 将第 1 项 JSON 另存为 `Downloads/export.json`，再传入 `--source` | 0 个会话；此路径未调用编辑器原生 JSON 读取器 |

另外核对了 [编辑器专用读取代码](../parsers/desktop_sources.py)、[通用 JSON / JSONL / Markdown 规则](../parsers/_exports.py) 以及 [SQLite 表匹配](../parsers/_discovery.py)。这些结果只证明表中的结构。当时优先验证的样本包括项目原生 transcript 和编辑器 JSONL 操作日志，需要核对角色、时间、完整轮次，以及编辑器和底层 agent 是否产生了重复记录。随后对桌面工作区、工作区 XML 及扩展的多文件任务做独立验证。每项都需要真实脱敏样本及可复算的结果，才能升级相应的会话、工具或金额覆盖结论。
