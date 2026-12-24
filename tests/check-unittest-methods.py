import argparse
import ast
from collections import Counter
from pathlib import Path
import runpy
import sys
import unittest


def misplaced_methods(path):
    tree = ast.parse(path.read_bytes(), filename=str(path))
    namespace = runpy.run_path(str(path))
    classes = [node for node in tree.body if isinstance(node, ast.ClassDef)]
    class_counts = Counter(node.name for node in classes)
    test_case_members = set()
    ambiguous_members = {}
    for node in classes:
        if class_counts[node.name] > 1:
            ambiguous_members.update((member, node.name) for member in node.body)
            continue
        cls = namespace.get(node.name)
        if isinstance(cls, type) and issubclass(cls, unittest.TestCase):
            test_case_members.update(node.body)

    for node in ast.walk(tree):
        if (isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                and node.name.startswith("test_") and node not in test_case_members):
            class_name = ambiguous_members.get(node)
            if class_name is not None:
                yield node, f"cannot be verified with repeated class name {class_name}"
            else:
                yield node, "must be a method of a TestCase"


def main():
    parser = argparse.ArgumentParser(description="Check unittest method placement")
    parser.add_argument("suites", type=Path, nargs="+")
    args = parser.parse_args()
    failed = False
    for path in args.suites:
        try:
            for method, reason in misplaced_methods(path):
                print(f"{path}:{method.lineno}: {method.name} {reason}",
                      file=sys.stderr)
                failed = True
        except SystemExit:
            print(f"{path}: suite exited during inspection", file=sys.stderr)
            failed = True
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
