import importlib.util
import json
from pathlib import Path
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("baseline_runner", ROOT / "scripts/evaluate/run_agent_baseline.py")
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)


class BaselineRunnerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.cases = [{"id": "A", "selector": "tests/unit/test_demo.py::test_x", "min_tests": 2},
                      {"id": "B", "selector": "tests/unit/test_demo.py::test_y"}]

    def tearDown(self):
        self.tmp.cleanup()

    def test_pass_and_missing(self):
        path = self.root / "junit.xml"
        path.write_text('<testsuites><testsuite><testcase classname="tests.unit.test_demo" name="test_x[1]" time="1"/><testcase classname="tests.unit.test_demo" name="test_x[2]" time="2"/></testsuite></testsuites>')
        a, b = runner.summarize(self.cases, path)
        self.assertEqual((a["status"], a["test_seconds"], b["status"]), ("passed", 3, "not_run"))

    def test_failed_and_skipped(self):
        path = self.root / "junit.xml"
        path.write_text('<testsuite><testcase classname="tests.unit.test_demo" name="test_x[1]"><failure/></testcase><testcase classname="tests.unit.test_demo" name="test_y"><skipped/></testcase></testsuite>')
        self.assertEqual([r["status"] for r in runner.summarize(self.cases, path)], ["failed", "skipped"])

    def test_partial_parametrization_not_passed(self):
        path = self.root / "junit.xml"
        path.write_text('<testsuite><testcase classname="tests.unit.test_demo" name="test_x[1]"/></testsuite>')
        self.assertEqual(runner.summarize(self.cases, path)[0]["status"], "not_run")

    def test_duplicate_and_non_unit_selector_rejected(self):
        path = self.root / "cases.json"
        for cases in (self.cases + self.cases, [{"id": "X", "selector": "tests/integration/test_live.py::test_x"}]):
            path.write_text(json.dumps({"schema_version": 1, "cases": cases}))
            with self.assertRaises(ValueError):
                runner.load_cases(path)


if __name__ == "__main__":
    unittest.main()
