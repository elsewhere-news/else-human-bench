# else human bench · 匿名统计、官方海报与撤回

**是否分享和是否继续评测，分两次确认。** 按[评测 Skill](../skills/else-human-bench/SKILL.md)先确认读取范围，以及是否向「elsewhere」分享匿名汇总统计。本机扫描完成后，查看[本次预算](RUN_BUDGET.md)，再决定是否继续。

- 首次预检后选择**只看本地使用统计**，即使此前同意分享，也只交付本机使用摘要和来源说明。程序不发起评测模型请求，不生成评分报告或匿名统计包，也不上传或领取海报。
- 选择标准、轻量或全量后，**继续评测会使用模型服务**。无论是否分享，已登录的模型服务商都会处理复检后的对话片段、必要前情和工具执行信息。正常完成评测后，两种分享选择都会在本机生成个人报告和 `anonymous_submission.json`。**看到这个文件不能说明统计已上传。**

如果切分后重估超出预算上沿，程序会再次暂停。此时已发生的请求仍可能消耗额度。选择停止后，程序不再派发判分请求，也不回传。

本地 HTML 报告的「失分分析」最多引用 3 条你当时的原话。判分后，agent 会把这些片段、必要前情和判分理由复检后合并，最多再请同一模型分析一次。分析不影响分数，失败时保留基础报告，不重试。启动时可以注明「不做额外模型分析」，这不会改变你的回传选择。

你选择回传后，「elsewhere」收到的是分数、题数、使用情况和评测覆盖等汇总统计，用于群体研究和生成官方海报。统计包不含对话原文或摘录、文件内容、项目路径、会话标识或账号信息。**个人报告、失分分析的请求和回执都须留在本机，不随统计包上传。**

**如需撤回，请保留原评测目录里的统计包和本地回执。** 可以使用 agent 交付的撤回命令。回执含有撤回凭据，请留在本机。

## 记录选择与上传

用户明确选择后，agent 在本次评测目录中记录选择。下面两条命令分别对应回传和不回传，每次只执行其中一条。

```sh
python3 -B scripts/submit_anonymous.py --eval-dir "$EVAL_DIR" --record-consent share_and_poster
python3 -B scripts/submit_anonymous.py --eval-dir "$EVAL_DIR" --record-consent local_only
```

`.research-consent.json` 以 `0600` 权限保存本次选择、告知版本、接收地址、授权时间和分享时的私有回执凭据。发行版从 `config/submission.json` 读取默认接收地址。开发和测试可通过 `--endpoint` 或环境变量 `ELSE_HUMAN_BENCH_ENDPOINT` 显式指定地址，授权会绑定所选接收端。

评测完成后，只有用户已授权分享且保存了接收地址，agent 才会按流程调用下方命令上传。仅运行评测脚本不会上传。若授权时通过 `--endpoint` 指定接收端，上传时也传同一地址。

```sh
python3 -B scripts/submit_anonymous.py --file "$EVAL_DIR/anonymous_submission.json" --confirm-upload
```

程序先核对授权和接收地址，检查统计包的隐私与字段要求，复算分数，再把实际发送的文件字节绑定到本地私有回执。`local_only` 会拒绝上传。授权记录的接收地址为空时，结果保留在本地。发送超时或遇到 `429` 时，沿用同一包、接收地址和回执重试。

独立使用 CLI 的开发者可在没有前置授权记录时走手动流程。先对同一文件和接收端执行 `--preview`，用户确认后执行 `--confirm-upload`。预览绑定文件字节、接收地址和告知版本，变动时须重新预览和确认。

## 领取海报与撤回统计

选择 `share_and_poster` 并成功上传后，程序会自动领取 `else-human-bench-poster.png`。本次没有综合分时，仍可回传统计，但不生成官方海报。agent 可传入 `--interaction-language`，缺省时使用本机语言。

有综合分并选择领海报时，agent 会在交付本地报告后询问昵称。最多 12 个字符，支持中文、英文、数字及常用标点。跳过时，海报右上角只显示编号和日期。

昵称只用于本次海报渲染。首次领图和凭回执补领时，可在 `--confirm-upload`（已记录分享授权）或 `--fetch-poster` 后加 `--poster-nickname-stdin`，从标准输入提供一行 UTF-8 文本。程序只在领图的 GET 请求头 `X-Poster-Nickname` 中发送昵称（Base64 编码），不写入地址、统计包、回执或研究数据表。服务用 `X-Poster-Nickname-Applied: 1` 确认已渲染。需要换昵称时，用同一回执补领即可。省略昵称参数会重新生成无昵称版，成功后覆盖本地海报。

如果本机无法连接海报服务，当前网络可能需要科学上网才能领取海报。已确认上传成功时，网络恢复后只需凭原回执重新取图，无需重跑评测或再次上传。

