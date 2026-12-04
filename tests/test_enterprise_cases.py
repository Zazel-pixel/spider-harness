from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from mygalia.bancs.enterprise_cases import ENTERPRISE_CASES


class EnterpriseCaseTests(unittest.TestCase):
    def test_enterprise_cases_reject_placeholders_and_changed_inputs(self):
        slugs = [case.slug for case in ENTERPRISE_CASES]
        self.assertEqual(len(slugs), len(set(slugs)))
        for case in ENTERPRISE_CASES:
            with self.subTest(case=case.slug), TemporaryDirectory() as directory:
                root = Path(directory).resolve()
                inputs = []
                for name, content in case.sources().items():
                    target = root / name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(content if isinstance(content, bytes) else content.encode("utf-8"))
                    if name.startswith("in/"):
                        inputs.append(target)
                self.assertGreaterEqual(len(inputs), 2)
                adapted = case.check.replace('root = Path("/work")', f"root = Path({str(root)!r})", 1)
                verify = compile(adapted, case.slug, "exec")
                with self.assertRaises(AssertionError) as rejected:
                    exec(verify, {})
                self.assertNotIn("Input ", str(rejected.exception))
                inputs[0].write_bytes(inputs[0].read_bytes() + b"\n")
                with self.assertRaisesRegex(AssertionError, r"Input changed: in/"):
                    exec(verify, {})
