import argparse
import ast
import builtins
from pathlib import Path
import runpy
import sys
import unittest
from unittest.mock import patch


def test_case_definitions(path):
    definitions = set()
    build_class = builtins.__build_class__

    def record_class(body, name, *bases, **kwargs):
        cls = build_class(body, name, *bases, **kwargs)
        code = body.__code__
        if (code.co_filename == str(path) and isinstance(cls, type)
                and issubclass(cls, unittest.TestCase)):
            definitions.add((name, code.co_firstlineno))
        return cls

    with patch.object(builtins, "__build_class__", record_class):
        runpy.run_path(str(path))
    return definitions


def module_classes(node):
    for child in ast.iter_child_nodes(node):
        if isinstance(child, ast.ClassDef):
            yield child
        elif not isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
            yield from module_classes(child)


def misplaced_methods(path):
    tree = ast.parse(path.read_bytes(), filename=str(path))
    definitions = test_case_definitions(path)
    test_case_members = set()
    for node in module_classes(tree):
        first_line = node.decorator_list[0].lineno if node.decorator_list else node.lineno
        if (node.name, first_line) in definitions:
            test_case_members.update(node.body)

    for node in ast.walk(tree):
        if (isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                and node.name.startswith("test_") and node not in test_case_members):
            yield node


def main():
    parser = argparse.ArgumentParser(description="Check unittest method placement")
    parser.add_argument("suites", type=Path, nargs="+")
    args = parser.parse_args()
    failed = False
    for path in args.suites:
        try:
            for method in misplaced_methods(path):
                print(f"{path}:{method.lineno}: {method.name} must be a method of a TestCase",
                      file=sys.stderr)
                failed = True
        except SystemExit:
            print(f"{path}: suite exited during inspection", file=sys.stderr)
            failed = True
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