私有回执文件存放在统计包旁，供上传器读取。以下第一条命令用于重新领取海报，第二条用于撤回已提交的统计。必要时附提交时使用的 `--endpoint`。

```sh
python3 -B scripts/submit_anonymous.py --file "$EVAL_DIR/anonymous_submission.json" --fetch-poster
python3 -B scripts/submit_anonymous.py --file "$EVAL_DIR/anonymous_submission.json" --withdraw
```

取图发送 `GET /v1/submissions/:submissionId/poster`，撤回发送 `DELETE /v1/submissions/:submissionId`。两者都需要上传时的 `Authorization: Bearer`。不存在或凭据不匹配时返回 `404`。无综合分时，取图返回 `409 poster_unscored`。取图遇到 `429` 或 `503` 时，可用 `--fetch-poster` 沿用原回执重试。撤回成功后用 `200` 和匹配的 `submission_id` 确认删除。

前置授权流程从原目录的私有回执读取已提交的编号，重建本地统计包后仍可撤回原提交。手动预览流程靠原始统计包字节找到对应回执。

## 数据范围和测量口径

| 数据组 | 保留的内容 |
| --- | --- |
| 提交信息 | 一次提交的随机编号、格式和测量版本、可选的抽样口径版本、观察窗口月份和实际跨度、可选的安装去重哈希 |
| 评测器 | agent 的公开标识和规范化模型标签、推理档、执行方式、校准状态和探针汇总 |
| 协作行为 | 工作片段与事件的实测及加权计数、各题实测及加权档位、权重平方和、覆盖及执行状态 |
| 使用统计 | 已观测的 M1–M5 汇总及其分母，含 M1 按 agent 汇总的用量和 Token 记录覆盖 |

一份提交及其重试复用同一个编号。匿名安装号由本机随机生成，统计包只带盐化 SHA-256。它不读取硬件或账号信息，删掉 `~/.cache/else-human-bench/anon_install_id` 即可重置。CLI 生成包时可用 `--no-install-id` 省略该标识。包含去重哈希的完整统计包在落盘前通过契约校验与隐私自检。

因缺少证据而未知的值使用 `null`，观察到零使用 `0`。各题三档实测次数相加得到实际样本量。加权档位和权重平方和供客户端与服务端按[评分规范](L3_RUBRIC_AND_SCORING.md)复算有效样本量、分数与覆盖门禁。生成 3.0 统计包需要对应的 `--snapshot` 和其中的 M1 统计。

回传格式 3.0 采用按判题版本校验的清单。L2 和 L3 均为 3.2 时对应计分 4.1，必须包含 13 题和 14 类事件。新增 D4-C2 以及 `verification_design`、`delegation_scope`、`review_capacity`、`method_design` 四种事件的实测次数、涉及工作弧数和对应加权计数。旧版仍按 12 题、10 类事件校验。混用版本、缺少必备字段或旧版本携带新版计数都会被拒绝。客户端与接收端分别执行 JSON 结构和版本一致性两步校验。审阅约束原话、来源标记、可定位的证据轮、候选明细和本地讨论内容均不回传。

两端逐题核对触发关系。每题的三档实测、纯模型隔离和条件未触发次数之和，不得超过该版本能触发此题的 L2 事件原始次数。例如 D4-C2 的上限是授权范围与审阅负荷两类事件的总次数。一次放行可分别支持 D3-C1 和 D3-C3 的一次判定。同一工作弧可以有多次事件，合并、抽样、排除或执行缺口也可能使实际回执更少。两层的入样概率不同，因此只用原始次数核对上述上限。矛盾统计包会被拒收，接收端诊断码为 `invalid_event_counts`。

`bench_versions` 中的 L2 和 L3 规则 3.1 对应计分 4.0 或 4.1。4.0 的足额计入线和展示线均为 8；4.1 的足额计入线为 5，展示线仍为 8。单题型在维内的权重封顶仍为 8。两版统计包必须包含五维折算贡献，未观测维度的 `credit_score_pct` 为 0，`raw_score_pct` 为空。`source_blind_spot` 一律为 false，`blind_spot_dimensions` 为空数组。来源信息只在覆盖统计中保留。历史计分 3.0 包仍按原规则验证，不能以旧版豁免减少新版总分分母。

已有抽样口径标记的报告通过 `submission_meta.bench_versions.sampling_design_version` 回传该标记。旧报告缺少标记时省略该字段，按未知口径统计。

抽样口径 v4 至 v8 在 `capability_profile.coverage.sampling.episodes.unit` 标明 L3 的计数单位。`decision_point` 表示决策点，`work_arc` 表示工作弧。同一份包中，`episodes` 的四个计数、各维度的可评和抽中计数，以及 `execution` 的 L3 应评、完成和失败计数均使用该单位。`episodes.limit` 记录本次抽样上限，旧报告未记录时省略。版本 1–3 和未记版本的无单位历史包照常接收。

