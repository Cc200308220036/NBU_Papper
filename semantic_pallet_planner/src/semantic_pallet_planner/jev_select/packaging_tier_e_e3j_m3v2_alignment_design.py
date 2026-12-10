"""Read-only E3j archive diagnosis and M3-v2 public request construction."""
from __future__ import annotations

import argparse
from decimal import Decimal
from pathlib import Path

from . import packaging_tier_e_e3f_cross_source_diag as diag
from . import packaging_tier_e_e3f_step as step
from . import packaging_tier_e_e3i_pool2_step as e3i
from . import packaging_tier_e_memory as memory
from . import packaging_tier_e_probe as probe
from .contracts import canonical, digest

OUTPUT = diag.OUTPUTS / "EXP_TIER_E_20261210_E3J_M3V2_ALIGNMENT_DESIGN"
E3B = diag.OUTPUTS / "EXP_TIER_E_20261209_E3B_LIVE"
E3F = step.LIVE
E3I = e3i.LIVE
M0, M3 = step.ARMS
STATES = {
    "baseline_4/D0002": (E3B, "00100027", "NEW_00100027_source_difficult", "C02"),
    "00100090/D0003": (E3F, "00100090", "NEW_00100090_controlled_capacity_tight", "C18"),
    "00100555/D0002": (E3I, "00100555", "E3I_00100555", "C26"),
    "00101121/D0004": (E3I, "00101121", "E3I_00101121", "C48"),
    "00102102/D0003": (E3I, "00102102", "E3I_00102102", "C36"),
    "00100150/D0003": (E3F, "00100150", "NEW_00100150_controlled_base", None),
}
GEOMETRY_NEGATIVE = "00100150/D0003"
require = probe._require


def raw_slot(archive, stem, repeat, arm):
    if archive == E3B:
        return f"{stem}__{arm}__R{repeat:03d}_D0000"
    return f"{stem}__R{repeat:02d}__{arm}"


def archive_pairs(repo, archive, stem):
    pairs = []
    for repeat in range(1, 4):
        arms = []
        for arm in (M0, M3):
            slot = raw_slot(archive, stem, repeat, arm)
            raw = repo / archive / "raw"
            request = diag.read_json(raw / f"{slot}.request.json")
            response = diag.read_json(raw / f"{slot}.response.json")
            body = request["request_body"]
            for record in (request, response):
                probe.assert_desensitized_artifact(record)
                require(record["slot_id"] == slot and record["method_id"] == arm
                        and record["request_body_sha256"] == digest(body), "ARCHIVED_SLOT_BINDING_CHANGED", slot)
            require(response["parse_status"] == "selected" and response["served_model"] == probe.DEFAULT_MODEL
                    and response["http_status"] == 200 and response["transport_origin"] == "jev"
                    and response["network_attempted"] is True, "ARCHIVED_RESPONSE_NOT_LIVE", slot)
            answer = response["raw_response_json"]["answers"]["next_action"]
            labels = question_criteria(body)
            require(labels.keys() == answer["probabilities"].keys() and
                    answer["choice"] == response["selected_display_id"] and
                    answer["probabilities"][answer["choice"]] == response["selected_probability"],
                    "ARCHIVED_PROBABILITY_BINDING_CHANGED", slot)
            arms.append({"request": body, "answer": answer, "slot": slot,
                         "card_ids": (request["retrieval_audit"] or {}).get("selected_card_ids", []),
                         "response_digest": digest(response)})
        pairs.append(tuple(arms))
    for pos in range(2):
        require(all(pair[pos]["request"] == pairs[0][pos]["request"] for pair in pairs),
                "ARCHIVED_REPEAT_REQUEST_CHANGED", stem)
    return pairs


def question_criteria(body):
    return body["questions"]["next_action"]["criteria"]


