import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from mygalia.harness import Harness, Verification
from mygalia.models import Usage
from mygalia.routing import RouteDecision
from mygalia.sandbox import CommandResult
from mygalia.workers import Workers


class RecordsWorkflowTests(unittest.TestCase):
    def test_auto_vorace_enterprise_starts_with_base_then_mounts_records_for_repair(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "data.csv").write_text("id,revision\nA,2\nA,10\n")
            requests = []

            def sandbox_run(_root, argv, **kwargs):
                if argv != ["/usr/bin/python3", "-BI", "/worker.py"]:
                    return CommandResult(1, "The selected revision is missing")
                request = json.loads(kwargs["input_text"])
                mounts = {target for _, target in kwargs["mounts"]}
                requests.append((request, mounts))
                return CommandResult(0, 'GAMMA_WORKER_RESULT:{"files":["data.csv"]}')

            sandbox = SimpleNamespace(run=sandbox_run)
            workers = Workers(sandbox, root, root, model="base", repair_model="strong", steps=20, timeout=300)
            frontier = SimpleNamespace(input_bytes=8000, usage=Usage(), call=lambda *_a, **_kw: '{"action":"stop"}')
            harness = Harness(sandbox, frontier, workers, max_calls=4, profile="enterprise", strategy="auto")
            with (patch.object(harness, "_auto_route", return_value=RouteDecision("vorace", "local", "Test route")),
                  patch("mygalia.workers.OllamaBridge") as bridge_type,
                  patch("mygalia.workers.threading.Thread")):
                bridge = bridge_type.return_value.__enter__.return_value
                bridge.usage = Usage()
                bridge.check_calls = 0
                report = harness.run(root, "Apply the latest notices from data.csv.", Verification(("check",)))

        self.assertEqual(report.status, "stopped")
        spider, first, repair = requests
        self.assertNotIn("/mygalia/records_entry.py", spider[1])
        self.assertEqual((first[0]["model"], first[0]["steps"]), ("base", 5))
        self.assertEqual((repair[0]["model"], repair[0]["steps"]), ("strong", 20))
        for request, mounts in (first, repair):
            self.assertIn("/mygalia/records_entry.py", mounts)
            self.assertIn("next_offset", request["task"])
        self.assertEqual(workers.model, "base")
