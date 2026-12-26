"""Guard against direct ORJSONResponse or orjson references in repository Python code."""
import io
import os
from pathlib import Path
import tokenize
import unittest

ROOT = Path(__file__).resolve().parents[1]
FORBIDDEN_NAMES = {"ORJSONResponse", "orjson"}
EXCLUDED_DIRS = {
    ".git",
    ".hg",
    ".svn",
    "__pycache__",
    ".venv",
    "venv",
    "env",
    "node_modules",
    "site-packages",
    ".tox",
    ".nox",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "build",
    "dist",
}


def forbidden_references(source):
    """Return (line, name) for Python NAME tokens that reference orjson or ORJSONResponse."""
    hits = []
    for token in tokenize.generate_tokens(io.StringIO(source).readline):
        if token.type == tokenize.NAME and token.string in FORBIDDEN_NAMES:
            hits.append((token.start[0], token.string))
    return hits


def repository_python_files(root):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(name for name in dirnames if name not in EXCLUDED_DIRS)
        for filename in sorted(filenames):
            if filename.endswith(".py"):
                yield Path(dirpath) / filename


class OrjsonGuard(unittest.TestCase):
    def test_repository_python_sources_do_not_reference_orjson(self):
        self_path = Path(__file__).resolve()
        failures = []
        for path in repository_python_files(ROOT):
            if path.resolve() == self_path:
                continue
            source = path.read_text(encoding="utf-8")
            try:
                hits = forbidden_references(source)
            except (tokenize.TokenError, IndentationError) as error:
                failures.append(f"{path.relative_to(ROOT)}: unreadable Python source: {error}")
                continue
            lines = source.splitlines()
            for line, name in hits:
                excerpt = lines[line - 1].strip() if 0 < line <= len(lines) else ""
                failures.append(
                    f"{path.relative_to(ROOT)}:{line}: forbidden {name} in Python code: {excerpt}"
                )
        if failures:
            self.fail(
                "Forbidden ORJSONResponse/orjson reference(s) found in repository Python code:\n"
                + "\n".join(failures)
            )

    def test_guard_recognizes_direct_usage_and_ignores_strings_and_comments(self):
        self.assertEqual(forbidden_references("import orjson\n"), [(1, "orjson")])
        self.assertEqual(
            forbidden_references("from fastapi.responses import ORJSONResponse\n"),
            [(1, "ORJSONResponse")],
        )
        self.assertEqual(
            forbidden_references("value = orjson.dumps({})\n"),
            [(1, "orjson")],
        )
        self.assertEqual(
            forbidden_references(
                '"""Docstring mentions orjson and ORJSONResponse."""\n'
                "# orjson comment\n"
                'name = "orjson ORJSONResponse"\n'
            ),
            [],
        )


if __name__ == "__main__":
    unittest.main()