抽样口径 v7 和 v8 均对应 L2 和 L3 规则 3.2、计分 4.1。两端在 `capability_profile.coverage.sampling` 下核对以下字段。

| 阶段 | 本次上限 | 可选总量 | 抽中数 | 完成数 |
|---|---|---|---|---|
| L2 | `max_sessions` | `total_scorable_sessions` | `sampled_sessions` | `completed_sessions` |
| L3 | `episodes.limit` | `episodes.eligible_episodes` | `episodes.selected_episodes` | `episodes.completed_episodes` |

v7 和 v8 必须带上两项上限和两项抽中数。上限为正整数，未设限时显式写 `null`。可选总量已知时，抽中数等于该总量与上限中的较小值。无上限时全选。失败影响完成数，仍保留原抽中数。默认有 200 场可读会话时，写入 L2 上限 260、抽中 200，L3 上限 495。即使可评点只有 300 个，L3 上限仍保留 495，另报抽中 300 个。手动设定上限时按实际配置回传。`--full` 使用工作弧和两项空上限。

v7 和 v8 均允许在 `sampling` 下标记 `run_mode`。标准 `standard` 使用默认两层预算和决策点单位。轻量 `light` 在 v8 要求 170 场、300 个决策点，v7 的历史实验配置为 100 场、100 点。全量 `full` 需两项上限均为 `null`，单位为工作弧。自定义上限仅在本机报告里标注，匿名包省略模式。预算估算、订阅匹配码、窗口读数和评测实际扣额均不回传。

群体统计 v3 纳入 v7 和 v8 的标准、全量，以及 v8 轻量的综合分。每个安装每档取最新报告，再从有有效综合分的报告中依次优先取全量、标准、轻量。没有安装标识时逐份计入。保留零分，缺失不补零。满 10 份后显示图表。五维和逐题图只计标准、全量各项实际有分或有判定的报告，逐项列明份数。限定范围的分数不与整段历史的用量或天数配对。两张散点图分别取整和排序，每个点保留模式、综合分和对应的横轴值，均无标识符。

只有 v7 允许根据单位和两项上限识别未标记的标准或全量。v8 未标记的自定义报告可以按授权回传并领取海报，只计入接收总数，不参与群体图表。

`max_sessions` 适用于 v7 和 v8。旧包不补写上限，不根据已完成场次猜测曾经的限额。会话线索、分组清单、随机种子、单场权重占比和评测用量都不加入匿名包。

客户端与接收端逐项核对 `coverage.execution` 和 `coverage.sampling`。L2 以 `sampling.sampled_sessions` 对应应评数、`completed_sessions` 对应完成数。L3 使用 `sampling.episodes.selected_episodes` 和 `completed_episodes`。两处都有观测值时必须一致。执行侧缺少计数时使用对应的抽样计数，有应评数和完成数即可复算失败数与失败率。任一阶段失败率严格超过 30% 时不出综合分，即使 `execution` 为空对象。覆盖计数、抽样单位、上限或失败率冲突会被接收端拒收，内部诊断码为 `invalid_coverage`。

回传协议排除原始对话、文件内容、路径、会话标识及问卷答案。见[机器可读字段规范](research-submission.schema.json)、[完整覆盖](../tests/fixtures/research/complete.json)、[采集缺口](../tests/fixtures/research/partial.json)、[覆盖折算](../tests/fixtures/research/provisional.json)、[执行缺口](../tests/fixtures/research/execution_degraded.json)、[判题 3.2 的 v6 样例](../tests/fixtures/research/supervision.json)及[生成 v8 虚构包的回归用例](../tests/test_supervision_contract.py)。

## 与接收服务对接

- 请求使用 `POST /v1/submissions`，正文是与私有回执绑定的 UTF-8 JSON 字节。
- 请求头包含 `Content-Type: application/json`、`X-Bench-Schema-Version: 3.0`、`X-Bench-Consent-Version: research-v1`，以及本地生成的私有 `Authorization: Bearer` 凭据。
- 新写入使用 HTTP 201，已写入的同内容重试使用 HTTP 200。两者返回同样的 `status: accepted`、`submission_id` 和 `payload_sha256`。摘要针对收到的正文字节。
- 相同编号携带不同内容或凭据时返回 `409`。结构、覆盖或评分复算不一致时返回 `422`。客户端用提交编号和内容摘要核对成功回执。

旧版统计包可供本地查看。官方上传使用 3.0 格式。调试接收服务可使用精确的本机回环地址。正式接收使用 HTTPS。
