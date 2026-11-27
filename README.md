#《疯狂水世界》卡牌自动对战与终局搜索 AI 引擎 (Mad Water World Auto-Battle AI)

[![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python)](https://github.com/2848823170/mad-water-world-card-ai)
[![OCR](https://img.shields.io/badge/Vision-RapidOCR%20%2B%20OpenCV-00C4CC)](https://github.com/RapidAI/RapidOCR)
[![Strategy](https://img.shields.io/badge/Strategy-v8.7%20Calibrated%20Turn%20Search-success)](outputs/strategy_v1_1.md)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

一套基于 **MuMu Android 模拟器 ADB + RapidOCR 视觉感知 + 动态规划（DP）与末回合反事实校准搜索** 的《疯狂水世界》3 路战场卡牌自动对局、规则反推、可视化监控与百局无人值守自训练系统。

---

## 🎯 核心架构与亮点

### 1. 毫秒级同回合合法出牌序列枚举与末回合搜索 (`v8.7`)
- **三路胜负建模**：游戏由 3 个并发战场（`F1 / F2 / F3`）和 6 个能量递增回合组成，赢得至少 2 路战场即获胜（`3:0` 完胜可获 `×2.0` 倍率奖励）。
- **单卡战力精确闭合公式**：
  $$P(c, f) = \big(\text{Base}(c) + \text{Self}(c, f) + \text{Field}(f, c) + \text{Team}(c, f) + \text{Reveal}(c, f) - \text{Debuff}(c, f)\big) \times M(f)$$
  其中 $M(f) = 2$（当戴安娜在战场 $f$ 触发终局先加后倍 `R1` 规则），否则 $M(f) = 1$。
- **反事实胜率校准 (`strategy_calibration_v86.json`)**：通过对历史百局完整实盘数据进行回溯反事实分析（Counterfactual Regret & Win-Rate Calibration），对脆弱领先、敌方可见威胁、先后手揭示优先级与末回合保二争三策略进行动态加权。单回合搜索耗时仅毫秒级，严格满足 `< 5s` 实时出牌约束。

### 2. 纯视觉零注入感知管线 (`analyze_battle_screen.py` + `autoplay_agent.py`)
- **非侵入式 ADB 通信**：通过 `adb exec-out screencap -p` 与 `MuMuManager.exe` 自动发现运行中的模拟器端口（默认 `720×1280` 分辨率），无需任何内存注入或 Hook。
- **多帧稳定性滤波 (`BATTLE_STABLE_FRAMES = 3`)**：在出牌与战场快照前要求连续多帧语义一致，自动避开技能特效、翻牌动画中途的误读。
- **9 大战场与全卡牌数据库**：内置 `堡垒`、`要塞`、`水之都`、`铁锈湾`、`太阳岛`、`营地`、`风栖港`、`哨塔`、`山景城` 9 大地形与 24+ 核心卡牌（小布、警员鲍勃、海森堡、喷火莉莉、巨石绿魔、蜜雪儿、微醺之龙、戴安娜、兰博、雷教授、不死州长等）的机器规则矩阵（`cards_merged.json` & `strategy_v1_1_machine.json`）。

### 3. 工业级无人值守自训练与容错守护 (`autotrain.py`)
- **跨进程原子单实例锁**：基于 `O_EXCL` + Win32 PID 存活校验的 `.autotrain.lock`，彻底杜绝双实例竞争与 Job Object 误杀。
- **卡死自愈与断点续跑 (`load_prior_session`)**：内置画面冻结检测（`FREEZE_STALL_SECONDS`）与动图死循环恢复（`ACTION_STALL_SECONDS`），支持万局批次中途重启后无缝继承 `training_summary.json` 战绩统计。
- **实时可视化仪表盘 (`black_dashboard.py` & `visual_monitor.py`)**：提供只读解耦的暗色实时战术监控面板与屏幕叠加层（Overlay），实时展示三路战力差 $\Delta W(f)$、候选抽卡评分与推荐落点。

---

## 📂 目录结构

```text
├── outputs/
│   ├── autotrain.py                   # 万局无人值守自训练主入口（含单实例锁、自动开局/领奖、断点续跑）
│   ├── autoplay_agent.py              # 单局自动对战 Agent（ADB 设备发现、状态机、抽卡/出牌/校验闭环）
│   ├── analyze_battle_screen.py       # 战场视觉解析器（回合/能量/三路战力/手牌槽位 OCR 与模板匹配）
│   ├── power_model.py                 # 战力计算与回合出牌序列价值评估引擎
│   ├── infer_rules.py                 # 基于实盘对局日志的卡牌/地形隐藏规则自动反推工具
│   ├── black_dashboard.py             # 实时暗色可视化战术监控仪表盘
│   ├── visual_monitor.py              # 独立可视化监控进程（支持 --dashboard 与 --overlay）
│   ├── visualization_state.py         # 进程间只读状态同步存储 (StateStore)
│   ├── summarize_training.py          # 训练批次胜率、比分分布与策略版本对比汇总脚本
│   ├── adb_screenshot.py              # 快速 ADB 截图采集工具
│   ├── cards_merged.json              # 全量卡牌属性、费用、基础战力与技能结构化数据库
│   ├── strategy_v1_1.md               # 《最优策略公式 v1.1》完整数学推导与 9 战场卡牌效率查表
│   ├── strategy_v1_1_machine.json     # 供策略引擎加载的机器可读规则与 Synergy 权重配置
│   ├── strategy_calibration_v86.json  # 基于百局反事实分析拟合的 v8.6/v8.7 胜率校准参数
│   ├── project_info.md                # 项目运行架构与训练日志字段规范说明
│   ├── requirements.txt               # Python 依赖清单
│   ├── dead_fish_templates/           # 界面状态与特殊图标识别模板
│   └── fixed_card_shots/              # 标准卡牌图像匹配模板库
└── work/
    └── output_seed/                   # 卡牌图鉴初始采集辅助脚本与说明
```

---

## 📊 策略演进与实盘表现

详见 [`outputs/strategy_v1_1.md`](outputs/strategy_v1_1.md) 与 [`outputs/project_info.md`](outputs/project_info.md)：

| 策略阶段 | 核心机制 | 样本局数 | 备注 |
| :--- | :--- | :---: | :--- |
| `v8.3 ~ v8.4` | 基础场地契合度 + 贪心能量匹配 | 55 局 | 完成 9 大场地与基础揭示/持续规则建表 |
| `v8.6` | 动态规划（DP）能量背包 + 弃场/争场判定公式 | 100 局 | 积累完整百局事件流，用于反事实参数拟合 |
| **`v8.7`** | **同回合合法序列枚举 + 末回合反事实胜率校准搜索** | **实盘批次** | **实测胜率 `66.7%`，支持 `3:0` 倍率冲刺与脆弱领先加固** |

---

## 🚀 快速开始

### 1. 环境准备

- **Python 3.11+**
- **MuMu 模拟器 12**（分辨率设置为 **竖屏 `720 × 1280`**）

安装依赖：

```bash
pip install -r outputs/requirements.txt
```

### 2. 启动单局自动对战代理

确保 MuMu 模拟器已打开并进入《疯狂水世界》对局画面：

```bash
python outputs/autoplay_agent.py
```

### 3. 启动无人值守连续自训练 + 实时战术仪表盘

```bash
# 启动自动连打训练，并同时拉起可视化战术监控面板
python outputs/autotrain.py --games 100 --monitor dashboard
```

### 4. 查看训练统计汇总

```bash
python outputs/summarize_training.py
```

---

## 📄 开源许可

本项目采用 [MIT License](LICENSE) 开源，仅用于计算机视觉、博弈论搜索算法与强化学习策略研究。