def comparisons(criteria, fit):
    strict = set(diag.strict_pairs(criteria, fit))
    broad = set(strict)
    for low, low_fit in fit.items():
        a = criteria[low]
        for high, high_fit in fit.items():
            b = criteria[high]
            if (a["pick_object"] == b["pick_object"] and
                {a["pose"]["yaw_deg"], b["pose"]["yaw_deg"]} == {0, 90} and low_fit < high_fit):
                broad.add((low, high))
    return strict, broad


def choice_details(criteria, label):
    row = criteria[label]
    return {"label": label, "box": row["pick_object"], "yaw_deg": row["pose"]["yaw_deg"],
            "z_base_mm": row["pose"]["z_base_mm"], "fit_count": row["features"]["visible_buffer_floor_fit_count"],
            "wall_mm": row["features"]["min_wall_clearance_mm"], "geometry_score": row["features"]["geometry_score"]}


def probability_shifts(left, right, labels):
    deltas = {label: right[label] - left[label] for label in labels}
    gains = [value for value in deltas.values() if value > 0]
    total = sum(gains, Decimal(0))
    return {
        "label_count": len(labels), "positive_gain_count": len(gains), "positive_gain_sum": float(total),
        "largest_gain_share": float(max(gains) / total) if gains else None,
        "gain_hhi": float(sum((gain / total) ** 2 for gain in gains)) if gains else None,
        "net_change": float(sum(deltas.values())), "m0_mass": float(sum(left[label] for label in labels)),
        "m3_mass": float(sum(right[label] for label in labels)),
    }


def diagnose_pairs(pairs, focus_label):
    base, variant = (arm["request"] for arm in pairs[0])
    criteria = question_criteria(variant)
    base_criteria = question_criteria(base)
    require(tuple(criteria) == tuple(base_criteria), "ARCHIVED_PAIR_ORDER_CHANGED")
    geometry = diag.floor_geometry(base["state"], base_criteria)
    fit = {row["candidate_id"]: set(row["fit_ids"]) for row in geometry["actions"] if row["status"] == "VALUE"}
    require(all(row["features"]["visible_buffer_floor_fit_count"] == (len(fit[label]) if label in fit else None)
                for label, row in criteria.items()), "ARCHIVED_FLOOR_FEATURE_CHANGED")
    strict, broad = comparisons(criteria, fit)
    max_fit = max(map(len, fit.values()), default=None)
    max_labels = [label for label in fit if len(fit[label]) == max_fit]
    equal_counts = {}
    for label in fit:
        box = criteria[label]["pick_object"]
        equal_counts.setdefault(box, []).append(label)
    best_labels = {box: [label for label in same_box if len(fit[label]) == max(len(fit[key]) for key in same_box)]
                   for box, same_box in equal_counts.items()}
    repetitions = []
    for left, right in pairs:
        old, new = left["answer"]["choice"], right["answer"]["choice"]
        a, b = ({label: Decimal(str(value)) for label, value in arm["answer"]["probabilities"].items()}
                for arm in (left, right))
        margins = [probs[label] - max(value for key, value in probs.items() if key != label)
                   for probs, label in ((a, old), (b, new))]
        rounding = old != new and min(margins) <= step.ROUNDING_MARGIN
        labels = list(criteria)
        focus_box = criteria[focus_label]["pick_object"]
        strict_better = set(high for low, high in strict if low == old)
        repetitions.append({
            "archive_slots": [left["slot"], right["slot"]],
            "response_digests": [left["response_digest"], right["response_digest"]],
            "m0": choice_details(criteria, old), "m3": choice_details(criteria, new),
            "focus_probability": [float(a[focus_label]), float(b[focus_label])],
            "focus_delta": float(b[focus_label] - a[focus_label]),
            "m0_choice_probability": [float(a[old]), float(b[old])],
            "m3_choice_probability": [float(a[new]), float(b[new])],
            "probability_delta_by_label": {label: float(b[label] - a[label]) for label in labels},
            "all_candidates": probability_shifts(a, b, labels),
            "max_fit_candidates": probability_shifts(a, b, max_labels),
            "focus_box_best": probability_shifts(a, b, best_labels.get(focus_box, [])),
            "same_yaw_strict_improvements_over_m0": probability_shifts(a, b, sorted(strict_better)),
            "margins": list(map(float, margins)), "rounding_sensitive": rounding,
            "strict_geometric_gain": (old, new) in strict, "broad_geometric_gain": (old, new) in broad,
            "clear_strict_gain": (old, new) in strict and not rounding,
            "clear_broad_gain": (old, new) in broad and not rounding,
        })
    return {"archived_cards": pairs[0][1]["card_ids"], "archived_memory": variant["state"]["memories"],
            "focus_label": focus_label, "candidate_count": len(criteria), "max_fit": max_fit,
            "max_fit_labels": max_labels, "box_best_labels": best_labels, "repeats": repetitions}

