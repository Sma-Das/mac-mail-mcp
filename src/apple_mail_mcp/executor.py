"""osascript runners (sync + async). MailCore is prepended to scripts."""

from __future__ import annotations

import asyncio
import contextlib
import json
import subprocess
from typing import Any

from .jxa import MAIL_CORE_JS

_OSASCRIPT = ("osascript", "-l", "JavaScript", "-e")


class JXAError(Exception):
    """A JXA script failed or returned non-JSON."""

    def __init__(self, message: str, stderr: str = ""):
        super().__init__(message)
        self.stderr = stderr


def _with_core(script_body: str) -> str:
    return f"{MAIL_CORE_JS}\n\n{script_body}"


def _parse(output: str) -> Any:
    try:
        return json.loads(output)
    except json.JSONDecodeError as e:
        preview = output[:500] + "..." if len(output) > 500 else output
        raise JXAError(
            f"Failed to parse JXA output as JSON: {e}\nOutput: {preview}",
            stderr=output,
        ) from e


def run_jxa(script: str, timeout: int = 120) -> str:
    result = subprocess.run(
        [*_OSASCRIPT, script], capture_output=True, text=True, timeout=timeout
    )
    if result.returncode != 0:
        raise JXAError(f"JXA script failed: {result.stderr}", result.stderr)
    return result.stdout.strip()


async def run_jxa_async(script: str, timeout: int = 120) -> str:
    process = await asyncio.create_subprocess_exec(
        *_OSASCRIPT,
        script,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout)
    except BaseException:  # timeout or cancellation: leave no orphan
        with contextlib.suppress(ProcessLookupError):  # just exited
            process.kill()
        await process.wait()
        raise
    if process.returncode != 0:
        text = stderr.decode("utf-8", errors="replace")
        raise JXAError(f"JXA script failed: {text}", text)
    return stdout.decode("utf-8", errors="replace").strip()


def execute_with_core(script_body: str, timeout: int = 120) -> Any:
    """Script must end in ``JSON.stringify(...)``."""
    return _parse(run_jxa(_with_core(script_body), timeout))


async def execute_with_core_async(script_body: str, timeout: int = 120) -> Any:
    """Script must end in ``JSON.stringify(...)``."""
    return _parse(await run_jxa_async(_with_core(script_body), timeout))
