# 宿主子会话的派发与续跑

适用于 `host_subagent`。Bench 管理分片、预算和回执，宿主负责真正启动或取消子会话。按[评测 Skill](../skills/else-human-bench/SKILL.md)取得本次授权并确认档位。模型探针校准结束、首次导出 L2 后，以下命令都使用同一个 `EVAL_DIR`。请把清单、分页读本和回执保存在本机私有目录。

## 先确认开销

宿主可以按 API 用量计费。子会话会重复加载工作区文档、工具说明和技能，工具往返还会重复提交上下文。预检时已知计费方式可指定 `--host-billing api` 或 `--host-billing subscription`。未核实就保留未知。首轮输入包含任务材料，不能直接当作固定开销。

首次运行先领一片。只给一个 worker 下发该片的全部 `read_paths` 和唯一的 `output_path`。若有完整子会话用量，执行[首片校准](RUN_BUDGET.md#先完成一个正式分片)。不得为取得用量额外读取宿主聊天记录。没有用量时，程序无法自动判断实际是否超支。

```sh
python3 -B scripts/subagent_bridge.py resume --output "$EVAL_DIR" --stage l2 --limit 1
```

## 中断后从哪里继续

```sh
python3 -B scripts/subagent_bridge.py status --output "$EVAL_DIR"
```

`status` 只读当前阶段。查看 `stage`、`counts` 和 `next`。按 `next` 决定下一步，避免重导 L2。校准过的目录不能重新生成另一轮 L2。

| next | 操作 |
| --- | --- |
| `resume` | 有未领取的原片或补片。按剩余并发领一批，只派发命令刚返回的 `shards`。 |
| `wait` | 已有任务在途，先核对宿主任务列表。不可凭文件缺失判定失败。 |
| `check_host` | 旧版没有登记记录。确认宿主没有对应的在途任务后，才可在 `resume` 加 `--confirmed-idle`。 |
| `confirm-budget` | 预检或追加预算尚未确认。按最新提示向用户说明用量，等明确选择。 |
| `import-l2-export-l3` | 执行 Skill 中的同名命令。动作复核也使用这个入口。 |
| `import-l3-score` | 导入判分结果并生成报告。 |
| `done` / `stopped` | 分别表示已产出报告（另查 `completion` 是否为 `partial`），或用户已停止。不要重复派发。 |

`returned` 仅指绑定和结果结构齐全。缺项、错号或无效文件分别计入 `partial` 或 `invalid`，由导入程序做题目级检查，只生成需要补做的项目。已被后续任务替代的分片记为 `superseded`。总片数包括补片，不能当作真人会话数或评分题数。

## 怎样避免重复派发

```sh
python3 -B scripts/subagent_bridge.py resume --output "$EVAL_DIR" --limit 12
```

- `resume` 在本地锁内登记领取，最多返回并发空位允许的新分片。默认只领一片，不会自行调用模型。保存每个 `claim_id` 对应的宿主任务，便于重启后查证。不要直接照清单派发，否则 Bench 无法知道哪些任务正在执行。
- `in_flight` 包括已领取但还没启动的任务。未返回的任务没有自动过期时间。先在宿主确认任务未启动、已取消或已失败且不会继续写文件，才执行以下命令。将 `CLAIM_ID` 设为 `status` 返回的那一项。程序为补片生成新路径和短号，再次 `resume` 才会领到它。

```sh
python3 -B scripts/subagent_bridge.py release --output "$EVAL_DIR" --claim-id "$CLAIM_ID"
```

首次导出和两个导入命令支持 `--summary-only`，可避免主对话读入整批路径。遇到 `needs_retry` 或 `needs_action_review` 时回到 `status`，完成当前阶段的工作后再执行相应的导入命令。不要重复导出、手动改回执或把一份回执挪到另一片。

## 只提供按行读文件的宿主

每片的 `read_paths` 已包含判题规则和复检后的材料。按清单顺序完整读取，每个文件最多 24,000 个 UTF-8 字节、300 行。一个分片的多页交给同一个 worker。把每项 `prompt_parts` 按原顺序无分隔连接。若读取工具还会截断，按行续读至页末，缺页时停止该片。

结果只需要末页的 `receipt_id` 和本片的 `I1`、`I2` 等编号。程序会重新核对原始分片、每一页和清单，在导入时恢复完整任务绑定。旧版完整回执仍按原规则验证。未提供短号或完整绑定的结果不会被自动认领。回执校验可以发现串片，不能证明模型确实读完或判对了材料。
