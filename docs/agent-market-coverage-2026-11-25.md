# 历史归档 · 主流 agent 日志覆盖审计 · 2026-11-25

> 下表保留核查当天的结果，按调查顺序和记录格式识别各类 agent。此后新增的适配见[现行来源合同](l1-source-contract.md)。

核查时，调查前十项中有三项的原生格式通过实机验证，分别是项目转录、会话分卷和嵌入式数据库。独立 CLI 事件流通过了格式测试，编辑器的旧聊天记录只能读取一部分，操作日志和其他原生转录仍有缺口。编辑器调用另一个 agent 时，同一条底层日志只应计一次。[终端与 CLI 的逐项证据](coverage-cli-2026-11-25.md) · [IDE 与云端的逐项证据](coverage-ide-2026-11-25.md)

## 本次核查覆盖哪些 agent

主表按 Stack Overflow 2026 开发者调查中编程 agent 使用率的前十项排序。该题有 12,255 名答题者，可多选。百分数表示该题受访者的选择比例，不代表全市场份额。另补查国内 agent、桌面通用 agent 和云端建站服务。这些补充项没有套用开发者调查排名。[调查原表](https://survey.stackoverflow.co/2026/ai/data) · [编辑器与 agent 交叉调查](https://blog.jetbrains.com/research/2026/08/ai-coding-agent-adoption-2026/)

| 调查次序与 agent 记录类型 | 受访者使用率 | 当时的覆盖结论 |
|---|---:|---|
| 1 · 项目转录（`claude_code`） | 65.5% | 已用原生 JSONL 实跑。可处理子 agent、分叉和消息用量重复；纯云端且本机无副本的会话在边界之外。 |
| 2 · CLI 事件流与编辑器聊天（`github_copilot_cli`、`vscode_chat`） | 58.7% | 按入口区分。CLI 原生事件流和编辑器旧聊天 JSON 已通过各自的协议样本测试。新版 JSONL 操作序列、云端会话仍缺完整支持。 |
| 3 · 本地会话分卷（`codex`） | 29.5% | 已用本地 rollout、压缩分卷与 SQLite 实跑；项目区分后台记录、导入副本和真人发起的会话。 |
| 4 · 项目转录与工作区聊天库（`agent-transcripts`） | 25.5% | IDE 原生 transcript 样本结构未通过，CLI 原生库也有缺口；导出的可见文字不能自动证明工具、模型和费用齐全。 |
| 5 · 项目日志（`antigravity_transcript`） | 16.0% | 官方提供会话 transcript 路径。当时尚未验收各入口的原生记录，其他格式另列。 |
| 6 · 编辑器内调用 CLI（`gemini_cli`） | 14.6% | 仅在具体入口确实写出兼容且可读的 `gemini_cli` 记录时有覆盖。IDE 普通聊天及企业版 agent 的正文还缺独立验证。 |
| 7 · 嵌入式数据库（`opencode`） | 13.6% | 已用嵌入其他应用的原生 SQLite 实跑。按库内记录重建会话、消息、步骤和可观测用量；其他代际和远端部署需另验。 |
| 8 · 工作区 XML 与插件任务 | 12.8% | 工作区 XML、插件原生任务都缺专用读取器。外部 agent 的日志按实际协议计。 |
| 9 · 桌面工作区与 ACP 会话 | 6.5% | 新旧两代本地 agent 的原生记录均未验收；实际留下的 ACP 底层来源单列。 |
| 10 · 终端历史库（`agent_conversations`） | 5.2% | 厂商确认本地 agent 默认保存本机历史，也可导出 Markdown。历史版本的 SQLite 使用专用的 `agent_conversations` 表；项目没有该表的读取器，官方 Markdown 导出也缺带来源的验收样本。云端 run 另算。[本地会话说明](https://docs.warp.dev/agents/local-agents/interacting-with-agents/) · [数据库记录实例](https://github.com/warpdotdev/warp/issues/7760) · [导出命令](https://docs.warp.dev/agents/capabilities/slash-commands/) |

原生格式实跑、构造样本能读取、官方说可以导出，分别证明不同的事。即使能读到用户消息，也须单独核对时间、会话归属、工具回执、原生用量和模型身份，才能决定可算哪些指标。[解析入口](../parsers/registry.py) · [标准会话合同](canonical-session.schema.json)

**平台边界。** 实机验证范围为 macOS。核查时 CLI 使用 POSIX 文件锁 `fcntl`；即使某个适配器列出了 Windows 路径，也不能因此声称已在原生 Windows 端到端跑通。Linux 存储布局同样需要按 agent 和版本验证。[命令入口](../else-human-bench)

## 本轮六项新增适配

六项适配在隔离目录中用协议样本和公开夹具验证。数据只有在相应 agent 实际留下记录时才进入个人报告。

| agent 入口与来源标识 | 已处理的记录 | 核验与边界 |
|---|---|---|
| 终端事件（`github_copilot_cli`） | 本地 `session-state/<id>/events.jsonl` 的人类输入、助手事件、工具起止及可归属的原生用量。 | 按固定版本官方协议构造样本，经正常入口验证。编辑器新版聊天日志与托管平台的云端 agent 是另外两种入口。[官方存储](https://docs.github.com/en/copilot/reference/copilot-cli-reference/cli-config-dir-reference) · [回归用例](../tests/test_copilot_qwen.py) |
| 终端消息（`qwen_code`） | 本地 ChatRecord JSONL 的 `message.parts`、消息来源、工具调用与回执、可观测的原生用量。 | 厂商写入格式的合成样本已验证，后台和代理注入单独处理。桌面来源 `qwen_work` 使用另一套存储。[上游写入实现](https://github.com/QwenLM/qwen-code/blob/04942896f56f9c62a38762c23525620c76f72193/packages/core/src/services/chatRecordingService.ts) · [回归用例](../tests/test_copilot_qwen.py) |
| 编辑器转录（`qoder_ide`） | `session_meta` 头的 IDE transcript。字符串人类消息开启轮次，`tool_use_id` 关联工具回执，hook 进度和工具回显单独识别。 | 官方示例结构的合成样本已验证。该规范没有规定可用于计价的模型回执，用量保留未知。同系列 CLI 及历史数据库需按各自格式检验。[官方格式](https://docs.qoder.com/extensions/hooks) · [回归用例](../tests/test_workbuddy_qoder.py) |
| 桌面任务（`doubao_work`、`doubao_app_work`） | 独立桌面应用和通用桌面应用内的工作模式。解析本地任务轨迹、SDK 事件以及有证据的执行结果，区分普通聊天。 | 独立 agent 的公开夹具经 CLI 验证可还原人类输入及有回执的工具步骤。应用内工作模式另用构造样本验证。单有索引、关系不明或未暴露的模型耗用不能还原完整工具与 token 历史。[产品入口说明](https://www.feishu.cn/content/article/7677519271848610746) · [公开格式及夹具](https://github.com/alibaba/loongsuite-pilot/blob/3d9f44c08a2cb96d8a3878f1c6c69b24b30fb32c/tests/helpers/doubao-work-fixture.ts) · [本项目测试](../tests/test_doubao_work.py) |
| 项目日志（`workbuddy`） | `~/.workbuddy` / `~/.workbuddy-ai` 的项目 JSONL。通过 `callId` 关联并行工具，按响应身份合并重复用量。有任务索引时按归属证据区分定时执行和不同账户。 | 上游公开合成日志经 CLI 验证可还原会话、工具调用和原生 token。缺少缓存拆分或实际模型证据的部分未定价。仅在云端保存的任务需另有本地副本。[任务模式说明](https://cloud.tencent.com/document/product/1831/138797) · [上游样本](https://github.com/alibaba/loongsuite-pilot/blob/3d9f44c08a2cb96d8a3878f1c6c69b24b30fb32c/tests/fixtures/workbuddy/multi-tool-wave.jsonl) |
| 桌面协作（`qwen_work`） | 桌面 UI 库、Flash 引擎库、旧版项目转录，以及本地协作 `state.json`。UI 与引擎按绑定证据关联，协作投影只采有明确登录账户、人类提问和 agent 回复关系的可见内容。 | 桌面库和旧转录经结构样本验证。CLI 可还原上游协作夹具中的人类会话。最终可读卡片能提供答复；协作投影本身没有模型 token 账本。纯网页、协作平台或云端记录不据此推算。[官方入口](https://docs.qwenwork.cn/getting-started/usage-entry) · [桌面数据库样本](https://github.com/alibaba/loongsuite-pilot/blob/3d9f44c08a2cb96d8a3878f1c6c69b24b30fb32c/tests/unit/inputs/qwen-work-cn-sqlite-input.test.ts) · [Flash 请求计量与关联字段](https://github.com/alibaba/loongsuite-pilot/blob/3d9f44c08a2cb96d8a3878f1c6c69b24b30fb32c/src/inputs/qwen-work-cn/qwen-work-cn-flash-usage.ts) · [协作样本](https://github.com/alibaba/loongsuite-pilot/blob/3d9f44c08a2cb96d8a3878f1c6c69b24b30fb32c/tests/helpers/qwen-work-collaboration-fixture.ts) · [本项目测试](../tests/test_qwen_work.py) |

## 桌面、浏览器、中文 agent 及云服务

| 入口 | 已有证据与边界 |
|---|---|
| 对话树与远程浏览器（`chatgpt_mapping`） | 项目可读取受支持的本地消息缓存、特定结构的 JSON 对话树和导出 ZIP。账户导出包含会话 JSON；agent 的远程浏览器运行在虚拟计算机上。恢复一段对话不能证明恢复了远程浏览器的所有步骤或原生 token。[账户导出](https://help.openai.com/en/articles/7260999-exporting-your-chatgpt-history-and-data) · [agent 执行环境](https://openai.com/index/introducing-chatgpt-agent/) |
| 对话与协作任务（`claude_chat`、`claude_cowork`） | 已验证兼容的桌面记录、审计镜像和会话响应格式。云端协作会话须在本机留下兼容记录才可读取。[协作任务的执行位置](https://support.claude.com/en/articles/13345190-get-started-with-claude-cowork) |
| 桌面任务事件（`manus`、`cue`） | 已从支持的桌面 IndexedDB 事件恢复会话、剔除不同 agent 之间的镜像。`manus` 来源还提供独立云计算机；现有程序没有账户级全历史采集器。[云计算机说明](https://www.manus.im/features/cloud-computer) · [桌面事件读取器](../parsers/desktop_sources.py) |
| 桌面及网页缓存（`gemini_desktop`、`doubao_web`、`perplexity_web`） | 按本地保存的证据判断。桌面端的部分加密存储仅能确认人类角色和时间。`doubao_web` 的兼容缓存可恢复已保存的消息。`perplexity_web` 的公开阅读缓存需要单独确认提问者。只有元数据或公共网页时，相应内容、归属和用量各自标记。[桌面与浏览器读取器](../parsers/desktop_sources.py) · [浏览器消息格式](../parsers/_browser_chats.py) |
| 终端协议（`kimi_code`、`deepseek_dsh`、`qclaw`） | 已验证的原生格式包括 wire 及服务端记录、DSH v4 事件、`qclaw` 使用的兼容 JSONL。同一品牌的聊天 App、其他存储版本和云端任务各自验证。[CLI 格式明细](coverage-cli-2026-11-25.md) · [DSH 上游架构](https://github.com/deepseek-ai/deepseek-harness/blob/master/docs/architecture.md) |
| 终端项目目录（`projects/`） | 该 agent 的 `projects/` 存放会话 JSONL 和子 agent 工具输出。桌面日志（`workbuddy`）由独立适配器处理，该终端 agent 的各入口尚缺完整验收。[终端文件目录](https://www.codebuddy.cn/docs/cli/codebuddy-dir) |
| 低代码建站平台的项目同步、检查点与账户下载 | 三者在同一调查的 no-code 产品题中排名靠前。三种入口分别提供项目代码的 Git 同步、记录项目状态的 checkpoint、账户历史和内容下载。现有项目未验收这些产品的完整账户会话格式；项目 ZIP、提交、checkpoint 本身不进入人类会话分母。[Git 同步](https://docs.lovable.dev/integrations/github) · [项目 checkpoint](https://docs.replit.com/replit-workspace/workspace-features/version-control) · [账户历史](https://v0.app/docs/faqs) |

## 核查时的优先事项

1. **调查第 2 项的新式 JSONL、第 4 项的 IDE transcript 与 CLI 数据库。** 使用面大，且有可明确定位的本地数据。分别验证一条完整的人类指令、回复、工具回执、分叉或续跑，以及缺少原生用量时的留空策略。
2. **调查第 5、8、9、10 项的本地 agent。** 各取带版本的脱敏本机样本，先核对能否还原独立会话，再验证工具与费用。CLI 分册另列采用 `openclaw` 等格式的存储代际与待验证字段。
3. **云端和网页入口。** 独立验证官方导出或本机已经落盘的正文。只有索引、分享链接、源代码归档或授权范围不明的公共缓存时，应继续明示缺口。

本审计回答市场上哪些入口已有解析依据。每个人机器上实际找到哪些记录、能读到哪些字段，分别以当次运行的 `source_coverage.md`、`coverage_report.json` 和用量覆盖数为准。
