"""Verify E5a training archives against the sealed original execution."""
from collections import Counter

from semantic_pallet_planner.jev_select.contracts import digest
from semantic_pallet_planner.jev_select.ebank.mining import contrast
from semantic_pallet_planner.jev_select.ebank.pool_train import read, require
from semantic_pallet_planner.jev_select.tier_e.datasets import file_sha256

from e5a_runtime import OUT as OLD, STUDENT, TEACHER

CHECKSUMS_SHA = "b744de5525622dc958ee064636fb4a40deca602149da9babd8e50fa61d3ce72f"
RECEIPT_SHA = "d005e2478d7ec1b2d5b8960eb9c49d2eb15c84f62e6d4356f06da810ad333f49"
OLD_HEAD = "2354dc2a0791e1fe1b577d4b0d2fc60e0eeb223c"
CHECKED = {"exp_card.md", "pool_train_30_manifest.json", "ebank_v2_snapshot.json", "metrics.json", "summary.md"}


def checked_archive(manifest):
    sums = OLD / "checksums.sha256"
    receipt = OLD / "run_receipt.md"
    require(file_sha256(sums) == CHECKSUMS_SHA and file_sha256(receipt) == RECEIPT_SHA,
            "Old E5a checksums or execution receipt changed")
    lines = [line.split() for line in sums.read_text().splitlines()]
    require(len(lines) == len(CHECKED) and {name for _, name in lines} == CHECKED, "Old checksum scope changed")
    for sha, name in lines:
        require(file_sha256(OLD / name) == sha, f"Old E5a hash differs: {name}")
    require(read(OLD / "pool_train_30_manifest.json") == manifest, "Old E5a train manifest changed")
    metrics = read(OLD / "metrics.json")
    snapshot = read(OLD / "ebank_v2_snapshot.json")
    source = {k: v for k, v in metrics["sources"].items() if "/ebank/" in k or
              k.endswith(("exp_card.md", "e5a_runtime.py", "e5a_mine.py"))}
    identity = digest([OLD_HEAD, manifest, source])
    require(metrics["runtime"]["git_head"] == OLD_HEAD and metrics["api_sends"] == 0
            and metrics["allocation"] == manifest["allocation_proof"]
            and metrics["train_identity"] == snapshot["train_identity"] == identity
            and metrics["snapshot_digest"] == digest(snapshot)
            and snapshot["train_manifest_digest"] == digest(manifest), "Old training identity mismatch")
    return metrics["train_orders"], metrics["training"], identity


def verify_root(row, receipt_path, identity):
    require(read(receipt_path) == {"identity": identity, "row": row}, f"Root receipt differs: {receipt_path.name}")
    public = row["starting_public"]
    labels = {row["student_label"], row["teacher_label"]}
    require(len(labels) == 2 and labels <= public["criteria"].keys()
            and set(row["pairs"]) == set(row["outcomes"]) == {STUDENT, TEACHER}
            and digest(public["display_mapping"]) == row["mapping_digest"], "Invalid fork root binding")
    for policy, outcomes in row["outcomes"].items():
        for role in ("student", "teacher"):
            first = outcomes[role]["steps"][0]
            label = row[f"{role}_label"]
            require(first["decision_id"] == row["decision"] and first["pool_digest"] == row["pool_digest"]
                    and first["label"] == label
                    and first["candidate_id"] == public["display_mapping"][label]["candidate_id"],
                    "Same-prefix candidate or continuation evidence differs")
        require(contrast(outcomes["student"], outcomes["teacher"]) == row["pairs"][policy],
                "Same-continuation contrast differs")


def verify_order(entry, evidence, identity):
    cid = entry["component_id"]
    base = OLD / "order_evidence"
    receipt = read(base / f"train_{cid}.json")
    result = receipt["result"]
    rows = result["fork_rows"]
    require(receipt == evidence and receipt["identity"] == identity and receipt["cid"] == cid
            and receipt["scope"] == "train" and receipt["authorized_raw_decode"] == [cid]
            and receipt["guard"] and not any(receipt["guard"].values())
            and result["planned_items"] == entry["items"] and result["band"] == entry["band"]
            and len(rows) == result["roots"] and set(result["baselines"]) == {STUDENT, TEACHER},
            f"Training order evidence mismatch {cid}")
    paths = {base / cid / f"{row['root']}.json" for row in rows}
    require(len(paths) == len(rows) and set((base / cid).iterdir()) == paths, f"Root coverage differs {cid}")
    for row in rows:
        require(row["cid"] == cid and row["band"] == entry["band"], "Root source differs")
        verify_root(row, base / cid / f"{row['root']}.json", identity)
    return receipt


def verified_training(manifest):
    archived, counts, identity = checked_archive(manifest)
    ids = [entry["component_id"] for entry in manifest["orders"]]
    actual_ids = {path.stem.removeprefix("train_") for path in (OLD / "order_evidence").glob("train_*.json")}
    require(ids == [row["cid"] for row in archived] and set(ids) == actual_ids and len(ids) == 30,
            "Sealed training coverage differs")
    orders = [verify_order(entry, order, identity) for entry, order in zip(manifest["orders"], archived, strict=True)]
    rows = [row for order in orders for row in order["result"]["fork_rows"]]
    pairs = Counter(p["sign"] for row in rows for p in row["pairs"].values())
    require(len({row["root"] for row in rows}) == len(rows) == counts["roots"] == 604
            and sum(pairs.values()) == 1208 and pairs == counts["pairs"]
            and sum(len(row["origins"]) for row in rows) == counts["appearances"] == 634,
            "Training root/continuation denominator differs")
    binding = {"identity": identity, "checksums_sha256": CHECKSUMS_SHA, "receipt_sha256": RECEIPT_SHA,
               "manifest_digest": digest(manifest), "roots": len(rows), "pairs": sum(pairs.values()),
               "archived_counts": counts, "current_mining_runs": 0}
    return orders, rows, binding
