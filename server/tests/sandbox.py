"""A stand-in for the E2B sandbox that runs the code it is given.

The sandbox service is the external boundary; the code sent into it is the
application's own harness or a script the test supplies as the model's. So the
fake keeps E2B's interface and result types and executes the code for real: in
a fresh Python process, with the sandbox's home directory mapped to a temporary
one. What comes back is what the real code printed, wrote and raised.
"""

import contextlib
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Iterator, Optional
from unittest.mock import patch

import e2b
from app.llm.model_config import ModelEntry, ModelType
from app.llm.operations import operations
from app.llm.provider import LLMResponse
from e2b_code_interpreter.models import Execution, ExecutionError, Logs

HOME = "/home/user"

# Runs the code as a script and hands back an uncaught exception the way the
# sandbox reports one: its name, its message and its traceback.
_DRIVER = """
import json, sys, traceback
code, error_path = sys.argv[1], sys.argv[2]
try:
    exec(compile(open(code).read(), "<sandbox>", "exec"), {"__name__": "__main__"})
except BaseException as error:
    with open(error_path, "w") as handle:
        json.dump(
            {
                "name": type(error).__name__,
                "value": str(error),
                "traceback": traceback.format_exc(),
            },
            handle,
        )
"""


class _Files:
    def __init__(self, root: Path):
        self._root = root

    def _local(self, path: str) -> Path:
        return self._root / Path(path).relative_to(HOME)

    def write(self, path: str, data: str) -> None:
        self._local(path).write_text(data)

    def read(self, path: str) -> str:
        return self._local(path).read_text()

    def exists(self, path: str) -> bool:
        return self._local(path).exists()

    def remove(self, path: str) -> None:
        self._local(path).unlink()


class LocalSandbox:
    """One sandbox: a directory, and a process per run."""

    def __init__(self) -> None:
        self._root = Path(tempfile.mkdtemp(prefix="sandbox-"))
        self.files = _Files(self._root)
        self.ran: list[str] = []
        self.killed = False

    def run_code(self, code: str, timeout: Optional[float] = None) -> Execution:
        self.ran.append(code)
        script = self._root / ".run.py"
        error = self._root / ".error.json"
        script.write_text(code.replace(HOME, str(self._root)))
        error.unlink(missing_ok=True)
        try:
            completed = subprocess.run(
                [sys.executable, "-I", "-c", _DRIVER, str(script), str(error)],
                capture_output=True,
                text=True,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            raise e2b.TimeoutException(f"execution timed out after {timeout}s")
        return Execution(
            logs=Logs(
                stdout=[completed.stdout] if completed.stdout else [],
                stderr=[completed.stderr] if completed.stderr else [],
            ),
            error=(
                ExecutionError(**json.loads(error.read_text()))
                if error.exists()
                else None
            ),
        )

    def kill(self) -> None:
        self.killed = True
        shutil.rmtree(self._root, ignore_errors=True)


@contextlib.contextmanager
def local_sandbox(
    unreachable: Optional[Exception] = None,
) -> Iterator[list[LocalSandbox]]:
    """Have the application's sandboxes run locally, and yield those started.

    With `unreachable`, starting one raises it instead, as E2B does when it
    cannot be reached or refuses the request.
    """
    started: list[LocalSandbox] = []

    def create(**_options: object) -> LocalSandbox:
        if unreachable:
            raise unreachable
        started.append(LocalSandbox())
        return started[-1]

    with patch("e2b_code_interpreter.Sandbox.create", create):
        try:
            yield started
        finally:
            for sandbox in started:
                if not sandbox.killed:
                    sandbox.kill()


class ScriptWriter:
    """The model asked to write a script for the sandbox: answers with the
    given scripts in turn, and keeps what each request said."""

    def __init__(self, *scripts: str):
        self.scripts = list(scripts)
        self.asked: list[str] = []

    def generate_content(self, model, contents, **_options) -> LLMResponse:
        self.asked.append("\n".join(part.text for part in contents))
        script = self.scripts.pop(0)
        return LLMResponse(
            text=f"```python\n{script}\n```", model=model, provider="gemini"
        )


@contextlib.contextmanager
def script_writer(*scripts: str) -> Iterator[ScriptWriter]:
    """Have the application's model provider be one that writes these scripts."""
    writer = ScriptWriter(*scripts)
    models = {tier: [ModelEntry("gemini", "m")] for tier in ModelType}
    with (
        patch.object(operations, "models", models),
        patch.object(operations, "_providers", {"gemini": writer}),
        patch("app.llm.base.track_event"),
    ):
        yield writer
