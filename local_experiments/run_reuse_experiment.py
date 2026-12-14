"""AgentRR 动作复用率实验驱动（本地隔离版）。

背景
----
上游 `agent_rr/run_experiment.py` 直接运行时有三处会卡住，无法自动化：

1. `MybenchEnvironment` / `MybenchAgent` 的 `execute()` 是空实现
   （真正的执行在 `RemoteMultiLevelGeneralEnvironment`，它依赖 ADB 服务
   `localhost:8766/adb`，本机没有）；
2. `main()` 末尾有 `input("Press enter to continue")` 交互等待；
3. 没有把 cache hit/miss 汇总成可直接读取的指标。

但测得「动作复用率」并不需要真的操作手机：

- cache miss 时 `MybenchAgent.generate()` 返回的是该任务模板轨迹
  里的下一步真实动作，不需要 LLM；
- `MybenchEnvironment.get_agent_input()` / `execute()` 都是纯逻辑；
- 复用率的定义就是 ActionTree 在 replay 时命中缓存的步数占比。

因此本脚本复用上游的 AgentTree / Embedder / Reranker / 任务展开逻辑，
只替换「执行」这一步为记录，不修改上游任何源码。

指标口径
--------
- total_steps     实际推进的动作步数（缓存命中 + 未命中）
- cache_hits      ActionTree 输出 "Cache hit" 的步数
- cache_misses    ActionTree 输出 "Cache miss" 的步数
- reuse_rate      cache_hits / total_steps
- generate_cnt    触发 agent.generate()（即走模板真值）的次数

用法
----
    .venv/bin/python local_experiments/run_reuse_experiment.py \
        --data_path agent_rr/train/train_data_example \
        --embedder_path models/models/Qwen--Qwen3-Embedding-0.6B/snapshots/master \
        --reranker_path models/models/Qwen--Qwen3-Reranker-0.6B/snapshots/master \
        [--domain wechat] [--max-tasks N] [--no-reranker] \
        [--output local_experiments/result.json]
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "agent_rr"))


def parse_args():
    p = argparse.ArgumentParser()
    p.add_argument("--data_path", required=True, help="包含 <domain>/templates.json 的目录")
    p.add_argument("--embedder_path", required=True)
    p.add_argument("--reranker_path", default=None)
    p.add_argument("--domain", default=None, help="只跑指定 domain（目录名）")
    p.add_argument("--max-tasks", type=int, default=0, help="每个 app 最多跑多少个任务；0=全部")
    p.add_argument("--no-reranker", action="store_true", help="跳过 reranker（更快）")
    p.add_argument("--output", default=None, help="结果 JSON 输出路径")
    return p.parse_args()


class RecordingEnvironment:
    """替代 MybenchEnvironment：纯逻辑推进，不触碰真机。

    行为与上游 MybenchEnvironment 保持一致的部分：
    - get_agent_input: 推进任务步号、切换任务时重置计数
    - generate: 返回模板轨迹的下一步动作（等价于上游实现）
    - execute / check_done: 只记录，不执行
    """

    def __init__(self, agent):
        self.agent = agent
        self.cur_task = ""
        self.cur_execute_cnt = 0
        self.cur_success = True
        self.total_task_cnt = 0
        self.execute_cnt = 0
        self.correct_task_cnt = 0
        self.step_log = []

    def reset_cur_task(self):
        self.cur_execute_cnt = 0
        self.cur_success = True

    def get_agent_input(self, history, task_description):
        self.agent.task_step[task_description] += 1
        if self.cur_task != task_description:
            self.reset_cur_task()
            self.total_task_cnt += 1
        self.cur_task = task_description
        return {"task": task_description, "history": history}

    def execute(self, action):
        # 只计数，不真正操作设备
        self.cur_execute_cnt += 1
        self.step_log.append(
            {
                "task": self.cur_task,
                "step": self.cur_execute_cnt,
                "action": getattr(action, "name", str(action)),
                "param": getattr(action, "param", {}),
            }
        )

    def check_done(self):
        self.cur_execute_cnt += 1
        step = self.agent.task_step[self.cur_task]
        trajectory = self.agent.task_trajectory[self.cur_task]
        if step == len(trajectory):
            self.execute_cnt += self.cur_execute_cnt
            self.correct_task_cnt += 1
        else:
            self.cur_success = False
        self.agent.reset_cur_task(account=self.cur_success)


class CountingAgent:
    """复用上游 MybenchAgent 的 generate 语义，但额外统计调用次数。"""

    def __init__(self, tasks):
        self.tasks = tasks
        self.task_trajectory = {}
        self.task_step = {}
        self.generate_cnt = 0
        self._cur_generate_cnt = 0
        for app, pairs in tasks.get_app_task_trajectories().items():
            for task, trajectory in pairs:
                self.task_trajectory[task] = trajectory
                self.task_step[task] = -1

    def reset_cur_task(self, account=False):
        if account:
            self.generate_cnt += self._cur_generate_cnt
        self._cur_generate_cnt = 0

    def generate(self, agent_input):
        self._cur_generate_cnt += 1
        task = agent_input["task"]
        trajectory = self.task_trajectory[task]
        cur_step = self.task_step[task]
        if cur_step >= len(trajectory):
            return {"name": "done", "param": {}, "extra": {}}
        action = trajectory[cur_step]
        return {"name": action.name, "param": action.param, "extra": action.extra}


def main():
    args = parse_args()

    from train.task_template import get_app_task_trajectories
    from action_cache.action import Action
    from action_cache import tree as tree_module
    from action_cache.tree import ActionTree, Task, MatchMode

    # 上游 action_cache/tree.py 使用 `util.semantic_search` / `util.dot_score`
    # 但漏写了 `from sentence_transformers import util`，直接运行会 NameError。
    # 这里以 patch 方式补齐，不修改上游源码。
    if not hasattr(tree_module, "util"):
        from sentence_transformers import util as _st_util

        tree_module.util = _st_util
        print("[patch] action_cache.tree.util <- sentence_transformers.util")

    t_load = time.time()

    # 1) 展开任务（复用上游 MybenchTasks 的取数逻辑）
    data_path = args.data_path
    domains = []
    for root, _, files in os.walk(data_path):
        if "templates.json" not in files:
            continue
        if args.domain and Path(root).name != args.domain:
            continue
        domains.append(root)
    domains.sort()

    app_task_trajectories = {}
    for domain_dir in domains:
        for app, tasks in get_app_task_trajectories(domain_dir).items():
            app_task_trajectories.setdefault(app, []).extend(tasks)

    # 与上游 MybenchTasks.__init__ 一致：把 "name arg1 arg2" 字符串轨迹
    # 转换成 Action 对象，否则 ActionTree.add_child 拿到 str 会报错。
    for app in list(app_task_trajectories.keys()):
        converted = []
        for task, trajectory in app_task_trajectories[app]:
            acts = []
            for item in trajectory:
                if isinstance(item, str):
                    fields = item.split(" ")
                    acts.append(
                        Action(
                            name=fields[0],
                            param={str(i): f for i, f in enumerate(fields[1:])},
                            extra={},
                        )
                    )
                else:
                    acts.append(item)
            converted.append((task, acts))
        app_task_trajectories[app] = converted

    if not app_task_trajectories:
        raise SystemExit(f"未找到任务：data_path={data_path} domain={args.domain}")

    # 2) 构造 agent / env / ActionTree（与上游一致，只是 env 换成记录版）
    tasks_obj = type("Tasks", (), {"get_app_task_trajectories": lambda self: app_task_trajectories})()
    agent = CountingAgent(tasks_obj)
    env = RecordingEnvironment(agent)

    reranker_cfg = None if args.no_reranker else {"path": args.reranker_path}
    if reranker_cfg is None:
        print("[info] --no-reranker：跳过 Reranker，仅用 embedding 相似度")

    tree = ActionTree(
        env,
        agent,
        Action,
        done=lambda a: a.name == "done",
        mode=MatchMode.FUZZY,
        embedder_config={"path": args.embedder_path},
        reranker_config=reranker_cfg,
    )
    t_setup = time.time()

    # 3) 逐 app 回放（与上游 main 相同：每个 app 清空缓存树）
    results = {}
    for app, pairs in app_task_trajectories.items():
        tree.clear()
        limit = len(pairs) if args.max_tasks <= 0 else min(len(pairs), args.max_tasks)
        app_log = []
        t_app = time.time()
        for idx, (task, _) in enumerate(pairs[:limit]):
            buf = io.StringIO()
            t_task = time.time()
            with contextlib.redirect_stdout(buf):
                tree.execute(task)
            out = buf.getvalue()
            hits = out.count("Cache hit")
            misses = out.count("Cache miss")

            # 与上游 run_experiment.main 一致：任务结束后结算一次
            # （account=True 时把本轮 generate 次数累加进 generate_cnt）
            env.check_done()
            if not env.cur_success:
                tree.root.remove_task_trace(Task(task))
            app_log.append(
                {
                    "task": task,
                    "cache_hits": hits,
                    "cache_misses": misses,
                    "steps": hits + misses,
                    "generate_cnt": agent.generate_cnt,
                    "seconds": round(time.time() - t_task, 2),
                }
            )
            print(
                f"[{app}] {idx + 1}/{limit} hits={hits} misses={misses} "
                f"{time.time() - t_task:.1f}s | {task[:40]}"
            )
        results[app] = {
            "tasks": len(app_log),
            "total_steps": sum(x["steps"] for x in app_log),
            "cache_hits": sum(x["cache_hits"] for x in app_log),
            "cache_misses": sum(x["cache_misses"] for x in app_log),
            "seconds": round(time.time() - t_app, 2),
            "detail": app_log,
        }

    # 4) 汇总
    total_steps = sum(v["total_steps"] for v in results.values())
    total_hits = sum(v["cache_hits"] for v in results.values())
    total_misses = sum(v["cache_misses"] for v in results.values())

    summary = {
        "meta": {
            "data_path": data_path,
            "domain": args.domain,
            "embedder_path": args.embedder_path,
            "reranker_path": None if args.no_reranker else args.reranker_path,
            "max_tasks_per_app": args.max_tasks,
            "device": "local-cpu (no emulator used)",
            "load_and_setup_seconds": round(t_setup - t_load, 1),
            "total_seconds": round(time.time() - t_load, 1),
        },
        "total": {
            "apps": len(results),
            "tasks": sum(v["tasks"] for v in results.values()),
            "total_steps": total_steps,
            "cache_hits": total_hits,
            "cache_misses": total_misses,
            "reuse_rate": round(total_hits / total_steps, 4) if total_steps else None,
            "generate_cnt": agent.generate_cnt,
        },
        "per_app": {k: {kk: vv for kk, vv in v.items() if kk != "detail"} for k, v in results.items()},
        "detail": results,
    }

    print("\n" + "=" * 60)
    print(json.dumps(summary["total"], ensure_ascii=False, indent=2))
    print("=" * 60)

    if args.output:
        out = Path(args.output)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[saved] {out}")


if __name__ == "__main__":
    main()
