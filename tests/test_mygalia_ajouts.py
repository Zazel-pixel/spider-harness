"""Tests des ajouts de Mygalia : style figé, filet central du cocon, règle auto."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from mygalia import cocoon, models
from mygalia.harness import Harness, Verification
from test_workflow_modes import FixtureCheck, FixtureFrontier
from test_mutant_persistence_probe import GUIDANCE, WaitingWorkers


class StyleFige(unittest.TestCase):
    def test_style_appris_rejoue_sans_mutant_et_sans_ecriture(self):
        with TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "depot"
            root.mkdir()
            (root / "app.py").write_text("value = 1\n")
            style = base / "style.json"
            style.write_text(json.dumps({"version": 1, "style": GUIDANCE}))
            before = style.read_bytes()
            workers = WaitingWorkers(repair_on=2)
            frontier = FixtureFrontier([{"action": "mutate", "operation": "clear"}, {"action": "stop"}])
            report = Harness(FixtureCheck(), frontier, workers, max_calls=2, mutant=False,
                             frozen_style=style, cocoon="false").run(root, "Set value to two",
                                                                     Verification(("verify",)))
            self.assertEqual(style.read_bytes(), before)
            self.assertEqual(report.settings.get("style_changes", []), [])
            tarantula = [payload for kind, payload in workers.calls if kind == "tarantula"]
            self.assertTrue(tarantula and GUIDANCE in json.dumps(tarantula[0]))


class CocoonCentral(unittest.TestCase):
    def test_auto_masque_aussi_le_code(self):
        policy = cocoon.resolve_cocoon("auto", "Fix the parser in app.py", ["app.py"])
        self.assertEqual(policy.domain, "code")
        self.assertTrue(policy.mask_frontier)
        self.assertFalse(policy.mask_worker)

    def test_frontier_call_masque_un_appel_oublie(self):
        frontier = models.Frontier("ollama", "qwen3:8b", input_bytes=100000)
        frontier.guard = cocoon.CocoonRedactor()
        sent = []

        def fake(url, payload=None, **_):
            sent.append(json.dumps(payload))
            return {"message": {"content": '{"action": "stop"}'}, "prompt_eval_count": 1, "eval_count": 1}

        with patch("mygalia.models.http_json", side_effect=fake):
            try:
                frontier.call("system", "Écrire à jeanne.martin@example.org au sujet du dossier")
            except Exception:
                pass
        self.assertTrue(sent)
        self.assertNotIn("jeanne.martin@example.org", sent[0])


if __name__ == "__main__":
    unittest.main()
