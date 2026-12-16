# else human bench · agent 入口

用户要求「跑一下 else human bench」或表达同样意图时，完整阅读并严格执行 [评测 Skill](skills/else-human-bench/SKILL.md)，按其中的流程运行并交付。

开始读日志或运行评测前，说明本机读取范围、agent 会将哪些复检后的片段交给已登录的模型服务处理，以及匿名统计的用途。请用户按评测 Skill 开头所列选项明确选择。等待选择并按 Skill 记录本次授权。禁止跳过这一步或代替用户选择。

扫描结束后按 Skill 说明给出本次用量和耗时预估，再等待用户选择评测模式。未经确认不调用模型。只看统计时不再评测或回传。

开发与复核见 [项目设计及离线验证入口](docs/00_PROJECT_DESIGN.md)。
