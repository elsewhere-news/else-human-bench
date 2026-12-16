# 全量基准与 1,000 次本机回抽

已有完整全评结果和配套快照时，可直接离线回抽。第一条命令检验**标准评测**在这份历史上的稳定性。它只读已获授权的快照和全评结果，不扫描日志、不请求模型、不上传统计。两档的选型实验另见[标准与轻量的验证结果](SAMPLING_VALIDATION.md)。

## 准备全量基准

如果需要新做全评，先按[评测 Skill](../skills/else-human-bench/SKILL.md)取得当次授权。使用全新的评测目录和校准缓存，保留整个快照的可读范围。**新做全评会调用模型，可能消耗大量 token 和时间。**

1. 按[运行预算](RUN_BUDGET.md)预检，展示全量评测的预计用量与耗时。用户明确选择全量后，将预算确认命令中的 `MODE` 设为 `full`，用本次预检返回的 `quote_id` 执行 `confirm-budget`。
2. 按预检时的参数运行。常规预检后由程序自动取消两层上限，不要临时添加 `--full`。若预检时已指定 `--full`，正式运行或首次导出 L2 分片时也要带上。参数不一致会被拒绝。
3. 完成全评后，将 `SNAP_DIR` 和 `EVAL_DIR` 指向该次快照和评测目录。全量模式只说明不设抽样上限。限定范围、遗漏判定或未完成的全评无法通过下方基准校验。

## 离线回抽标准评测

将 `LOCAL_REPLAY_DIR` 指向新的结果目录，在仓库根目录执行下列命令。

```sh
python3 -B scripts/resample_census.py \
  --snapshot "$SNAP_DIR" --eval-dir "$EVAL_DIR" --output "$LOCAL_REPLAY_DIR"
```

`summary.json` 中的 `joint.accepted` 表示是否通过。退出码 0 表示通过，1 表示实验已完成但未通过，2 表示无法验证输入或写入结果。未通过时保留原始结果，不换种子、不事后放宽门槛。

## 程序怎样核对基准

- 必须含快照中全部可读会话，包括整场没有任何题的会话。纯元数据和系统噪声按正式规则排除，采集缺口单列。截取某些 agent、指定会话、超长输入被跳过、执行未完成、缺判或全量分无法独立展示时均不能通过基准校验。
- 在原始分支和提交时点重建 L2 候选。按候选 ID 校验题号、事件、对象、归因、证据轮与档位的一一对应，包括条件题未触发和纯模型排除。按工作弧保存的 L3 判定用 L2 的证据截止轮拆回决策点，不能直接拿判词引用的最后一轮拆分。
- 接受抽样口径 6、7 或 8 保存的完整基准，L2、L3 和计分版本均须与现版相同。校验快照指纹、全评权重、候选完整性，再用原始记录和拆分后的决策点分别全量重算。每题、每维、总分均须与基准一致。

## 标准评测的固定验收条件

1. 独立重放种子字符串 `0` 至 `999`。每轮用相同种子执行[抽样口径 8](SAMPLING_CANDIDATE.md)。先抽最多 260 场可读会话，再按入选场数计算判分点上限，取 555 和 695 减去入选场数中的较小值。选满 260 场时最多判 435 点。每次都重新分配全部名额，保留抽中时点的所有题，按当轮的两阶段入样概率重新计权、打分。材料写入等线索只用于本地诊断。
2. 使用正式机器报告中的两位小数，按百分之一分比较。每轮总分偏差绝对值 ≤3 分且 D1 至 D5 **每维**绝对偏差 ≤7 分才算成功。刚好达到边界计成功，任一分数缺失就计该轮失败。D4 单独披露两题覆盖，不增加验收条件。
3. 检验六项同时达标的概率。将每轮是否达标视为一次二项试验，单侧 95% Clopper–Pearson 精确置信下限须达到 95%。1,000 次中至少 **962 次**成功才能通过。961 次的下限约为 94.9366%，962 次约为 95.0487%。另报双侧 95% 区间及六项各自的通过率，用于定位波动来源。

## 读取输出

- `summary.md` 给出结论、全量分、抽样分布和 D4 覆盖。
- `summary.json` 保存基准覆盖、版本、输入指纹、每项分差与区间、联合结果、超出边界的组合及逐次文件的 SHA-256。`census.source_sampling_design_version` 表示全评基准的原始口径，`versions.sampling_design_version` 表示本次回抽口径。
- `draws.jsonl` 每个种子一行，含会话数、决策点数、有效判定数、分数与相对基准的有符号分差。没有本机路径、会话标识、对话或判词。

该实验以同一份历史及已冻结的切分、复核、判定为条件。置信区间量化反复换种子的抽样不确定性，不能用来估计模型重新判分的误差、其他人的稳定性或跨人可比性。

## 在同一份历史上比较两档（可选）

上面的命令只验标准档。要按[选型实验](SAMPLING_VALIDATION.md)的口径比较两个预设，可在 v3.4.0 的仓库根目录运行下例。程序先核验全评，再做 12,000 轮回抽。每轮用同一个随机种子分别抽一次标准和轻量。只打印达标次数和比例，不生成个人报告，不调用模型，不回传。完整计算可能需要几分钟。

```sh
python3 -B - "$SNAP_DIR" "$EVAL_DIR" <<'PY'
import sys
from collections import Counter
from pathlib import Path
from scripts.resample_census import _scores, classify, load_census, replay
from semantic.run_modes import LIGHT_DECISIONS, LIGHT_SESSIONS

frame = load_census(Path(sys.argv[1]), Path(sys.argv[2]))
modes = {
    "标准": {},
    "轻量": dict(sessions=LIGHT_SESSIONS, decisions=LIGHT_DECISIONS, light=True),
}
seeds = range(125010000, 125022000)
hits = Counter()
for seed in seeds:
    for mode, options in modes.items():
        report, _, _ = replay(frame, str(seed), **options)
        _, passed = classify(frame.baseline, _scores(report))
        hits[mode, "综合分"] += passed["total"]
        hits[mode, "综合分和五维"] += all(passed.values())
for (mode, metric), count in hits.items():
    print(mode, metric, f"{count}/{len(seeds)} ({count/len(seeds):.2%})")
PY
```

读结果时，标准看「综合分和五维」，轻量看「综合分」。这是对当前这份历史的比较，不会重建另一份历史的判定或估算 token。若用这些种子调过参数，请另留未参与调参的种子做独立验证。

## 离线设计对照

如需在同一份基准上复现口径 6 与口径 8 的差异，使用[抽样设计与虚构压力测试](SAMPLING_CANDIDATE.md)中的 `scripts/replay_sampling_candidate.py`。对照程序在每批种子下分别写入 `design-6`（原 140 场、555 点）和 `design-8`（现版标准档，按入选会话数确定判分上限）。两种口径分别使用对应的抽样函数，原始全评记录和已生成的验收目录保持不变。