def dry_request(base, legacy, library, config, tags, historical_cards, *, expect_geometry_reject):
    body, audit = memory.build_aligned_fs_request(base, library, config, excluded_sources=tags)
    retrieval = audit["retrieval"]
    criteria = question_criteria(body)
    m0 = question_criteria(base)
    require(canonical(list(criteria)) == canonical(list(m0)), "DRY_RUN_ORDER_BYTES_CHANGED")
    require(retrieval["injected_utf8_bytes"] <= 1600 and audit["leakage"]["passed"],
            "DRY_RUN_REQUEST_AUDIT_FAILED")
    if expect_geometry_reject:
        require(retrieval["gate_outcome"] == "REJECTED_FLOOR_GEOMETRY_GATE"
                and not retrieval["floor_geometry_gate"]["passed"], "UPPER_DOMINANT_STATE_MUST_BE_REJECTED")
    else:
        require(retrieval["injection_nonempty"] and retrieval["selected_card_ids"] == historical_cards,
                "EXPECTED_TRAINING_CARD_CHANGED")
    if retrieval["injection_nonempty"]:
        legacy_view = question_criteria(legacy)
        stripped = {key: row | {"features": {name: value for name, value in row["features"].items()
                                            if name not in memory.ALIGNED_FLOOR_KEYS}}
                    for key, row in criteria.items()}
        require(stripped == legacy_view, "ALIGNED_REQUEST_CHANGED_ARCHIVED_F1_FACTS")
        require(not any("weighing height cost" in canonical(entry).lower() for entry in body["state"]["memories"]),
                "LEGACY_HEIGHT_GUIDANCE_REMAINED")
    else:
        require(canonical(body) == canonical(base) and not audit["relation_count"], "GATE_MISS_MUST_EQUAL_M0")
    return {"candidate_count": len(criteria), "display_order_digest": digest(list(criteria)),
            "m0_request_digest": digest(base), "request_digest": digest(body),
            "byte_equal_to_m0": canonical(body) == canonical(base),
            "m0_request_utf8_bytes": len(canonical(base).encode("utf-8")),
            "aligned_memory": body["state"]["memories"],
            "dominated_floor_rows": sum(row["features"].get("is_floor_fit_dominated", False)
                                        for row in criteria.values()), **audit}


