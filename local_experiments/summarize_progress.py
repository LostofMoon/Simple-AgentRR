"""从运行日志解析各 app 的中间复用率（进程未结束时也可用）。"""
import re, sys, json
from collections import defaultdict

path = sys.argv[1] if len(sys.argv) > 1 else '/tmp/real_norerank.log'
pat = re.compile(r"^\[([^\]]+)\]\s+(\d+)/(\d+)\s+hits=(\d+)\s+misses=(\d+)\s+([\d.]+)s\s+\|\s+(.*)$")

agg = defaultdict(lambda: {"tasks": 0, "total_tasks": 0, "hits": 0, "misses": 0, "seconds": 0.0})
for line in open(path, encoding='utf-8', errors='ignore'):
    m = pat.match(line.strip())
    if not m:
        continue
    app, idx, tot, h, ms, sec, task = m.groups()
    a = agg[app]
    a["tasks"] += 1
    a["total_tasks"] = int(tot)
    a["hits"] += int(h)
    a["misses"] += int(ms)
    a["seconds"] += float(sec)

out = {}
for app, a in agg.items():
    steps = a["hits"] + a["misses"]
    out[app] = {
        "tasks_done": a["tasks"], "tasks_total": a["total_tasks"],
        "hits": a["hits"], "misses": a["misses"], "steps": steps,
        "reuse_rate": round(a["hits"] / steps, 4) if steps else None,
        "seconds": round(a["seconds"], 1),
    }

print(json.dumps(out, ensure_ascii=False, indent=2))
th = sum(v["hits"] for v in out.values()); tm = sum(v["misses"] for v in out.values())
ts = th + tm
print(f"\nTOTAL: hits={th} misses={tm} steps={ts} reuse_rate={th/ts:.2%}" if ts else "无数据")
