# 自动对局训练项目基本信息

## 项目定位

本地 MuMu Android 模拟器自动对局、战场识别、卡牌决策、结算领奖和训练统计系统。

## 运行入口

- 主训练入口：`outputs/autotrain.py`
- 单局自动代理：`outputs/autoplay_agent.py`
- 战场分析：`outputs/analyze_battle_screen.py`
- 屏幕截图：`outputs/adb_screenshot.py`
- 规则推断：`outputs/infer_rules.py`
- 功率模型：`outputs/power_model.py`
- 训练汇总：`outputs/summarize_training.py`
- 可视化监控：`outputs/visual_monitor.py`
- 状态存储：`outputs/visualization_state.py`

## 当前策略

- 策略版本：`v8.7_calibrated_final_turn_search_20260824`（**已实跑，正在百局批次中**）
- 当前回合搜索：同回合合法出牌序列枚举
- 末回合目标：优先稳定取得两路胜利
- 风险模型：战场差值、脆弱领先、敌方可见威胁、未来动作价值、末回合胜率校准
- 经验校准文件：`outputs/strategy_calibration_v86.json`（对 v8.6 的 100 局做回溯反事实分析后拟合，预期 61%-64%，未经实跑前验证）
- 规划耗时约为毫秒级，满足单回合 5 秒上限

### v8.7 实跑战绩（2026-08-24 上午批次）

- 累计 **9 局**（trial 194-200, 202, 205）：**6 胜 3 负，胜率 66.7%**
- 明细：194 胜 2:1 / 195 负 1:2 / 196 胜 2:1 / 197 胜 3:0 / 198 负 1:2 / 199 胜 / 200 胜 / 202 负 / 205 胜
- 注：194（27 次截图）与 205（约 80 秒）为疑似半场接手快速局，其余为完整对局
- 中断残局：trial_203、trial_204（运维调整期间中断，无 game_over，未计入统计）

## 卡牌与规则数据

- 卡牌数据：`outputs/cards_merged.json`
- 战场/卡牌机器规则：`outputs/strategy_v1_1_machine.json`
- 人工规则说明：`outputs/strategy_v1_1.md`
- 依赖清单：`outputs/requirements.txt`

## 训练数据

- 训练目录：`outputs/training_runs/`
- 单局日志：`trial_*/events.jsonl`
- 单局截图：`trial_*/screenshots/`
- 每局最终结算截图：`trial_*/screenshots/*_settlement.png`，并在 `settlement_screenshot` 事件与 `game_over.settlement_screenshot` 字段中记录
- 当前训练汇总：`outputs/training_runs/training_summary.json`
- 默认训练局数：10000（当前批次 06:32:53 启动，中途经过一次运维重启，已恢复续跑）
- 全部已完成历史记录：164 局（v8.3: 33 局 / v8.4: 22 局 / v8.6: 100 局 / v8.7: 9 局）
- 早期残局：trial_166（round 5 后无 game_over，v8.6）

## 训练日志字段

- 状态：`state_change`
- 抽牌：`draw_choice`
- 战场快照：`board_snapshot`
- 决策：`decision`
- 出牌尝试：`play_attempt`
- 出牌验证：`play_verified`
- 回合结束：`end_round`
- 结算领奖：`reward_button_detected`、`settlement_reward_click`
- 对局结果：`game_over`
- 单局完成：`run_complete`

## 结算与奖励

支持识别并点击：

- 试玩结束领取奖励
- 对局结算领取奖励
- 胜负比分与奖励倍率记录（3:0 → ×2.0）

## 诊断报告

- `outputs/strategy_evaluation_20260824.json`
- `outputs/strategy_evaluation_v86_20260824.json`

## 运维事件：2026-08-24 上午双实例事故（已闭环）

- 现象：`autotrain.py` 每次启动后立即出现同命令子进程"双胞胎"；
  且父进程被杀时子进程同亡（Job Object 绑定），导致训练多次中断。
- 已修复：`autotrain.py` 增加单实例锁（`training_runs/.autotrain.lock`，
  原子 O_EXCL + Win32 PID 存活校验，零第三方依赖），第二个实例自动退出；
  同时增加 `load_prior_session` 续跑继承，重启不再丢失 summary 历史。
- 约定：训练期间不要手动杀 autotrain 进程（Job 绑定会连带杀死驱动者）；
  停批建议先等本局结束，或直接让进程自然退出。

## 当前运行约束

- 设备：MuMu Android ADB（单实例，adb 端口 16416）
- 默认 ADB 程序：`C:\Program Files\Netease\MuMu\nx_main\adb.exe`
- 目标分辨率：720×1280
- OCR：RapidOCR
- 主要识别对象：回合数、能量、战场、卡牌、敌我战力、结算页面
- 单回合决策时间上限：5 秒
