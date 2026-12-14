# else human bench · 查看本机能读到哪些会话

这份试用包只做第一步（L1）。程序从本机保存的 agent 日志或导出文件中整理出你的会话和发言，排除机器派单与重复副本。你可以查看各个 agent 留下了多少记录、哪些记录缺少正文。全程离线，无需模型、API Key 或账户登录，也不会给协作能力打分。

默认扫描当前用户可读取的本地记录，起点为上海时间 2026 年 1 月 1 日。只保存在云端的内容，需先由本人导出到本机才能纳入。

## 运行

解压 ZIP，在解压目录打开终端。使用 Python 3.10 或以上版本。也可以让能执行本机命令的 agent 代跑，代跑前请先确认本人同意上述扫描范围。若 agent 运行在云端或隔离目录，直接用这台电脑的终端运行即可。

**macOS / Linux**

```sh
python3 --version
python3 else-human-bench-l1.pyz
```

**Windows PowerShell（已安装 Python 启动器）**

```powershell
py -3 --version
py -3 .\else-human-bench-l1.pyz
```

## 看结果

先打开 **`outputs/l1/source_coverage.md`**，查看各来源识别的会话数和缺口。要核对具体来源，请查看同目录 `coverage_report.json` 的 `measurement.dated_sessions_in_window_by_client`。某些来源可能只留下会话索引，或缺少时间记录。不同操作系统和 agent 版本能读到的内容会有差异，以这份报告为准。

同一目录下，`canonical_sessions.jsonl` 保存整理后的会话，`validation.json` 保存核验结果。

## 运行选项

通过 `--source "目录或导出文件"` 增加自定义来源，通过 `--output "个人结果目录"` 选择专用空目录。其他选项见 `--help`。

Python 3.14 自带 zstd 解码，较早版本可以使用系统已有的 `zstd`。部分网页缓存可使用本机已有的 Node.js 解码 Brotli。随包提供默认时区的 IANA 时区数据（Asia/Shanghai，2026e）。

## 反馈

反馈试用结果时，提供操作系统、Python 版本、预期和实际识别的 agent 以及会话数即可。生成的标准会话与工具回执含个人对话原文，请留在本机。
