"""从 /data/Dataset 的真实采集轨迹构造 AgentRR test split。

背景
----
AgentRR 的 test split 期望一组 `<domain>/templates.json`，每个模板形如：

    {"task": "给{user}发一条微信，内容为{content}",
     "trajectory": ["click 微信", "click <user>", "input {content}", ...],
     "candidates": {"user": [...], "content": [...]},
     "dependency": "no"}

复用率只有在「同模板 + 不同参数实例」之间才有意义，因此本脚本做三步：

1. 读取 `<dataset>/<app>/<task_type>/<id>/actions.json` 与 `react.json`；
2. 把每步动作映射为 AgentRR 的 `"name arg"` 字符串形式：
   - click / longclick -> click/longclick + 目标元素描述（优先用 react.json 的
     `function.parameters.target_element`，退化为 `bounds` 中心坐标）；
   - input -> input + 文本；
   - wait / swipe / scroll -> 对应动作名；
3. 按「动作骨架（动作名序列）」把任务聚成模板，抽出逐位置变化的
   文本参数作为 `candidates`，生成参数化 `task` 字符串。

用法
----
    python local_experiments/build_split_from_dataset.py \
        --dataset /data/Dataset/AppAgentDataSet/data-hm-converted \
        --out local_experiments/split_real \
        --apps 淘宝 携程 \
        --min-instances 3

产出 `<out>/<app>/templates.json`，可直接作为
`run_reuse_experiment.py --data_path <out>` 的输入。
"""

from __future__ import annotations

import argparse
import json
import os
import re
from collections import Counter, defaultdict
from pathlib import Path

# 真实数据里常见但 AgentRR 不建模的动作，直接丢弃
DROP_ACTIONS = {"done", "keyboard_enter", "navigate_back", "navigate_home", "answer", "status"}
# 归一化
NORMALIZE = {
    "click_input": "input",   # 先点后输，统一成 input（其 text 有意义）
    "long_press": "longclick",
    "longclick": "longclick",
    "input_text": "input",
    "type": "input",
    "swipe": "scroll",
    "drag": "scroll",
    "scroll": "scroll",
    "wait": "wait",
    "click": "click",
    "input": "input",
}


def norm_action_name(raw: str):
    if not raw:
        return None
    return NORMALIZE.get(raw.strip().lower())