def run(repo):
    with step.offline() as guard:
        components, formal, development, history = e3i.split_metadata(repo)
        pool2 = {cid for archive, cid, _, _ in STATES.values() if archive == E3I}
        e3i.authorize_targets(pool2, formal, development, history)
        library = memory.build_default_tier_e_library(repo)
        require(library["library_digest"] == diag.read_json(repo / E3I / "config.json")["plan"]["library_digest"],
                "FROZEN_TRAINING_LIBRARY_CHANGED")
        old_aliases = {alias for cid in history for alias in components[cid].identities}
        require(all(card["private_provenance"]["original_order"] in old_aliases
                    for card in memory._select_library_cards(library, "fs_only")[0]), "NONHISTORICAL_FS_CARD")
        config = diag.retrieval_config(.86) | {"max_upper_geometry_advantage": 0.0,
                                              "injection_template": memory.ALIGNED_TEMPLATE}
        diagnosis, checks = {}, {}
        for state, (archive, cid, stem, focus) in STATES.items():
            pairs = archive_pairs(repo, archive, stem)
            left, right = pairs[0]
            tags = {cid, f"SG_{cid}"}
            if archive == E3I:
                aliases = set(components[cid].identities)
                tags |= aliases | {f"SG_{alias}" for alias in aliases} | {f"BEDBPP_COMPONENT_{cid}"}
            checks[state] = dry_request(left["request"], right["request"], library, config, tags, right["card_ids"],
                                        expect_geometry_reject=state == GEOMETRY_NEGATIVE)
            if focus is not None:
                diagnosis[state] = diagnose_pairs(pairs, focus)
        counters = dict(guard)
    require(counters == {"credential_reads": 0, "network_attempts": 0}, "OFFLINE_GUARD_FAILED")
    return {"source_base": "9241168e0", "offline_guard": counters, "api_calls": 0,
            "isolation": {"authorized_pool2_components": sorted(pool2), "pool1_manifest_reads": 0,
                          "pool1_order_reads": 0, "candidate_enumerations": 0, "order_replays": 0},
            "library_digest": library["library_digest"], "m3_v2_config": config,
            "dry_run": checks, "diagnosis": diagnosis}


def percent(value):
    return "—" if value is None else f"{value:.0%}"


