"""Compute preregistered gates from complete offline denominators."""
import ast
from collections import Counter
from itertools import product
from math import comb
from pathlib import Path

from semantic_pallet_planner.jev_select.ebank import FAMILIES
from semantic_pallet_planner.jev_select.ebank.mining import NATURAL
from semantic_pallet_planner.jev_select.ebank.pool_train import require

ARMS = ("native_argmax", "top2_m5f", "pure_m5f", "calibrated_m0", "calibrated_uniform")


def harm(treatment, control):
    return (treatment["stop"] not in NATURAL and
            (treatment["stop"] != control["stop"] or treatment["placed_items"] < control["placed_items"]))


def holm(raw):
    previous, adjusted = 0.0, {}
    for i, (key, p) in enumerate(sorted(raw.items(), key=lambda row: (row[1], row[0]))):
        previous = max(previous, min(1.0, (len(raw) - i) * p))
        adjusted[key] = previous
    return adjusted


def exact_p(deltas):
    nonzero = [abs(x) for x in deltas if x]
    return sum(sum(a * s for a, s in zip(nonzero, signs, strict=True)) >= sum(deltas)
               for signs in product((-1, 1), repeat=len(nonzero))) / 2**len(nonzero)


def coverage(dev):
    by_band = {}
    for order in dev:
        r = order["result"]
        band = "/".join(map(str, r["band"]))
        observed = by_band.setdefault(band, {"n": 0, "hit": 0, "family": Counter()})
        for evidence in r["matrix"]["WeakPrior_5"]["audits"].values():
            observed["n"] += 1
            observed["hit"] += bool(evidence["hits"])
            observed["family"].update(hit["family"] for hit in evidence["hits"])
    raw = {}
    for band, row in by_band.items():
        n, k = row["n"], row["hit"]
        old = 0.0 if band == "31/40" else 0.069
        row["rate"] = k / n if n else 0
        row["old_reference"] = old
        raw[band] = sum(comb(n, i) * old**i * (1 - old)**(n - i) for i in range(k, n + 1))
    for band, p in holm(raw).items():
        by_band[band].update(raw_p=raw[band], holm_p=p)
    return by_band


def ablations(dev):
    matrix = {}
    for prior in ("WeakPrior", "Uniform"):
        raw = {}
        for level in range(6):
            key = f"{prior}_{level}"
            deltas, by_band, stops, harms = {}, Counter(), Counter(), {}
            audits = []
            for o in dev:
                r = o["result"]
                base, trial = (r["matrix"][k] for k in (f"{prior}_0", key))
                delta = trial["placed_items"] - base["placed_items"]
                deltas[o["cid"]] = delta
                by_band["/".join(map(str, r["band"]))] += delta
                stops[trial["stop"]] += 1
                if harm(trial, base):
                    harms[o["cid"]] = trial["stop"]
                audits.extend(trial["audits"].values())
            if level:
                raw[key] = exact_p(list(deltas.values()))
            matrix[key] = {"orders": len(deltas), "planned_items": sum(o["result"]["planned_items"] for o in dev),
                           "placed_items": sum(o["result"]["matrix"][key]["placed_items"] for o in dev),
                           "net": sum(deltas.values()), "deltas": deltas, "bands": dict(by_band),
                           "stops": dict(stops), "new_or_worse_abnormal": harms, "choice_audits": len(audits),
                           "preserved": sum(a["preserved"] for a in audits),
                           "switches_by_confidence": dict(Counter(
                               "high_risk_projection" if a.get("native") in a.get("projected", []) else
                               ("confidence_lt_half" if a["confidence"] < 0.5 else "confidence_ge_half")
                               for a in audits if not a["preserved"])),
                           "hit_steps": sum(bool(a["hits"]) for a in audits)}
        for key, p in holm(raw).items():
            matrix[key].update(raw_p=raw[key], holm_p=p)
    return matrix


def archive_summary(rows):
    selected = [r for r in rows if r["status"] == "selected"]
    require(len(rows) == 34 and len(selected) == 30 and len({r["slot"] for r in rows}) == 34,
            "Archive slot denominator changed")
    primary, secondary, historic = [], [], []
    for row in selected:
        arms = row["arms"]
        a, b, c, d, u = (arms[key] for key in ARMS)
        primary.append({"slot": row["slot"], "delta": d["placed_items"] - a["placed_items"],
                        "abnormal": harm(d, a)})
        secondary.append({"slot": row["slot"], "delta": d["placed_items"] - u["placed_items"]})
        if b["placed_items"] - c["placed_items"] <= -4:
            historic.append({"slot": row["slot"], "cid": row["cid"], "ordinal": row["ordinal"],
                             "historical_vs_pure": b["placed_items"] - c["placed_items"],
                             "calibrated_vs_native": d["placed_items"] - a["placed_items"],
                             "calibrated_vs_pure": d["placed_items"] - c["placed_items"]})
    require(historic, "Archived −4 comparison missing")
    return {"slots": 30, "archived_rows": 34, "comparable_orders": len({r["cid"] for r in selected}),
            "planned_orders": 12, "unique_states": len({r["full_root"] for r in selected}),
            "calibrated_vs_native": primary, "real_vs_uniform": secondary, "historical_cases": historic,
            "preserved": sum(r["audit"]["preserved"] for r in selected),
            "status_denominator": dict(Counter(r["status"] for r in rows))}


