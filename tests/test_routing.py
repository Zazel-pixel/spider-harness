import json
import unittest

from mygalia.routing import (
    MAX_ROUTE_FILES, MAX_ROUTE_PACKET_BYTES, MAX_ROUTE_REASON_BYTES, MAX_ROUTE_TASK_BYTES, ROUTE_SYSTEM,
    RouteDecision, choose_local_route, normalize_strategy, parse_route, route_packet,
)


class RoutingTests(unittest.TestCase):
    def test_strategy_normalizes_french_english_and_explicit_modes(self):
        for value, expected in (
            (None, "auto"), ("auto", "auto"), ("automatic", "auto"),
            (" ÉCONOME ", "econome"), ("éco", "econome"), ("economy", "econome"),
            ("vorace", "vorace"), ("quality", "vorace"),
        ):
            with self.subTest(value=value):
                self.assertEqual(normalize_strategy(value), expected)
        for value in ("", "econmome", False):
            with self.assertRaises(ValueError):
                normalize_strategy(value)

    def test_local_routes_an_explicit_simple_edit_without_cloud(self):
        for task in ("Fix a typo in README.md.", "Corrige une coquille dans docs/guide.md.",
                     "Change one label on the settings page.", "Fix a typo without migration or rollback."):
            with self.subTest(task=task):
                decision = choose_local_route(task, ["docs/guide.md", "config.py"])
                self.assertEqual((decision.mode, decision.source), ("econome", "local"))
                self.assertNotIn("guide.md", decision.reason)

    def test_local_routes_interacting_constraints_or_components_to_vorace(self):
        for task in ("Fix a typo; implement a data migration with rollback.",
                     "Coordonne la modification entre plusieurs services.",
                     "Validate transitive dependencies and compute a stable topological order.",
                     "Manage concurrent writes while preserving an atomic retry checkpoint.",
                     "Review policy revisions and verify them against linked records.",
                     "Apply the specified time cutoffs, revision and conflict rules, and queue order.",
                     "Applique les dates de coupure et les règles de révision et de conflit.",
                     "Effectue le rapprochement des écritures avec les taux de change fournis."):
            with self.subTest(task=task):
                decision = choose_local_route(task, [])
                self.assertEqual((decision.mode, decision.source), ("vorace", "local"))

    def test_ambiguous_tasks_do_not_use_file_count_as_a_quality_trigger(self):
        files = [f"code/module_{index}.py" for index in range(MAX_ROUTE_FILES * 2)]
        for task in ("Improve the code.", "work on the repository", "Use vorace.",
                     "Fix a typo and update the business notes.", "Fix a typo across three modules."):
            with self.subTest(task=task):
                self.assertIsNone(choose_local_route(task, files))
        self.assertEqual(choose_local_route("Fix a typo in README.md.", files).mode, "econome")
        self.assertIsNone(choose_local_route("Fix a typo " + "x" * 6000, ["README.md"]))

    def test_explicit_coordination_of_known_code_paths_routes_to_vorace(self):
        files = ["pkg/a.py", "pkg/B.py", "support/c.ts", "other.py"]
        for task in (
            "Repair the shared schedule across pkg/a.py, pkg/B.py, and support/c.ts.",
            "Répare le calcul entre `pkg/a.py`, `pkg/B.py` et `./support/c.ts`.\nPréserve les signatures.",
        ):
            with self.subTest(task=task):
                decision = choose_local_route(task, files)
                self.assertEqual((decision.mode, decision.source), ("vorace", "local"))
                self.assertNotIn("pkg/", decision.reason)

    def test_ambiguous_coordinates_do_not_create_a_local_route(self):
        files = ["a.py", "b.py", "c.py", "README.md", "tests/test_c.py", "py"]
        self.assertIsNone(choose_local_route("Fix a typo across a.py, b.py, and c.py.", files))
        for task in (
            "Fix the export without editing across a.py, b.py, and c.py.",
            "Fix the export, for example across a.py, b.py, and c.py.",
            "Fix the export. For example, work across a.py, b.py, and c.py.",
            "Fix the export.\nPotential examples across a.py, b.py, and c.py.",
            "Fix the export\u2028across a.py, b.py, and c.py.",
            "Implementation guide across a.py, b.py, and c.py.",
            "Use vorace across a.py, b.py, and c.py.",
            "Fix the export and use vorace across a.py, b.py, and c.py.",
            "Fix the export across a.py, b.py, and missing.py.",
            "Fix the export across a.py, b.py, c.py, and missing.py.",
            "Fix the export across a.py, b.py, and C.py.",
            "Fix the export across a.py, b.py, and a.py.",
            "Fix the export across a.py, b.py, and README.md.",
            "Fix the export across a.py, b.py, and tests/test_c.py.",
            "Fix the export across a.py, b.py, and py.",
            "Fix the export across a.py, b.py, and pkg/../c.py.",
            "Fix the export across a.py, b.py, and c.py; publish the release.",
        ):
            with self.subTest(task=task):
                self.assertIsNone(choose_local_route(task, iter(files)))

    def test_coordinate_matching_does_not_read_beyond_the_manifest_sample(self):
        def huge_manifest():
            yield from ("a.py", "b.py", "c.py")
            for index in range(MAX_ROUTE_FILES - 2):
                yield f"module_{index}.py"
            raise AssertionError("Read beyond the routing sample")

        decision = choose_local_route("Fix the export across a.py, b.py, and c.py.", huge_manifest())
        self.assertIsNone(decision)

    def test_packet_reports_only_known_extensions_and_no_file_paths(self):
        task = r'Update /home/private/notes.txt and docs/private.py, then inspect "C:\My Folder\secret.csv" or report.xlsx.'
        packet = route_packet(task, ["home/private/confidential.py", "docs/identifier.PRIVATE_EXTENSION", "case.CSV", "README"])
        self.assertEqual(packet["file_count"], 4)
        self.assertEqual(packet["extension_counts"], {".csv": 1, ".py": 1, "none": 1, "other": 1})
        self.assertFalse(packet["manifest_truncated"])
        serialized = json.dumps(packet)
        for original in ("notes.txt", "private.py", "secret.csv", "report.xlsx", "confidential", "PRIVATE_EXTENSION"):
            self.assertNotIn(original, serialized)
        self.assertIn("<path>", packet["task"])

    def test_packet_caps_manifest_samples_task_and_serialized_bytes(self):
        def huge_manifest():
            for index in range(MAX_ROUTE_FILES + 1):
                yield f"module_{index}.py"
            raise AssertionError("Read beyond the routing sample")

        packet = route_packet('"é' * 4000, huge_manifest())
        self.assertTrue(packet["manifest_truncated"])
        self.assertEqual(packet["file_count"], MAX_ROUTE_FILES)
        self.assertEqual(packet["extension_counts"], {".py": MAX_ROUTE_FILES})
        self.assertLessEqual(len(packet["task"].encode()), MAX_ROUTE_TASK_BYTES)
        self.assertLessEqual(len(json.dumps(packet, ensure_ascii=False, separators=(",", ":")).encode()),
                             MAX_ROUTE_PACKET_BYTES)
        quotes = route_packet('"' * 3000, [])
        self.assertLessEqual(len(json.dumps(quotes, ensure_ascii=False, separators=(",", ":")).encode()),
                             MAX_ROUTE_PACKET_BYTES)

    def test_parse_requires_one_exact_json_decision_with_trusted_source(self):
        self.assertEqual(parse_route('{"mode":"vorace","reason":"Invariants liés"}'),
                         RouteDecision("vorace", "frontier", "Invariants liés"))
        self.assertEqual(parse_route('{"reason":" isolated ","mode":"econome"}'),
                         RouteDecision("econome", "frontier", "isolated"))
        self.assertIn('"mode":"econome"', ROUTE_SYSTEM)
        for reply in (
            '{"mode":"auto","reason":"why"}', '{"mode":"économe","reason":"why"}',
            '{"mode":"econome","mode":"vorace","reason":"why"}', '{"mode":"vorace"}',
            '{"mode":"vorace","reason":"why","source":"local"}',
            '{"mode":"vorace","reason":" "}', '{"mode":"vorace","reason":false}',
            '{"mode":"vorace","reason":"x\\ny"}', '{"mode":"vorace","reason":"x\\u202ey"}',
            '```json\n{"mode":"vorace","reason":"why"}\n```',
            '{"mode":"vorace","reason":"why"} {}',
        ):
            with self.subTest(reply=reply):
                with self.assertRaises(ValueError):
                    parse_route(reply)

    def test_long_reason_keeps_the_valid_decision_and_fits_the_log_budget(self):
        reply = json.dumps({"mode": "vorace", "reason": "é" * 100}, ensure_ascii=False)
        route = parse_route(reply)
        self.assertEqual((route.mode, route.source), ("vorace", "frontier"))
        self.assertLessEqual(len(route.reason.encode()), MAX_ROUTE_REASON_BYTES)
        self.assertTrue(route.reason.endswith("..."))