def load_traj(traj_dir: Path):
    ap = traj_dir / "actions.json"
    rp = traj_dir / "react.json"
    if not ap.exists():
        return None
    try:
        actions = json.loads(ap.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(actions, dict):
        return None
    reacts = []
    if rp.exists():
        try:
            r = json.loads(rp.read_text(encoding="utf-8"))
            if isinstance(r, list):
                reacts = r
        except Exception:
            reacts = []
    return actions, reacts


def build_steps(actions_obj, reacts):
    """返回 [('click', '目标描述') | ('input', '文本') | ('wait', '') ...]"""
    raw_actions = actions_obj.get("actions") or []
    react_by_idx = {}
    for r in reacts:
        i = r.get("action_index")
        if isinstance(i, int):
            react_by_idx[i] = r

    steps = []
    for idx, a in enumerate(raw_actions, start=1):
        name = norm_action_name(a.get("type"))
        if name is None or a.get("type", "").lower() in DROP_ACTIONS:
            continue

        if name == "input":
            txt = a.get("text")
            if txt is None:
                r = react_by_idx.get(idx, {})
                txt = (r.get("function", {}).get("parameters") or {}).get("text")
            steps.append(("input", str(txt) if txt else ""))
            continue

        if name in ("click", "longclick"):
            desc = None
            r = react_by_idx.get(idx, {})
            params = (r.get("function", {}) or {}).get("parameters") or {}
            desc = params.get("target_element") or params.get("description")
            if not desc:
                b = a.get("bounds")
                if isinstance(b, list) and len(b) == 4:
                    cx, cy = (b[0] + b[2]) // 2, (b[1] + b[3]) // 2
                    desc = f"@{cx},{cy}"
                else:
                    x, y = a.get("position_x"), a.get("position_y")
                    if x is not None and y is not None:
                        desc = f"@{x},{y}"
            if desc:
                steps.append((name, str(desc)))
            continue

        steps.append((name, ""))
    return steps


def skeleton(steps):
    return tuple(s[0] for s in steps)


TOKEN_RE = re.compile(r"[0-9A-Za-z_\u4e00-\u9fff]{2,}")


def tokenize(text: str):
    return set(TOKEN_RE.findall(text or ""))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dataset", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--apps", nargs="*", default=None, help="只处理这些 app 目录")
    ap.add_argument("--min-instances", type=int, default=3, help="模板至少需要多少实例")
    ap.add_argument("--max-per-app", type=int, default=0, help="每个 app 最多用多少条轨迹")
    args = ap.parse_args()

    root = Path(args.dataset)
    out = Path(args.out)
    if not root.exists():
        raise SystemExit(f"dataset 不存在: {root}")

    apps = args.apps or sorted([d.name for d in root.iterdir() if d.is_dir()])
    report = {"apps": {}, "warnings": []}

    for app in apps:
        app_dir = root / app
        if not app_dir.is_dir():
            report["warnings"].append(f"跳过不存在的 app: {app}")
            continue

        # 1) 收集该 app 所有轨迹
        trajs = []
        for dirpath, _, files in os.walk(app_dir):
            if "actions.json" not in files:
                continue
            loaded = load_traj(Path(dirpath))
            if loaded is None:
                continue
            actions_obj, reacts = loaded
            steps = build_steps(actions_obj, reacts)
            if len(steps) < 2:
                continue
            task_desc = actions_obj.get("task_description")
            if isinstance(task_desc, list):
                task_desc = task_desc[0] if task_desc else ""
            trajs.append(
                {
                    "dir": dirpath,
                    "task": (task_desc or "").strip(),
                    "steps": steps,
                }
            )
            if args.max_per_app and len(trajs) >= args.max_per_app:
                break

        if not trajs:
            report["warnings"].append(f"{app}: 无可用轨迹")
            continue

        # 2) 按动作骨架分组
        by_skel = defaultdict(list)
        for t in trajs:
            by_skel[skeleton(t["steps"])].append(t)

        templates = []
        for skel, group in by_skel.items():
            if len(group) < args.min_instances:
                continue

            # 3) 只把 input 文本作为参数
            #    注意：click 的目标描述在不同实例间往往是「不同的 UI 路径」，
            #    把它参数化会造出不真实的组合；因此 click 步骤保留首实例描述
            #    作为固定骨架，只对 input 文本做参数化。
            cand_slots = {}
            for pos, (name, arg) in enumerate(group[0]["steps"]):
                if name != "input":
                    continue
                vals = {g["steps"][pos][1] for g in group if g["steps"][pos][0] == "input"}
                if len(vals) > 1 and all(vals):
                    cand_slots[f"input{pos}"] = (pos, "input")

            if not cand_slots:
                continue

            # 4) 用第一条实例作为模板骨架，变化位替换成占位符
            base = group[0]
            traj_tpl = []
            for pos, (name, arg) in enumerate(base["steps"]):
                slot = next((k for k, (p, _) in cand_slots.items() if p == pos), None)
                if slot and name == "input":
                    traj_tpl.append(f"input {{{slot}}}")
                else:
                    # click 目标描述保持首实例文本，作为固定骨架
                    traj_tpl.append(f"{name} {arg}".strip())

            candidates = {}
            for slot, (pos, kind) in cand_slots.items():
                vals = sorted({g["steps"][pos][1] for g in group if g["steps"][pos][0] == kind})
                candidates[slot] = vals

            # 5) task 字符串：优先用真实任务描述做模板化
            task_tpl = base["task"]
            for slot, (pos, kind) in cand_slots.items():
                for v in candidates[slot]:
                    if kind == "input" and v and v in task_tpl:
                        task_tpl = task_tpl.replace(v, f"{{{slot}}}")
                        break

            # 上游 get_app_task_trajectories 用 `trajectory[0].split(' ')[1]`
            # 推断 app 名，因此首步的第一个参数必须是 app 名。
            # 真实采集轨迹通常直接以搜索/点击起步（首参是关键词），
            # 故在轨迹最前面补一个「启动该 app」的动作，既是真实第一步，
            # 也让上游分组正确。
            launch = f"click {app}"

            templates.append(
                {
                    "task": task_tpl,
                    "trajectory": [launch] + traj_tpl,
                    "candidates": candidates,
                    "dependency": "no",
                    "_instances": len(group),
                    "_skeleton": list(skel),
                }
            )

        if not templates:
            report["warnings"].append(
                f"{app}: {len(trajs)} 条轨迹，但无骨架出现 ≥{args.min_instances} 次且含可参数化文本"
            )
            report["apps"][app] = {"trajectories": len(trajs), "templates": 0}
            continue

        d = out / app
        d.mkdir(parents=True, exist_ok=True)
        # 去掉内部字段后写出（上游 get_app_task_trajectories 会忽略未知键，
        # 但保持干净）
        clean = []
        for t in templates:
            clean.append({k: v for k, v in t.items() if not k.startswith("_")})
        (d / "templates.json").write_text(
            json.dumps(clean, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        report["apps"][app] = {
            "trajectories": len(trajs),
            "templates": len(templates),
            "instances": sum(t["_instances"] for t in templates),
            "detail": [
                {
                    "task": t["task"][:80],
                    "instances": t["_instances"],
                    "len": len(t["trajectory"]),
                    "candidates": {k: len(v) for k, v in t["candidates"].items()},
                }
                for t in templates
            ],
        }
        print(
            f"[{app}] 轨迹 {len(trajs)} 条 → 模板 {len(templates)} 个，"
            f"覆盖实例 {report['apps'][app]['instances']} 条"
        )

    out.mkdir(parents=True, exist_ok=True)
    (out / "build_report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"\n[report] {out / 'build_report.json'}")
    for w in report["warnings"]:
        print("  warn:", w)


if __name__ == "__main__":
    main()
