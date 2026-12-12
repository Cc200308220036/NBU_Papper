"""Zero-network tests of compact wire views and HTTP error evidence."""
from copy import deepcopy
from http.client import HTTPMessage
from io import BytesIO
from pathlib import Path
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from semantic_pallet_planner.jev_select import packaging_tier_e_e3n_compact_request_audit as audit

REPO = Path(__file__).resolve().parents[3]


def example_body():
    load = {"object_id": "B001", "increment_top_load_kg": 2.000000001, "remaining_top_load_kg": 1.2349,
            "before_top_load_kg": 1.23456789, "after_top_load_kg": 3.234567891, "max_top_load_kg": 4.469467891}
    candidate = {"pick_object": "B002", "pose": {"x_mm": 10.123456789, "yaw_deg": 90}, "load_changes": [load],
                 "features": {"support_fractions": [{"object_id": "B001", "fraction": .8123456789}],
                              "geometry_score": .123456789}}
    return {"state": {"memories": [], "available_objects": [{"mass_kg": 2.3456789}]},
            "questions": {"next_action": {"type": "choice", "criteria": {"C03": candidate, "C01": candidate}}}}


class EncodingTests(unittest.TestCase):
    def test_optional_mode_retains_action_order_and_native_numbers(self):
        body = example_body()
        frozen = deepcopy(body)
        self.assertIs(audit.view.request_view(body), body)
        for mode in audit.view.MODES:
            result = audit.view.request_view(body, mode)
            criteria = result["questions"]["next_action"]["criteria"]
            self.assertEqual(list(criteria), ["C03", "C01"])
            self.assertEqual(criteria["C03"]["pose"], body["questions"]["next_action"]["criteria"]["C03"]["pose"])
            self.assertEqual(criteria["C03"]["features"]["geometry_score"], .12346)
        self.assertEqual(body, frozen)

    def test_ancestor_or_summary_limits_conservative(self):
        body = example_body()
        def loads(mode):
            return audit.view.request_view(body, mode)["questions"]["next_action"]["criteria"]["C03"]["load_changes"]
        self.assertEqual(loads(audit.view.ANCESTORS), [{"object_id": "B001", "inc_kg": 2.001, "rem_kg": 1.234}])
        self.assertEqual(loads(audit.view.SUMMARY), {"affected_ancestors": 1, "max_increment_kg": 2.001,
                                                     "min_remaining_top_load_kg": 1.234, "tightest_ancestor_id": "B001"})
        candidate = body["questions"]["next_action"]["criteria"]["C03"]
        candidate["load_changes"] = []
        self.assertIsNone(loads(audit.view.SUMMARY)["min_remaining_top_load_kg"])


class ErrorTests(unittest.TestCase):
    def test_opt_in_provider_errors_and_no_retry(self):
        with audit.step.offline() as guard:
            records = audit.verify_error_capture()
        self.assertEqual(guard, {"credential_reads": 0, "network_attempts": 0})
        self.assertEqual(records["400"]["http_error_body"]["provider_code"], "context_length_exceeded")
        self.assertEqual(records["400"]["http_error_body"]["input_tokens"], 41000)
        self.assertEqual(records["429"]["http_error_body"]["provider_code"], "rate_limit_exceeded")
        self.assertTrue(records["429"]["http_error_body"]["truncated"])
        self.assertEqual(records["503"]["http_error_body"]["provider_code"], "service_unavailable")

    def test_default_does_not_retain_provider_body(self):
        with audit.step.offline():
            cfg = audit.packaging_remote.load_remote_config(data_identity="0" * 64, task_digest="0" * 64)
            raw = BytesIO(b'{"error":{"code":"context_length_exceeded"}}')
            error = HTTPError("https://example.invalid", 400, "synthetic", HTTPMessage(), raw)
            with patch.object(audit.transport, "credential", return_value="only-fake"), patch.object(
                audit.transport.urllib.request, "build_opener",
            ) as opener:
                opener.return_value.open.side_effect = error
                result = audit.transport.JevTransport(cfg).complete(
                    {"model": audit.probe.DEFAULT_MODEL, "state": {}, "questions": {}},
                )
            self.assertEqual(audit.transport.validate_transport(result), b"")
            self.assertNotIn("http_error_body", audit.probe.parse_choice_transport_outcome(
                result, criteria_labels=[], display_mapping={},
            ))

    def test_marker_in_untrusted_body_cannot_bypass_allowlist(self):
        raw = b'{"version":"jev_http_error_body_v1","truncated":false,"provider_code":null,"category":"RATE_LIMIT","message":"unsafe"}'
        self.assertIsNone(audit.transport.read_sanitized_http_error_body(raw))


class ArchiveTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not all((REPO / rel).is_file() for rel in (audit.pool.POOL2, audit.holdout.RAW,
                                                     audit.closed.LIVE / "config.json")):
            raise unittest.SkipTest("Frozen E3h/E3m archives unavailable")
        original_open = Path.open

        def guarded_open(path, *args, **kwargs):
            if path.name.startswith(("pool1", "typesafe_api_key")):
                raise AssertionError("Sealed pool or credentials opened")
            return original_open(path, *args, **kwargs)

        with audit.step.offline() as guard, patch.object(Path, "open", guarded_open):
            components, dev, _, library, gate = audit.source_inputs(REPO)
            cls.rows = audit.archive_audit(REPO, components, library, gate)
            first = dev["orders"][0]
            with patch.object(Path, "open", side_effect=AssertionError("Forbidden corpus open")):
                with unittest.TestCase().assertRaisesRegex(audit.probe.TierEProbeError, "ORDER_NOT_ON"):
                    audit.pool_order(REPO / audit.holdout.RAW, first, set())
            order = audit.pool_order(REPO / audit.holdout.RAW, first, {first["component_id"]})
            cls.order_digest = audit.digest(order)
            cls.expected_digest = first["representative_order_digest"]
        cls.guard = dict(guard)

    def test_equal_local_gate_and_projection_on_archived_inputs(self):
        self.assertEqual(self.guard, {"credential_reads": 0, "network_attempts": 0})
        self.assertEqual(self.order_digest, self.expected_digest)
        self.assertEqual(len(self.rows), 19)
        self.assertTrue(all(row["gate_and_projection_exact_context_match"] for row in self.rows))
        fail = next(row for row in self.rows if row["decision"] == audit.FAILURE)
        self.assertEqual(fail["by_mode"]["native"]["request"], 67456)
        self.assertEqual(fail["probability_source"], "not_available")
        self.assertLess(fail["by_mode"][audit.view.SUMMARY]["request"], fail["by_mode"][audit.view.ANCESTORS]["request"])


if __name__ == "__main__":
    unittest.main()