def render(metrics):
    lines = [
        "# E3j · M3-v2 公开特征与经验对齐",
        "",
        "0 模型调用、0 凭证读取、0 网络尝试。只读历史原始请求及响应；池 1 清单和订单未读取，"
        "本轮未生成候选或回放订单。E3b/E3f 为已暴露来源，E3i 为 BED-BPP 组件级开发样本。",
        "",
        "## 历史响应 · 各三对",
        "",
        "| 状态 | 观察位 M0→M3 概率 | 全池最高 fit（候选数） | 最高 fit 位获得正增量的数量 | 其最大单个增量占比 | 明确严格几何 / 广义几何（含敏感） |",
        "|---|---|---:|---|---|---|",
    ]
    for state, row in metrics["diagnosis"].items():
        repeats = row["repeats"]
        changes = " / ".join(f"{p['focus_probability'][0]:.2f}→{p['focus_probability'][1]:.2f}" for p in repeats)
        stats = [p["max_fit_candidates"] for p in repeats]
        positive = " / ".join(str(stat["positive_gain_count"]) for stat in stats)
        shares = " / ".join(percent(stat["largest_gain_share"]) for stat in stats)
        clear = sum(p["clear_strict_gain"] for p in repeats)
        broad = sum(p["broad_geometric_gain"] for p in repeats)
        lines.append(f"| {state} | {row['focus_label']} {changes} | {row['max_fit']}（{len(row['max_fit_labels'])}） | "
                     f"{positive} | {shares} | {clear}/3 · {broad}/3 |")
    pool = metrics["diagnosis"]["00100555/D0002"]["repeats"]
    awarded = [p for p in pool if p["m3"]["label"] != p["m0"]["label"]]
    m0, m3 = awarded[0]["m0"], awarded[0]["m3"]
    reinforced = metrics["diagnosis"]["00101121/D0004"]["repeats"]
    upper = metrics["diagnosis"]["00102102/D0003"]["repeats"]
    before, after = zip(*(p["focus_probability"] for p in reinforced))
    clear_broad = sum(p["clear_broad_gain"] for p in pool)
    lines += [
        "",
        f"- 00100555 有 {len(awarded)}/3 次同箱 {m0['label']}→{m3['label']}，"
        f"朝向 {m0['yaw_deg']}°→{m3['yaw_deg']}°，fit {m0['fit_count']}→{m3['fit_count']}，"
        f"墙距 {m0['wall_mm']:g}→{m3['wall_mm']:g} mm。两次都落入两位小数敏感区间，"
        f"几何上属于广义改善，明确广义翻盘为 {clear_broad}/3。",
        f"- 00101121 三次保留 {reinforced[0]['m3']['label']}，所报候选概率由 "
        f"{min(before):.2f}–{max(before):.2f} 升到 {min(after):.2f}–{max(after):.2f}。"
        f"00102102 三次保留上层 {upper[0]['m3']['label']}。",
        "- 概率分散按各标签 Δp 的正部计算，最大单个占比为组内最大正增量除以正增量总和。"
        "逐标签变化、同箱最高 fit、严格优位及正增量 HHI 在 metrics.json。最高 fit 是计数相等，"
        "不代表箱体、姿态或可容纳的箱集合相同。",
        "- 现有归档与分散假设相符。M3-v1 同时加入 F1 与经验卡，历史配对无法单独识别孤立计数、"
        "经验散文或候选数量对概率变化各自的作用。",
        "",
        "## M3-v2 · 六状态请求构造",
        "",
        "显式启用 compact_aligned_v2 时，沿用 fs_only 历史训练库、严格跨源、Gate-1 上层优势 0.00、"
        "Gate-2 0.86。只给地板候选加入同箱跨朝向 fit 缺口及其布尔标记。"
        "经验按字段名要求回避有缺口地板位，在可比无缺口地板位间优先高 geometry_score 与短墙距。"
        "零未来信息、模型概率和 PCT 预评输入，标签不增删且顺序字节一致。默认仍使用历史模板。",
        "",
        "| 状态 | 门控 | 候选数 | 有关系特征的地板候选 | 经验字节 | 请求与 M0 完全相同 |",
        "|---|---|---:|---:|---:|---|",
    ]
    for state, review in metrics["dry_run"].items():
        ret = review["retrieval"]
        lines.append(f"| {state} | {ret['gate_outcome']} | {review['candidate_count']} | {review['relation_count']} | "
                     f"{ret['injected_utf8_bytes']} | {'是' if review['byte_equal_to_m0'] else '否'} |")
    lines += [
        "", "## 下一轮最小预算",
        "",
        "主指标沿用同箱同朝向、可容纳可见箱集合严格扩大、两臂首选均领先次席超过 0.01，"
        "并要求两臂实际选后 v2 STABLE。次指标仅把朝向扩至同箱 0°/90° 可行旋转，"
        "保留严格集合包含、舍入与稳定性要求。另记原始几何改善、fit 数、墙距、上层和跨箱改选。",
        "",
        "建议优先冻结 00100555 和 00100090，在同批做 M3-v1 / M3-v2 单步配对，"
        "2 状态 × 2 臂 × 3 重复 = 12 次，0 重试。"
        "如需同批重测 M0，2 状态 × 3 臂 × 3 重复 = 18 次；"
        "也可将 18 次用于双臂并增加 00102102 作为上层选择对照。"
        "双臂矩阵以同批 M3-v1 为参照，三臂矩阵可进一步直接检验相对同批 M0 的翻盘。"
        "历史 M0/M3-v1 适合描述性对照，两状态试验仅作开发信号。"
        "实跑需另行授权。池 1 继续冻结。",
        "",
        "详细概率、门控及请求摘要见 [metrics.json](metrics.json)。",
    ]
    return "\n".join(lines) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", type=Path, default=Path.cwd())
    parser.add_argument("--output", type=Path, default=OUTPUT)
    args = parser.parse_args(argv)
    repo = args.repo_root.resolve()
    output = (repo / args.output).resolve()
    metrics = run(repo)
    output.mkdir(parents=True)
    probe._atomic_write_json(output / "metrics.json", metrics)
    probe._atomic_write_text(output / "diagnosis.md", render(metrics))
    print(canonical({"offline_guard": metrics["offline_guard"], "checked_states": len(metrics["dry_run"]),
                     "diagnosed_states": len(metrics["diagnosis"]), "api_calls": 0}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
