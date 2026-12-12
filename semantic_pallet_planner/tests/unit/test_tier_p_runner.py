"""P1 synthetic faults and recovery through the unchanged public episode engine."""
from pathlib import Path
from tempfile import TemporaryDirectory
from io import BytesIO
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from semantic_pallet_planner.jev_select import episode, ledger, packaging_runtime
from semantic_pallet_planner.jev_select.contracts import JevSelectError, canonical, digest
from semantic_pallet_planner.jev_select.packaging_remote import RequestLedger
from semantic_pallet_planner.jev_select.tier_e import LocalBaselineSelector, pool1_isolation_guard
from semantic_pallet_planner.jev_select.tier_p.batch import PermitBudgetExhausted, ScopedRequestLedger, matrix, run_formal
from semantic_pallet_planner.jev_select.tier_p.manifest import PROTOCOL
from semantic_pallet_planner.jev_select.tier_p.retrieval import Gate
from semantic_pallet_planner.jev_select.tier_p.runner import DryTransport, configuration, live_transport, run_slot
from semantic_pallet_planner.jev_select.tier_p.wire import M0
from semantic_pallet_planner.jev_select.transport import (
    outcome, read_sanitized_http_error_body, sanitized_http_error_body, strict_json, validate_transport,
)


class Interrupted(BaseException):
    pass


def item(name, size=(100, 100, 100), mass=1, capacity=100):
    return {"item_id": name, "mass_kg": mass, "dimensions_mm": dict(zip(("length", "width", "height"), size)),
            "stackable": True, "top_load_limit_kg_synthetic": capacity, "fragile": False,
            "weight_class": "medium", "product_category": "general"}


def fixture_task(*items):
    version = packaging_runtime.DATA_VERSION
    attrs = {row["item_id"]: {"object_id": row["item_id"], "physical_top_load_limit_kg": row["top_load_limit_kg_synthetic"],
                              "cargo_category": "general", "packaging": {"reinforced": False},
                              "labels": {"no_top_load": False, "max_top_load_kg": row["top_load_limit_kg_synthetic"]}}
             for row in items}
    return {"version": version, "task_id": "P1_FIXTURE", "mode": "controlled_packaging",
            "layer": "CONSTRUCTED_MECHANISM", "feasibility_status": "UNKNOWN", "regions": [],
            "reference_policy": {"version": version, "rules": []}, "instruction_text": packaging_runtime.INSTRUCTION,
            "container": {"container_id": "fixture", "coordinate_frame": "container_bottom_center",
                          "length_mm": 1000, "width_mm": 1000, "max_height_mm": 1000, "max_payload_kg": 1000},
            "items": list(items), "attributes": attrs}


def input_for(arm=M0, items=None):
    task = fixture_task(*(items or [item("a")]))
    entry = {"component_id": "FIXTURE", "band": [14, 20], "cohort": "Core-6", "items": len(task["items"])}
    slot = next(row for row in matrix([entry]) if row["arm"] == arm)
    return task, slot