def wire_summary(dev):
    wire = {}
    for order in dev:
        steps = order["result"]["wire"]
        measured = [e for e in steps if "raw_bytes" in e]
        wire[order["cid"]] = {"decisions": len(steps), "n": len(measured),
                              "injected": sum(e["injected"] > 0 for e in measured),
                              "raw_peak": max((e["raw_bytes"] for e in measured), default=None),
                              "compact_peak": max((e["compact_bytes"] for e in measured), default=None),
                              "joint_peak": max((e["joint_tokens"] for e in measured), default=None),
                              "over_raw": sum(e["over_raw"] for e in measured),
                              "over_joint": sum(e["over_joint"] for e in measured)}
    return wire


def hygiene():
    root = Path("semantic_pallet_planner")
    production = root / "src/semantic_pallet_planner/jev_select/ebank"
    scripts = root / "scripts/tier_e"
    paths = sorted([*production.glob("*.py"), *scripts.glob("e5a_*.py")])
    found = []
    for path in paths:
        text = path.read_text()
        if len(text.splitlines()) > 400:
            found.append(f"{path}: module length")
        for node in ast.walk(ast.parse(text)):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.end_lineno - node.lineno >= 80:
                found.append(f"{path}:{node.lineno}: function length")
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                imports = ast.unparse(node)
                if any(f"e{generation}{letter}_" in imports for generation in (3, 4) for letter in "abcdefghijklmnopqrstuvwxyz"):
                    found.append(f"{path}:{node.lineno}: historical script import")
                if path.parent == production and ("stability" in imports or "mock" in imports):
                    found.append(f"{path}:{node.lineno}: prohibited production import")
            if (path.parent == production and isinstance(node, ast.Call) and
                    isinstance(node.func, ast.Name) and node.func.id in {"eval", "exec"}):
                found.append(f"{path}:{node.lineno}: dynamic execution")
    return found


def summarize(train, dev, snapshot):
    require(len(train) == 30 and len(dev) == 12 and sum(o["result"]["planned_items"] for o in dev) == 315,
            "Train or development denominator changed")
    matrix = ablations(dev)
    covers, wire = coverage(dev), wire_summary(dev)
    rows = [r for order in dev for r in order["result"]["m0"]]
    archive = archive_summary(rows)
    full = matrix["WeakPrior_5"]
    checks = hygiene()
    gates = {
        "bank": sum(v["cards"] > 0 for v in snapshot["families"].values()) >= 3 and len(snapshot["cards"]) >= 15,
        "coverage": len(covers) == 3 and all(v["rate"] > v["old_reference"] and v["holm_p"] <= 0.05
                                            for v in covers.values()),
        "gain": full["net"] >= 20 and sum(n > 0 for n in full["bands"].values()) >= 2 and
                full["holm_p"] <= 0.05 and not full["new_or_worse_abnormal"],
        "m0_stop_loss": all(v["delta"] > -3 and not v["abnormal"] for v in archive["calibrated_vs_native"]),
        "engineering_and_wire": not checks and all(not w["over_raw"] and not w["over_joint"] for w in wire.values()),
    }
    roots = [r for order in train for r in order["result"]["fork_rows"]]
    pairs = Counter(pair["sign"] for r in roots for pair in r["pairs"].values())
    training = {"orders": len(train), "baselines": 2 * len(train), "roots": len(roots),
                "appearances": sum(len(r["origins"]) for r in roots), "pairs": dict(pairs),
                "branch_executions": sum(o["result"]["executed"] for o in train),
                "branch_reuses": sum(o["result"]["reused"] for o in train),
                "recovered_roots": sum(o["result"]["recovered"] for o in train),
                "planned_items": sum(o["result"]["planned_items"] for o in train)}
    return {"recommendation": "GO" if all(gates.values()) else "NO_GO", "gates": gates,
            "families": snapshot["families"], "training": training, "train_orders": train, "dev_orders": dev,
            "coverage": covers, "ablation": matrix, "m0": archive, "wire": wire, "hygiene_findings": checks}


