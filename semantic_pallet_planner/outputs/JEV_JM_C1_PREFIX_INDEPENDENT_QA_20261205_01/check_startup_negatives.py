"""Exercise startup rejection and the legacy P01 cursor in an isolated checkout."""
import argparse
from copy import deepcopy
from importlib.metadata import version
import json
from pathlib import Path
import platform
import subprocess
import sys
from tempfile import TemporaryDirectory

from semantic_pallet_planner.jev_select import packaging_d1_production as p01
from semantic_pallet_planner.jev_select.contracts import JevSelectError, canonical, digest


MODULE = "semantic_pallet_planner.jev_select.packaging_c1_prefix"
P01 = Path("semantic_pallet_planner/outputs/JEV_JM_D1_P01_PRODUCTION_20261203_01/schedule.json")


def sealed(value):
    value["record_digest"] = digest({k: v for k, v in value.items() if k != "record_digest"})


def reject(path, code, root):
    result = subprocess.run([sys.executable, "-m", MODULE, "--root", str(root), "--validate", str(path)],
                            capture_output=True, text=True, check=False)
    assert result.returncode == 1 and result.stderr.startswith(code) and not result.stdout, result
    return {"exit_code": result.returncode, "error": code}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("local_material", type=Path)
    parser.add_argument("--scratch", type=Path, required=True)
    args = parser.parse_args()
    material = json.loads(args.local_material.read_bytes())
    results = {}
    with TemporaryDirectory(dir=args.scratch) as temporary:
        temp = Path(temporary).resolve()
        for case in ("cursor_4", "coherent_other_action", "historical_monitor_digest"):
            edited = deepcopy(material)
            a, b = (edited["starts"][r]["pending_event"] for r in ("A", "B"))
            if case == "cursor_4":
                edited["starts"]["A"]["cursor"] = 4
            elif case == "coherent_other_action":
                for field in ("selected_candidate_id", "selected_display_id", "candidate_digest"):
                    a["selection"][field] = b["selection"][field]
                a["proposed_action"] = b["proposed_action"]
            else:
                edited["inherited_commits"][0]["monitor_result_digest"] = "0" * 64
            sealed(edited["starts"]["A"])
            sealed(edited)
            path = temp / f"{case}.json"
            path.write_text(canonical(edited), encoding="utf-8")
            results[case] = reject(path, "c1_prefix_startup_material_changed", Path("."))
        # Copy 31 pinned originals to a fresh root. The real stage file is deliberately absent.
        from semantic_pallet_planner.jev_select.packaging_c1_prefix import REGISTRATION

        missing_root = temp / "missing"
        paths = json.loads(REGISTRATION.read_bytes())["files"]
        target = material["target"]["path"]
        for relative in paths:
            if relative != target:
                copy = missing_root / relative
                copy.parent.mkdir(parents=True, exist_ok=True)
                copy.write_bytes(Path(relative).read_bytes())
        results["missing_stage_000022"] = reject(args.local_material, "c1_prefix_missing_original", missing_root)
        results["missing_stage_000022"]["available_originals"] = len(paths) - 1

    # Use the real P01 saved execution as data. The constructor performs no startup admission or dispatch.
    execution = json.loads(P01.read_bytes())["executions"][0]
    old = p01._initial(execution)
    assert (old["cursor"], old["phase"], old["state"]["placed_count"], old["events"]) == (4, "SELECTED", 1, [])
    execution["material"]["retained"]["arrival_cursor"] = 6
    try:
        p01._initial(execution)
    except JevSelectError as exc:
        assert str(exc).startswith("pair_prefix_cursor")
        results["p01_cursor_6"] = {"error": "pair_prefix_cursor"}
    else:
        raise AssertionError("legacy P01 cursor guard accepted 6")
    results["p01_cursor_4"] = {"cursor": old["cursor"], "phase": old["phase"],
                              "inherited_placed": old["state"]["placed_count"], "new_events": len(old["events"])}
    print(json.dumps(dict(results=results, platform=platform.platform(), python=platform.python_version(),
                          dependencies={k: version(k) for k in ("jsonschema", "numpy", "scipy")}), indent=2))


if __name__ == "__main__":
    main()
