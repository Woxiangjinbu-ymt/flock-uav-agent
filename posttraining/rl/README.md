# 在线 GRPO

R1 与 R2 从 SFT v3 epoch-3 起步，训练器在独立仿真中采样和评分。每个 rollout 工作进程从当前检查点加载 186 对 LoRA 参数并缓存为 BF16。训练端保留未合并的 FP32 LoRA 和 AdamW 状态。R3 的正式对照使用原 SFT 服务的 `unmerged` 推理配置。

2026-12-01 的修订依据是原 R1 的 49 个请求、10,944 个有效 token。合并权重按原缓存解码路径逐 token 复现了全部采样记录。在未合并权重上，整段训练前向与缓存解码的绝对对数概率差为 p95 0.08515、最大 0.46083。各组合的分位数、极值和原最差 token 的四个分数见[配对重放归档](../../artifacts/grpo-v1/r1-replay-audit.json)。

修订版 R1 要求原始绝对对数比率 p95 ≤ 0.15、最大值 ≤ 0.80、PPO 裁剪率 < 5%、TIS 触发率 < 1%。策略损失把比率封顶在 2，监控和早停使用原始比率。全部 11 项验收通过后，训练器从原 SFT 起点进入 R2，目标为 24 个有效更新。第 8 个有效更新的指标写入运行目录下的 `grpo-v1/step-08-summary.json`。

Linux 上可用 `python -m posttraining.rl.supervise RUN_DIR TRAINER_PID` 接管一次已启动的 R2 运行。守护进程等待指定训练进程退出。批次尚未开始采样或已写入完整采样回执时，异常退出可触发该批一次 `run.sh --resume`。完成、早停、已记录的异常及缺少整批回执的已派发轨迹会保留现场；原因见运行目录的 `supervisor.jsonl`。计划停机时先在运行目录创建 `supervisor.pause`，然后停止训练进程。

R2 完成或按规则早停后，`gated_validation.py` 从训练记录选择最后一次有效更新，使用原 SFT v3 评测提交 `f958b4ab`、未合并 FP32 LoRA 和冻结题序。本轮仅运行第 3 波 A60，将 60 题通过数及相对 SFT v3（26/60）的新增、退步与净变化写入 `a60.json` 和 `result.json` 后结束。`task-pairs.json` 保留逐题的正式与仿真通过标记、通过的叶检查数、超时和失败原因。评测队列在 R2 终态后才申请 GPU 锁。