def render(metrics):
    train = metrics["training"]
    lines = ["# E5a · E-Bank v2 离线验收", "", f"**{metrics['recommendation']} · EXPOSED_EXPLORATION**", "",
             f"本机完成训练 {train['orders']} 单 / {train['planned_items']} 件、{train['baselines']} 条基线、"
             f"{train['roots']} 个独立分歧根（{train['appearances']} 次出现）。"
             f"同后续配对 {sum(train['pairs'].values())} 次，胜/平/负 "
             f"{train['pairs'].get('positive', 0)}/{train['pairs'].get('neutral', 0)}/{train['pairs'].get('negative', 0)}。",
             f"分支执行 {train['branch_executions']} 次，命中已有结果 {train['branch_reuses']} 次，"
             f"从文件恢复 {train['recovered_roots']} 个分歧根。Pool-2 12 单 / 315 件，144 条消融轨迹。",
             "原始体量与重量来自 BED-BPP，包装承载为合成属性，整单可满足性 UNKNOWN。"
             "监测结果限定于预测静态稳定性。API、网络、凭证和正式留出读取均为 0。",
             "", "## 门槛与经验库", ""]
    lines.extend(f"- {name} · {'PASS' if passed else 'FAIL'}" for name, passed in metrics["gates"].items())
    lines.extend(["", "| 家族 | 卡片 | 状态 | 候选簇 | 未达门槛簇 |", "|---|---:|---|---:|---:|"])
    for f, row in metrics["families"].items():
        lines.append(f"| {f} | {row['cards']} | {row['status']} | {row['observed_clusters']} | {row['rejected_clusters']} |")
    lines.extend(["", "| Pool-2 档 | 命中/多候选步 | 触发率 | Holm p |", "|---|---:|---:|---:|"])
    for band, row in sorted(metrics["coverage"].items()):
        lines.append(f"| {band} | {row['hit']}/{row['n']} | {row['rate']:.1%} | {row['holm_p']:.4f} |")
    lines.extend(["", "触发检验按步计算，订单内可能相关，仅用于探索门槛。", "",
                  "## 递增消融", "", "| 先验/累加档 | 装入/计划 | 净增 | 三档净差 | Holm p | 新异常 |",
                  "|---|---:|---:|---|---:|---:|"])
    for arm, r in metrics["ablation"].items():
        p = f"{r['holm_p']:.4f}" if "holm_p" in r else "NA"
        bands = "/".join(str(v) for _, v in sorted(r["bands"].items()))
        lines.append(f"| {arm} | {r['placed_items']}/{r['planned_items']} | {r['net']:+} | "
                     f"{bands} | {p} | {len(r['new_or_worse_abnormal'])} |")
    reference = sum(order["result"]["m5f"]["placed_items"] for order in metrics["dev_orders"])
    lines.extend(["", f"M5f 冻结参考复跑 {reference}/315。", "", "## M0 槽位", "",
                  "| 槽位 | M0 | 历史 Top-2 | 纯 M5f | 校准 M0 | 校准 Uniform |",
                  "|---|---:|---:|---:|---:|---:|"])
    for row in (r for o in metrics["dev_orders"] for r in o["result"]["m0"] if r["status"] == "selected"):
        parts = " | ".join(str(row["arms"][key]["placed_items"]) for key in ARMS)
        lines.append(f"| {row['slot']} | {parts} |")
    lines.extend(["", "历史 −4 件以纯 M5f 为基准，准入止损以原生 M0 为基准。", ""])
    for case in metrics["m0"]["historical_cases"]:
        lines.append(f"- {case['slot']}：校准相对原生 {case['calibrated_vs_native']:+}，"
                     f"相对纯 M5f {case['calibrated_vs_pure']:+}。")
    lines.extend(["", "## M3-Bank 载荷", "",
                  "| 订单 | 正文步数 | 注入步数 | 原始峰值 B | 紧凑峰值 B | 联合峰值 | 超线原始/联合 |",
                  "|---|---:|---:|---:|---:|---:|---:|"])
    for cid, row in sorted(metrics["wire"].items()):
        lines.append(f"| {cid} | {row['n']} | {row['injected']} | {row['raw_peak']} | {row['compact_peak']} | "
                     f"{row['joint_peak']} | {row['over_raw']}/{row['over_joint']} |")
    lines.extend(["", "## 本机复验", "",
                  "从仓库根目录在 NBU 环境执行。以下两条均通过时才会生成本报告。", "",
                  "```sh",
                  'nbu_python="$(command -v python)"',
                  'env -i PATH=/usr/bin:/bin PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=semantic_pallet_planner/src "$nbu_python" -m unittest semantic_pallet_planner/tests/unit/test_e5_ebank_v2.py -v',
                  'env -i PATH=/usr/bin:/bin PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=semantic_pallet_planner/src "$nbu_python" semantic_pallet_planner/scripts/tier_e/e5a_build_and_audit.py --jobs 8',
                  "```", "",
                  f"主审计内部墙钟 {metrics['wall_seconds']:.2f} s。逐单证据、源码散列和分母见 metrics.json。",
                  "首轮因本地系统探测白名单及源码身份变更中断，分歧证据保存在 order_evidence_initial_interrupted。",
                  "本报告基于最终源码身份下的独立完整运行。"])
    return "\n".join(lines) + "\n"
