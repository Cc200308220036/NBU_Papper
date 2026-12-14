"""Zero-HTTP preflight for the 225-send E5c matrix."""
import ast
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from semantic_pallet_planner.jev_select import episode
from semantic_pallet_planner.jev_select.config import generator_config_for
from semantic_pallet_planner.jev_select.contracts import canonical
from semantic_pallet_planner.jev_select.ledger import read
from semantic_pallet_planner.jev_select.tier_e import COMPACT_ANCESTORS, render_wire_request
from semantic_pallet_planner.jev_select.tier_e.guards import pool1_isolation_guard
from semantic_pallet_planner.jev_select.transport import outcome

BASE = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BASE / "scripts/tier_e"))

import e5c_config as config
import e5c_live as live
from e5c_policy import LocalPolicy, wire_request
from e5c_report import first_gate, request_stats


class Interrupted(RuntimeError):
    """Crash point outside the normal public episode error handling."""


class FakeTransport:
    origin = "jev"

    def __init__(self, *, http=200, usage=100):
        self.calls = 0
        self.http = http
        self.usage = usage

    def complete(self, wire):
        self.calls += 1
        if self.http != 200:
            return outcome("PROVIDER_FAILURE", http_status=self.http, network_attempted=True, error=f"HTTP_{self.http}")
        criteria = wire["questions"]["next_action"]["criteria"]
        label = min(criteria)
        answer = {"type": "choice", "choice": label, "probabilities": {key: int(key == label) for key in criteria},
                  "confidence": 1}
        raw = canonical({"model": wire["model"], "answers": {"next_action": answer},
                         "usage": {"input_tokens": self.usage, "output_tokens": 10}}).encode()
        return outcome("OK", raw, http_status=200, network_attempted=True)


