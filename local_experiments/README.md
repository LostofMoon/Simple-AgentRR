# AgentRR 动作复用率实验（P1-5）

> 执行时间：2026-12-14（Asia/Shanghai）
> 执行位置：本机 CPU（未使用模拟器、未使用远端算力）
> 上游版本：`LostofMoon/Simple-AgentRR` @ `60fe7c6`，未修改上游任何源码

## 结论

在 AgentRR 自带示例任务集（`train_data_example/wechat`，23 个任务 / 微信单 app）上
测得动作复用率：

| 配置 | 任务 | 总步数 | 缓存命中 | 未命中 | **复用率** | 耗时 |
| --- | --- | --- | --- | --- | --- | --- |
| 开启 Reranker | 23 | 150 | 68 | 82 | **45.33%** | 145.6 s |
| 关闭 Reranker | 23 | 153 | 106 | 47 | **69.28%** | 61.0 s |

- **`generate_cnt` = 82**（开）/ **47**（关），即实际触发生成的次数，与未命中数一致。
- 首个任务必然全部未命中（缓存树为空），后续相似任务开始命中。

## 为什么不需要模拟器

测得复用率不需要真的操作手机，理由有三：

1. 缓存未命中时，`MybenchAgent.generate()` 返回的是该任务模板轨迹里的
   **下一步真实动作**，不需要调用 LLM；
2. `MybenchEnvironment.get_agent_input()` 与 `execute()` 都是**纯逻辑**
   （后者在上游就是空实现，只做计数）；
3. 复用率的定义就是 `ActionTree` 在 replay 时命中缓存的步数占比。

真正依赖 ADB（`localhost:8766/adb`）的是 `RemoteMultiLevelGeneralEnvironment`，
而 `run_experiment.py` 并未使用它。

## Reranker 的影响（归因）

开启 Reranker 后复用率从 69.28% 降到 45.33%，原因是
`RERANKER_MIN_CONF = 0.75` 会过滤掉相似度不足的候选任务，
使这些步骤退化为缓存未命中。这是设计行为，不是缺陷：

- 关：只按 embedding 相似度（`EMBEDDER_THRESHOLD = 0.8`）匹配，命中宽松；
- 开：追加 Reranker 语义判定，命中更严格，因此复用率更低但更可靠。

## 上游代码的两个缺陷（已在不改源码的前提下绕过）

1. **`action_cache/tree.py` 漏写导入**
   `get_cached_action()` 调用 `util.semantic_search` / `util.dot_score`，
   但模块内没有 `from sentence_transformers import util`，直接运行会 `NameError`。
   驱动脚本以 `tree_module.util = sentence_transformers.util` 注入补齐。
2. **轨迹是字符串，未转成 `Action`**
   上游 `MybenchTasks.__init__` 会把 `"click 微信"` 这类字符串拆成 `Action`
   对象；驱动脚本按同样规则复刻了该转换，否则 `add_child` 会因拿到 `str` 报错。

## 复现命令

```bash
cd llm-agent/Simple-AgentRR

# 隔离环境（已建好）
#   .venv  : uv venv --python 3.12，含 modelscope/torch/transformers/accelerate
#   模型   : models/models/Qwen--Qwen3-{Embedding,Reranker}-0.6B（modelscope 下载）

.venv/bin/python local_experiments/run_reuse_experiment.py \
  --data_path agent_rr/train/train_data_example \
  --embedder_path models/models/Qwen--Qwen3-Embedding-0.6B/snapshots/master \
  --reranker_path models/models/Qwen--Qwen3-Reranker-0.6B/snapshots/master \
  --output local_experiments/full_wechat_reranker.json
```

`--no-reranker` 关闭 Reranker；`--max-tasks N` 限制每 app 任务数。

## 产出文件

| 文件 | 说明 | SHA-256（前16位） |
| --- | --- | --- |
| `run_reuse_experiment.py` | 实验驱动（隔离，不改上游） | — |
| `full_wechat_reranker.json` | 23 任务 / 开启 Reranker | `f630bfa32de37b77` |
| `full_wechat_noreranker.json` | 23 任务 / 关闭 Reranker | `ccdd3d98c92a020a` |
| `smoke_6b.json` | 6 任务冒烟 | `686f113e82125049` |
| `manifest.json` | 汇总清单 | — |

## 证据边界

- 这是**本地示例任务集的小规模复用率测量**，不是论文 77.3%/59.7%/37.5% 的复现：
  数据是 AgentRR 自带 `wechat` 示例模板（23 任务），不是 MOBIMEM 的原始评测集。
- 模型为 `Qwen3-Embedding-0.6B` / `Qwen3-Reranker-0.6B`，与 MOBIMEM 论文所用
  配置是否一致尚未核实。
- 因此**不把 `AGENTRR-*` / `ACTION-*` 台账的 `independently_recomputed` 翻为 true**；
  本结果登记为「机制验证 + 小规模新增结果」。
- 未使用 GPU；本机 `torch.cuda.is_available() = False`（驱动 12020 过旧），全程 CPU。
