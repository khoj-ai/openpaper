"""The server admits a callback from the jobs service only with the shared
internal secret, so every request the service makes goes through the one
helper that attaches it."""

import ast
import os
import unittest
from pathlib import Path
from unittest.mock import patch

from src import tasks

SRC = Path(__file__).resolve().parents[1] / "src"
HTTP_CALLS = {"get", "post", "put", "patch", "delete", "head", "request", "Session"}


class CallbackAuthTest(unittest.TestCase):
    def test_a_callback_presents_the_shared_secret(self):
        with patch.dict(os.environ, {"JOBS_INTERNAL_SECRET": "s3cret"}), patch.object(
            tasks.requests, "post"
        ) as post:
            tasks.post_to_server("http://server/api/webhooks/x", json={}, timeout=5)

        self.assertEqual(
            post.call_args.kwargs["headers"], {"Authorization": "Bearer s3cret"}
        )

    def test_no_request_bypasses_the_helper(self):
        bypasses = []
        for path in sorted(SRC.glob("*.py")):
            tree = ast.parse(path.read_text())
            allowed = {
                id(node)
                for fn in ast.walk(tree)
                if isinstance(fn, ast.FunctionDef) and fn.name == "post_to_server"
                for node in ast.walk(fn)
            }
            bypasses += [
                f"{path.name}:{node.lineno}"
                for node in ast.walk(tree)
                if isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "requests"
                and node.func.attr in HTTP_CALLS
                and id(node) not in allowed
            ]
        self.assertEqual(bypasses, [])


if __name__ == "__main__":
    unittest.main()