class E5cPreflight(unittest.TestCase):
    @classmethod
    def enter(cls, manager):
        cls.addClassCleanup(manager.__exit__, None, None, None)
        return manager.__enter__()

    @classmethod
    def setUpClass(cls):
        cls.guard = cls.enter(pool1_isolation_guard())
        cls.loader = cls.enter(patch("semantic_pallet_planner.jev_select.transport.credential",
                                     side_effect=AssertionError("credential load in preflight")))
        cls.startup_loader = cls.enter(patch.object(live, "credential", side_effect=AssertionError("credential load")))
        cls.accessed = []
        watching = [True]

        def track(event, args):
            if watching[0] and event in {"open", "os.listdir", "os.scandir"} and isinstance(args[0], (str, bytes)):
                path = str(args[0]).lower()
                if any(token in path for token in ("tier_p_12", "pool1", "typesafe_api_key.md")):
                    cls.accessed.append(path)
                    raise AssertionError("protected data or credential capture")

        sys.addaudithook(track)
        cls.addClassCleanup(watching.__setitem__, 0, False)
        with patch.object(config, "decode_authorized_bedbpp_order", wraps=config.decode_authorized_bedbpp_order) as decode:
            cls.tasks, cls.cards, cls.binding = config.prepare(config.REPO)
        cls.decoded = [(call.args[1]["component_id"], call.kwargs["allowed_keys"]) for call in decode.call_args_list]
        cls.task = cls.tasks[config.FIRST]
        cls.cfg = cls.binding["configs"][config.FIRST]
        cls.slot = config.matrix()[0]

    @classmethod
    def tearDownClass(cls):
        if any(cls.guard.values()) or cls.accessed or cls.loader.called or cls.startup_loader.called:
            raise AssertionError("preflight isolation violation")

    def context(self, slot=None):
        slot = self.slot if slot is None else slot

        def hook(phase, event):
            if phase == "decision_ready" and event["route"] == "CHOICE_REQUIRED":
                captured.append(SimpleNamespace(data=event["context"]))
                raise Interrupted

        captured = []
        with self.assertRaises(Interrupted):
            episode.run_episode(self.task, None, self.cfg, job_id=slot["id"], method="jev_no_memory", hook=hook)
        from semantic_pallet_planner.jev_select.contracts import DecisionContext
        return DecisionContext.from_dict(captured[0].data)

    def test_frozen_scope_and_no_direct_monitor_or_historical_script_import(self):
        self.assertEqual(self.decoded, [(cid, {cid}) for cid in config.ORDERS])
        self.assertEqual(len(config.matrix()), 15)
        self.assertEqual(3 * sum(config.ORDERS.values()), config.HARD_CAP)
        self.assertEqual(3 * config.ORDERS[config.FIRST], config.FIRST_CAP)
        self.assertEqual(self.accessed, [])
        for path in sorted(Path(config.__file__).parent.glob("e5c_*.py")):
            src = path.read_text()
            self.assertLessEqual(len(src.splitlines()), 400)
            for node in ast.walk(ast.parse(src)):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    self.assertLessEqual(node.end_lineno - node.lineno + 1, 80, node.name)
                if isinstance(node, (ast.Import, ast.ImportFrom)):
                    names = [alias.name for alias in node.names] + [getattr(node, "module", "") or ""]
                    for name in names:
                        self.assertNotIn("stability", name.split("."))
                        self.assertFalse(name.startswith(("e4", "e5a", "e5b")))

    def test_public_wire_and_reject_future_and_pct_fields(self):
        context = self.context()
        gen = generator_config_for(self.cfg)
        source = self.task["source_group_id"]
        for arm in (config.M0, config.M4):
            wire, audit = wire_request(context, arm, self.cards, gen, source, self.cfg["max_request_bytes"])
            native = context.data["request_body"]
            self.assertEqual(wire, render_wire_request(native, COMPACT_ANCESTORS))
            self.assertEqual(wire["state"]["memories"], [])
            self.assertEqual(audit["text_card_ids"], [])
            self.assertEqual(len(wire["state"]["available_objects"]), 3)
            self.assertNotIn(source, canonical(wire))
            self.assertNotIn("item_04", canonical(wire))
        for forbidden in ("future_items", "stability_monitor"):
            corrupted = context.data
            corrupted["request_body"]["state"][forbidden] = "test sentinel"
            with self.assertRaises(ValueError):
                wire_request(SimpleNamespace(data=corrupted), config.M3, self.cards, gen, source,
                             self.cfg["max_request_bytes"])

    def test_m3_compacts_after_semantic_injection_on_real_pool2_paths(self):
        sizes, activated = {}, {}
        for cid, task in self.tasks.items():
            cfg = self.binding["configs"][cid]
            gen, source = generator_config_for(cfg), task["source_group_id"]
            slot = next(s for s in config.matrix() if s["component"] == cid and s["arm"] == config.M5F)
            sizes[cid], activated[cid] = [], 0

            def hook(phase, event):
                if phase != "decision_ready" or event["route"] != "CHOICE_REQUIRED":
                    return
                ctx = SimpleNamespace(data=event["context"])
                wire, audit = wire_request(ctx, config.M3, self.cards, gen, source, cfg["max_request_bytes"])
                self.assertEqual(audit["format"], "compact_ancestors_v1")
                self.assertEqual(audit["bytes"], len(canonical(wire).encode()))
                self.assertLessEqual(audit["bytes"], cfg["max_request_bytes"])
                self.assertLessEqual(audit["joint_token_estimate"], 32000)
                memories = wire["state"]["memories"]
                self.assertLessEqual(len(memories), 3)
                self.assertEqual(memories, [next(c["semantic_layer"] for c in self.cards if c["card_id"] == i)
                                            for i in audit["text_card_ids"]])
                self.assertTrue(all(all(isinstance(value, str) for value in row.values()) for row in memories))
                sizes[cid].append(audit["joint_token_estimate"])
                activated[cid] += bool(memories)

            selector = LocalPolicy(config.M5F, cfg, self.cards, source, Path("."))
            res = episode.run_episode(task, selector, cfg, job_id=slot["id"], method="jev_no_memory", hook=hook)
            self.assertEqual(res["checkpoint"]["phase"], "TERMINATED")
            self.assertTrue(activated[cid])
        print("M3 synthetic-path compact joint peaks:", {cid: max(values) for cid, values in sizes.items()})

    def test_first_gate_and_ledger_admission_block(self):
        good = {"component": config.FIRST, "termination": "ALL_ITEMS_PLACED", "monitor_complete": True,
                "wire_audited": True, "unknown_sends": 0, "http_status": {"200": 1}, "http_responses": 1,
                "reservations": 1, "usage_count": 1, "joint_token_peak": 32000}
        rows = [good | {"arm": arm} for arm in config.REMOTE]
        self.assertTrue(first_gate(rows))
        for defect in ({"monitor_complete": False}, {"wire_audited": False}, {"unknown_sends": 1},
                       {"joint_token_peak": 32001}, {"http_status": {"500": 1}}, {"usage_count": 0}):
            self.assertFalse(first_gate(rows[:2] + [rows[2] | defect]))
        self.assertFalse(first_gate(rows[:2]))
        with TemporaryDirectory() as temp:
            root = Path(temp)
            ledger = live.BatchLedger(root)
            future = next(s for s in config.matrix() if s["component"] != config.FIRST)
            ctx = self.context(future)
            transport = FakeTransport()
            with self.assertRaisesRegex(ValueError, "FIRST_GATE_BLOCKED"):
                ledger.request(ctx, future["id"], ctx.data["local_binding"]["decision_id"], transport)
            self.assertEqual(transport.calls, 0)
            self.assertEqual(live.saved_requests(ledger), [])

    def test_measured_usage_and_http_error_fail_fast(self):
        cases = [(FakeTransport(usage=31991), "E5C_MEASURED_CONTEXT_EXCEEDED"),
                 (FakeTransport(http=503), "HTTP_503")]
        for transport, expected in cases:
            with self.subTest(expected=expected), TemporaryDirectory() as temp:
                root = Path(temp)
                ledger = live.BatchLedger(root / "ledger")
                stop = live.drive(root, self.tasks, self.cards, self.binding["configs"], ledger, lambda _: transport)
                self.assertEqual(stop, expected)
                self.assertEqual(transport.calls, 1)
                self.assertEqual(len(live.existing_rows(root)), 1)
                self.assertFalse((root / "first_gate.json").exists())

    def test_m4_prior_stays_bare_and_persists_posterior_before_monitor(self):
        slot = next(s for s in config.matrix() if s["arm"] == config.M4)
        with TemporaryDirectory() as temp:
            root, transport = Path(temp), FakeTransport()
            ledger = live.BatchLedger(root / "ledger")

            def hook(phase, checkpoint):
                if phase == "after_monitored_checkpoint":
                    event = checkpoint["pending_event"]
                    did = event["decision_id"]
                    posterior = read(root / "posterior" / f"{did}.json")
                    wire = read(root / "wire" / f"{did}.json")
                    self.assertEqual(wire["wire"]["state"]["memories"], [])
                    self.assertEqual(posterior["public_binding"], wire["audit"]["public_binding"])
                    self.assertEqual(posterior["selected"], event["selection"]["selected_display_id"])
                    self.assertEqual(event["monitor"]["result"]["version"], "pct_stability_result_v2")
                    raise Interrupted

            with self.assertRaises(Interrupted):
                live.run_slot(root, slot, self.task, self.cfg, self.cards, ledger, transport, hook=hook)
            self.assertEqual(transport.calls, 1)

    def test_response_and_sending_checkpoints_never_resend_same_decision(self):
        for phase in ("RESPONSE_SAVED", "SENDING"):
            with self.subTest(phase=phase), TemporaryDirectory() as temp:
                root, transport = Path(temp), FakeTransport()
                slot_root = root / self.slot["id"]

                def crash(state, _row):
                    if state == phase:
                        raise Interrupted

                interrupted = live.BatchLedger(root / "ledger", hook=crash)
                with self.assertRaises(Interrupted):
                    live.run_slot(slot_root, self.slot, self.task, self.cfg, self.cards, interrupted, transport)

                def after_first_monitor(event, _):
                    if event == "after_monitored_checkpoint":
                        raise Interrupted

                resumed = live.BatchLedger(root / "ledger")
                if phase == "SENDING":
                    row = live.run_slot(slot_root, self.slot, self.task, self.cfg, self.cards, resumed, transport)
                    self.assertEqual(row["termination"], "UNKNOWN_IN_FLIGHT")
                else:
                    with self.assertRaises(Interrupted):
                        live.run_slot(slot_root, self.slot, self.task, self.cfg, self.cards, resumed, transport,
                                      hook=after_first_monitor)
                    self.assertEqual(read(slot_root / "checkpoint.json")["phase"], "MONITORED")
                self.assertEqual(transport.calls, int(phase == "RESPONSE_SAVED"))
                self.assertEqual(len(live.saved_requests(resumed)), 1)

    def test_budget_enforced_before_second_send_at_first_and_overall_caps(self):
        for hard_cap, first_cap, expected in ((1, 54, "request_budget_exhausted"), (225, 1, "E5C_FIRST_BUDGET_EXHAUSTED")):
            with self.subTest(expected=expected), TemporaryDirectory() as temp:
                root, transport = Path(temp), FakeTransport()
                ledger = live.BatchLedger(root / "ledger", hard_cap=hard_cap, first_cap=first_cap)
                stop = live.drive(root, self.tasks, self.cards, self.binding["configs"], ledger, lambda _: transport)
                self.assertEqual(stop, expected)
                self.assertEqual(transport.calls, 1)
                self.assertEqual(request_stats(live.saved_requests(ledger))["reservations"], 1)


if __name__ == "__main__":
    unittest.main()
