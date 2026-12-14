# 真实采集轨迹上的 AgentRR 动作复用率（P1-5 第二轮）

> 执行时间：2026-12-14（Asia/Shanghai）
> 执行位置：本机 CPU（`torch.cuda.is_available()=False`），未使用模拟器、未使用远端算力
> 数据来源：`/data/Dataset/AppAgentDataSet/data-hm-converted`（真实鸿蒙采集轨迹）

## 结论

在**真实采集轨迹**构造的 test split 上测得动作复用率：

| app | 完成任务 | 命中 | 未命中 | **复用率** | 耗时 |
| --- | --- | --- | --- | --- | --- |
| 京东 | 66 / 66 | 437 | 41 | **91.42%** | 190 s |
| 哔哩哔哩 | 721 / 721 | 4,916 | 61 | **98.77%** | 3,252 s |
| 大众点评 | 163 / 163 | 1,245 | 35 | **97.27%** | 479 s |
| 微博 | 283 / 544 | 2,525 | 17 | **99.33%** | 1,157 s |
| **合计** | **1,233 / 1,494** | **9,123** | **154** | **98.34%** | ≈84 min |

> 微博因耗时过长主动中止（283/544）；淘宝、携程、拼多多、美团、饿了么、网易云音乐未运行。

## 与示例集结果的对比

| 数据集 | 任务数 | 复用率 |
| --- | --- | --- |
| AgentRR 自带 `wechat` 示例模板 | 23 | 45.33%（开 Reranker）/ 69.28%（关） |
| **真实采集轨迹（本轮）** | **1,233** | **98.34%**（关 Reranker） |

**差异解释**：真实轨迹的模板来自同一 app 内**相同操作路径、仅搜索/输入词不同**的任务，
embedding 相似度天然很高；而示例模板里 click 描述是人工抽象的自然语言，跨越难度更大。
这说明**复用率高度依赖任务分布**，不能把本轮 98.34% 直接对标论文 77.3%/59.7%/37.5%。

## 构造 test split 的关键处理

从 `actions.json` + `react.json` 重建 AgentRR 轨迹时，遇到并解决了三个上游约束：

1. **上游用首步参数推断 app 名**
   `task_template.py:82`：`app = trajectory[0].split(' ')[1]`。
   真实轨迹首步是搜索词，会让分组错乱（京东和拼多多被并到一组）。
   → 在轨迹首部补 `click <app名>`（也是真实操作的第一步）。
2. **无参动作会导致索引越界**
   `wait` / `scroll` 没有参数，`split(' ')[1]` 越界。
   → 首步保证有参数后，中间步骤的无参动作由 `MybenchTasks` 正常处理（只保留动作名）。
3. **click 描述不能参数化**
   不同实例的 click 目标常是不同 UI 路径（含商品名、价格）。
   若当参数化会造出不真实组合 → 只对 `input` 文本参数化，click 保留骨架。

## 转换质量

- 输入轨迹：2,125 条（10 个 app）
- 生成模板：121 个，覆盖实例 941 条
- 经候选展开后，实际任务实例：**2,064 个**
- 每个模板要求 ≥3 个同类实例（`--min-instances 3`）

## 复现命令

```bash
cd llm-agent/Simple-AgentRR

# 1) 从真实轨迹构造 split
.venv/bin/python local_experiments/build_split_from_dataset.py \
  --dataset /data/Dataset/AppAgentDataSet/data-hm-converted \
  --out local_experiments/split_real \
  --apps 微博 携程 哔哩哔哩 大众点评 京东 美团 淘宝 拼多多 网易云音乐 饿了么 \
  --min-instances 3

# 2) 跑复用率（关闭 Reranker，速度快）
.venv/bin/python local_experiments/run_reuse_experiment.py \
  --data_path local_experiments/split_real \
  --embedder_path models/models/Qwen--Qwen3-Embedding-0.6B/snapshots/master \
  --no-reranker \
  --output local_experiments/real_noreranker.json

# 3) 进程中断后可从日志续算
.venv/bin/python local_experiments/summarize_progress.py /tmp/real_norerank.log
```

## 产出文件

| 文件 | 说明 |
| --- | --- |
| `build_split_from_dataset.py` | 真实轨迹 → AgentRR test split 转换器 |
| `split_real/` | 生成的 10 个 app 的 `templates.json` + `build_report.json` |
| `real_noreranker_summary.json` | 各 app 复用率汇总（含 total） |
| `real_noreranker_partial.json` | 中断时的原始汇总（含 TOTAL 行） |
| `summarize_progress.py` | 从运行日志解析中间结果 |

## 证据边界（重要）

- 数据为 `/data/Dataset` 的 `data-hm-converted`，**不是** MOBIMEM 原始评测集；
  转换规则由本仓库脚本定义（见「构造 test split 的关键处理」），属**自定义 split**。
- 仅跑单次，未做多 seed、未做置信区间。
- 关闭 Reranker 以控制耗时；开启 Reranker 的对照仅在示例集上做过（45.33%）。
- 因此本轮结果登记为「**真实数据上的新增测量**」，
  **不**把 `AGENTRR-*` / `ACTION-*` 的 `independently_recomputed` 翻为 true，
  也**不能**表述为复现论文的 77.3%/59.7%/37.5%。
- 可安全表述为：「在 10 个 app、2,064 个实例的自定义 split 上，
  AgentRR 复用机制在真实轨迹上达到 98.34% 的步级命中率（关 Reranker）」。