class TierPRunnerTests(unittest.TestCase):
    def test_persisted_intent_checks_active_cap_before_transport(self):
        task, first = input_for()
        second = first | {"id": first["id"] + "_second"}
        fake = DryTransport()
        with TemporaryDirectory() as scratch, pool1_isolation_guard(allow_raw=False):
            root = Path(scratch)
            requests = ScopedRequestLedger(root / "requests", hard_cap=2, permit_cap=2)

            def run(slot, active_ledger):
                return run_slot(root / slot["id"], slot, task, digest("fixture"), Gate([]), {"FIXTURE"},
                                active_ledger, fake)

            run(first, requests)

            def cut(state, _value):
                if state == "INTENT":
                    raise Interrupted()

            requests.hook = cut
            with self.assertRaises(Interrupted):
                run(second, requests)
            snapshot = ledger.read(requests.path)
            self.assertEqual(snapshot["requests"][-1]["state"], "INTENT")
            limited = ScopedRequestLedger(requests.root, hard_cap=2, permit_cap=1)
            with self.assertRaisesRegex(PermitBudgetExhausted, "TIER_P_PERMIT_BUDGET_EXHAUSTED"):
                run(second, limited)
            self.assertEqual(ledger.read(requests.path), snapshot)
            self.assertEqual(fake.calls, 1)
            released = ScopedRequestLedger(requests.root, hard_cap=2, permit_cap=2)
            self.assertEqual(run(second, released)["termination"], "ALL_ITEMS_PLACED")
            self.assertEqual(fake.calls, 2)

    def test_first_order_release_resumes_same_ledger_under_full_permit(self):
        class StubLiveTransport(DryTransport):
            origin = "jev"

            def complete(self, body):
                response = super().complete(body)
                payload = strict_json(validate_transport(response))
                payload["usage"] = {"input_tokens": 100, "output_tokens": 20}
                return outcome("OK", canonical(payload).encode(), http_status=200, network_attempted=True)

        entries = [
            {"component_id": f"FIXTURE{index}", "component_member_raw_keys": [f"FIXTURE{index}"],
             "cohort": "Core-6" if index < 6 else "Expansion-6", "band": [14, 20], "items": 1}
            for index in range(12)
        ]
        manifest = {"protocol": PROTOCOL, "orders": entries, "first_order": {"hard_cap": 228},
                    "budget": {"Full-12": {"hard_cap": 3720}}}
        first = {"phase": "P2", "manifest_digest": digest(manifest), "gate_digest": digest([]), "max_sends": 228,
                 "max_retries": 0, "owner_approval_ref": "synthetic-first", "release": "FIRST_ORDER_ONLY"}
        full = first | {"max_sends": 3720, "owner_approval_ref": "synthetic-full", "release": "FULL_RELEASE"}
        transport = StubLiveTransport()

        def materialize_stub(_repo, entry, _allowed, *, formal):
            self.assertTrue(formal)
            return fixture_task(item("a")) | {"task_id": entry["component_id"]}

        scope = "semantic_pallet_planner.jev_select.tier_p.batch"
        with TemporaryDirectory() as scratch, pool1_isolation_guard(allow_raw=False) as counters, patch(
            f"{scope}.load_cards", return_value=[]
        ), patch(f"{scope}.materialize", side_effect=materialize_stub), patch(
            f"{scope}.live_transport", return_value=transport
        ):
            root = Path(scratch)
            with self.assertRaisesRegex(JevSelectError, "TIER_P_INVALID_AUTHORIZED_CAP"):
                run_formal(root, root, manifest, first | {"max_sends": 229})
            self.assertFalse((root / "batch.json").exists())
            self.assertEqual(transport.calls, 0)

            result = run_formal(root, root, manifest, first)
            self.assertTrue(result["first_order_gate_passed"])
            self.assertEqual(transport.calls, 12)
            self.assertTrue(all(row["termination"] == "NOT_RUN" for row in result["rows"][14:]))
            frozen_binding = ledger.read(root / "batch.json")
            ledger_path = root / "requests/requests.json"
            first_ledger = ledger.read(ledger_path)

            resumed = run_formal(root, root, manifest, full, gate_first_order=False, max_new_slots=3)
            self.assertEqual(transport.calls, 13)
            self.assertEqual(resumed["rows"][:14], result["rows"][:14])
            self.assertNotEqual(resumed["rows"][16]["termination"], "NOT_RUN")
            self.assertEqual(ledger.read(root / "batch.json"), frozen_binding)
            self.assertEqual(ledger.read(ledger_path)["max_sends"], 3720)
            self.assertEqual(ledger.read(ledger_path)["requests"][:12], first_ledger["requests"])
            self.assertEqual(ledger.read(root / "current_permit.json"), full)

            capped = run_formal(root, root, manifest, full | {"max_sends": 13}, gate_first_order=False)
            self.assertEqual(capped["pause_reason"], "TIER_P_PERMIT_BUDGET_EXHAUSTED")
            self.assertEqual(capped["rows"][17]["termination"], "NOT_RUN")
            self.assertEqual(capped["requests"]["send_reservations"], 13)
            self.assertEqual(transport.calls, 13)
            again = run_formal(root, root, manifest, full, gate_first_order=False, max_new_slots=1)
            self.assertEqual(again["rows"][17]["termination"], "ALL_ITEMS_PLACED")
            self.assertEqual(transport.calls, 14)
            self.assertFalse(any(counters.values()))

    def test_live_adapter_uses_sanitized_4xx_and_5xx_wire_with_stubbed_boundary(self):
        task, _ = input_for()
        config = configuration(task, digest("fixture"))
        client = live_transport(config)
        self.assertTrue(client.capture_http_error_body)
        self.assertEqual(config["max_retries"], 0)
        fake_credential = "fixture-only-token"
        response = b'{"error":{"code":"rate_limit","message":"fixture-only-token"}}'
        public = {"model": config["model"], "questions": {}, "state": {}}
        for status in (429, 503):
            with self.subTest(status=status), pool1_isolation_guard(allow_raw=False), patch(
                    "semantic_pallet_planner.jev_select.transport.credential", return_value=fake_credential), patch(
                    "semantic_pallet_planner.jev_select.transport.urllib.request.build_opener") as factory:
                factory.return_value.open.side_effect = HTTPError(
                    config["endpoint"], status, "fixture", None, BytesIO(response),
                )
                result = client.complete(public)
            self.assertEqual(result["http_status"], status)
            self.assertEqual(result["status"], "PROVIDER_FAILURE")
            safe = validate_transport(result)
            self.assertNotIn(fake_credential.encode(), safe)
            self.assertTrue(read_sanitized_http_error_body(safe))
            self.assertEqual(factory.return_value.open.call_count, 1)

    def test_synthetic_six_arms_complete_with_same_monitored_entry(self):
        task, _ = input_for()
        entry = {"component_id": "FIXTURE", "band": [14, 20], "cohort": "Core-6", "items": 1}
        rows = matrix([entry])
        with TemporaryDirectory() as scratch, pool1_isolation_guard(allow_raw=False) as counters:
            root = Path(scratch)
            requests = RequestLedger(root / "requests", max_sends=12)
            for row in rows:
                fake = DryTransport() if row["arm"] not in ("local_first", "local_geometry") else None
                receipt = run_slot(root / row["id"], row, task, digest("fixture"), Gate([]), {"FIXTURE"}, requests, fake)
                self.assertEqual(receipt["termination"], "ALL_ITEMS_PLACED")
                self.assertEqual(receipt["v2"], {"STABLE": 1})
            self.assertEqual(requests.statistics()["model_calls"], 0)
            self.assertFalse(any(counters.values()))
            self.assertEqual(len(rows), 14)

    def test_request_and_episode_interruptions_resume_without_second_send_or_commit(self):
        task, slot = input_for()
        saved_phases = ("after_selected_checkpoint", "after_monitored_checkpoint", "after_commit_checkpoint")
        for phase in (*saved_phases, "RESPONSE_SAVED", "SENDING"):
            with self.subTest(phase=phase), TemporaryDirectory() as scratch, pool1_isolation_guard(allow_raw=False):
                root = Path(scratch)
                fake = DryTransport()

                def cut(name, _value):
                    if phase == name:
                        raise Interrupted()

                requests = RequestLedger(root / "requests", max_sends=1, hook=cut)
                args = (root / "slot", slot, task, digest("fixture"), Gate([]), {"FIXTURE"}, requests, fake)
                with self.assertRaises(Interrupted):
                    run_slot(*args, hook=cut)
                report = run_slot(*args)
                checkpoint = ledger.read(root / "slot/checkpoint.json")
                if phase == "SENDING":
                    self.assertEqual(report["termination"], "UNKNOWN_IN_FLIGHT")
                    self.assertEqual(requests.data["requests"][0]["state"], "UNKNOWN_SEND")
                    self.assertEqual((fake.calls, report["placed_items"]), (0, 0))
                else:
                    self.assertEqual((fake.calls, report["placed_items"]), (1, 1))
                    self.assertEqual(sum(row["event"] == "PLACE" for row in checkpoint["events"]), 1)
                self.assertEqual(run_slot(*args), report)

    def test_4xx_captured_redacted_and_technical_stop_preserved(self):
        class BadResponse(DryTransport):
            def complete(self, _body):
                self.calls += 1
                safe = sanitized_http_error_body(b'{"error":{"message":"synthetic transient error"}}',
                                                 credential_value="fixture-only-token")
                return outcome("PROVIDER_FAILURE", safe, http_status=429, error="HTTP_429")

        task, slot = input_for()
        with TemporaryDirectory() as scratch, pool1_isolation_guard(allow_raw=False):
            root = Path(scratch)
            reqs, fake = RequestLedger(root / "requests", max_sends=1), BadResponse()
            args = (root / "slot", slot, task, digest("fixture"), Gate([]), {"FIXTURE"}, reqs, fake)
            row = run_slot(*args)
            self.assertEqual((row["termination"], row["placed_items"], fake.calls), ("PROVIDER_FAILURE", 0, 1))
            raw = validate_transport(reqs.data["requests"][0]["transport"])
            self.assertTrue(read_sanitized_http_error_body(raw))
            self.assertEqual(run_slot(*args), row)
            self.assertEqual(fake.calls, 1)
