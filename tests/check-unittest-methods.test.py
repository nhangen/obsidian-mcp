import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


CHECKER = Path(__file__).with_name("check-unittest-methods.py")


class CheckUnittestMethodsTest(unittest.TestCase):
    def check_suites(self, **sources):
        with tempfile.TemporaryDirectory() as directory:
            paths = []
            for name, source in sources.items():
                path = Path(directory) / f"{name}.test.py"
                path.write_text(source, encoding="utf-8")
                paths.append(path)
            return subprocess.run(
                [sys.executable, str(CHECKER), *paths],
                capture_output=True, text=True, timeout=10,
            )

    def test_rejects_test_definition_after_runner(self):
        result = self.check_suites(
            misplaced="import unittest\n"
            "if __name__ == \"__main__\":\n"
            "    unittest.main()\n"
            "    def test_misplaced(): pass\n",
        )
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("misplaced.test.py:4: test_misplaced", result.stderr)

    def test_reports_early_exit_and_checks_later_suites(self):
        result = self.check_suites(
            exiting="raise SystemExit(0)\n",
            misplaced="def test_misplaced(): pass\n",
        )
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("exiting.test.py: suite exited during inspection", result.stderr)
        self.assertIn("misplaced.test.py:1: test_misplaced", result.stderr)

    def test_rejects_test_in_shadowed_plain_class(self):
        result = self.check_suites(
            shadowed="import unittest\n"
            "class Example:\n"
            "    def test_hidden(self): pass\n"
            "class Example(unittest.TestCase):\n"
            "    def test_visible(self): pass\n",
        )
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("shadowed.test.py:3: test_hidden", result.stderr)
        self.assertNotIn("test_visible", result.stderr)

    def test_rejects_test_in_class_replaced_by_assignment(self):
        result = self.check_suites(
            rebound="import unittest\n"
            "class Example:\n"
            "    def test_hidden(self): pass\n"
            "Example = unittest.TestCase\n",
        )
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("rebound.test.py:3: test_hidden", result.stderr)

    def test_accepts_decorated_test_cases_with_reused_class_name(self):
        result = self.check_suites(
            valid="import unittest\n"
            "def decorate(cls): return cls\n"
            "@decorate\n"
            "class Example(unittest.TestCase):\n"
            "    def test_first(self): pass\n"
            "class Example(Example):\n"
            "    def test_second(self): pass\n",
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_accepts_test_case_in_module_level_conditional(self):
        result = self.check_suites(
            conditional="import unittest\n"
            "if True:\n"
            "    class Example(unittest.TestCase):\n"
            "        def test_visible(self): pass\n",
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_rejects_test_case_in_function_scope(self):
        result = self.check_suites(
            local="import unittest\n"
            "def define():\n"
            "    class Example(unittest.TestCase):\n"
            "        def test_hidden(self): pass\n"
            "define()\n",
        )
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("local.test.py:4: test_hidden", result.stderr)

    def test_accepts_test_method_in_class_level_conditional(self):
        result = self.check_suites(
            conditional="import unittest\n"
            "class Example(unittest.TestCase):\n"
            "    if True:\n"
            "        def test_visible(self): pass\n",
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_rejects_test_method_in_nested_class(self):
        result = self.check_suites(
            nested="import unittest\n"
            "class Example(unittest.TestCase):\n"
            "    class Nested(unittest.TestCase):\n"
            "        def test_hidden(self): pass\n"
            "    def test_visible(self): pass\n",
        )
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("nested.test.py:4: test_hidden", result.stderr)
        self.assertNotIn("test_visible", result.stderr)


if __name__ == "__main__":
    unittest.main()
