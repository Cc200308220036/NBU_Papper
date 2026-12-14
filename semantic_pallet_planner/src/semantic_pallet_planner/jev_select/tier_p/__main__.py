"""Command-line entry for the P1 preflight and explicitly authorized P2 batch."""
import argparse
from pathlib import Path

from ..ledger import read
from ..tier_e import write_json
from .analysis import analyze
from .batch import run_formal
from .manifest import OUTPUT, freeze, require
from .preflight import preflight


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--preflight", action="store_true")
    modes.add_argument("--freeze-only", action="store_true")
    modes.add_argument("--formal-authorization", type=Path)
    modes.add_argument("--analyze", type=Path)
    parser.add_argument("--batch-root", type=Path)
    parser.add_argument("--gate-first-order", action="store_true")
    parser.add_argument("--max-new-slots", type=int)
    args = parser.parse_args(argv)
    require(args.max_new_slots is None or args.max_new_slots > 0, "TIER_P_INVALID_SLOT_LIMIT")
    if args.preflight:
        preflight(args.repo, progress=lambda cid: print(f"Pool 2 audited {cid}", flush=True))
    elif args.freeze_only:
        write_json(args.repo / OUTPUT / "tier_p_12_manifest.json", freeze(args.repo))
    elif args.analyze:
        data = read(args.analyze)
        write_json(args.analyze.with_name("analysis.json"), analyze(data["rows"]))
    else:
        require(args.batch_root is not None, "TIER_P_BATCH_ROOT_REQUIRED")
        manifest = read(args.repo / OUTPUT / "tier_p_12_manifest.json")
        run_formal(args.repo, args.batch_root, manifest, read(args.formal_authorization),
                   gate_first_order=args.gate_first_order, max_new_slots=args.max_new_slots)


if __name__ == "__main__":
    main()
