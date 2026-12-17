"""One official Pi Agent per run, using a private, handle-only provider bridge."""
import asyncio
import json
import shutil
from collections import deque
from collections.abc import Awaitable, Callable, Sequence
from contextlib import suppress
from pathlib import Path
from uuid import uuid4

from app.services.agent.delivery import Delivery

# The image installs Pi outside /app, which is bind-mounted in development.
_LOCAL = Path(__file__).resolve().parents[3] / 'pi-agent'
ROOT = Path('/opt/openqms-pi') if Path('/app/pi-agent') == _LOCAL else _LOCAL


class PiUnavailable(RuntimeError):
    def __init__(self):
        super().__init__('Pi Agent unavailable')


async def run_agent(
    tools: Sequence[str],
    infer: Callable[[int], Awaitable[list[dict] | Delivery]],
    execute: Callable[[dict], Awaitable[bool]],
    *,
    max_turns: int,
    timeout: float,
) -> Delivery:
    """Only Pi requests turns and dispatches tools. True means still waiting.

    Every adapter must return an explicit Delivery on its final turn. It
    stays in Python and is released only after Pi confirms a clean stop.
    Call handles are single-use, ordered and scoped to this invocation. Neither
    user text nor model arguments, results, provider IDs or secrets cross stdio.
    """
    node = shutil.which('node')
    if not node or timeout <= 0:
        raise PiUnavailable()
    try:
        async with asyncio.timeout(timeout):
            process = await asyncio.create_subprocess_exec(
                node, '--permission', f'--allow-fs-read={ROOT}', '--max-old-space-size=96',
                str(ROOT / 'agent.mjs'), cwd=ROOT, env={}, limit=4096,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            try:
                return await _serve(process, tools, infer, execute, max_turns)
            finally:
                if process.returncode is None:
                    with suppress(ProcessLookupError):
                        process.kill()
                await process.wait()
    except PermissionError:
        # PermissionError is an OSError subclass, but is a terminal policy decision.
        raise
    except (OSError, json.JSONDecodeError, UnicodeError) as exc:
        raise PiUnavailable() from exc


async def _serve(process, tools, infer, execute, max_turns):
    async def send(payload):
        process.stdin.write(json.dumps(payload).encode() + b'\n')
        await process.stdin.drain()

    if await process.stdout.readline() != b'{"event":"ready"}\n':
        raise PiUnavailable()
    await send({'tools': tools})
    pending = deque()
    turns = 0
    delivery = None
    while True:
        event = json.loads(await process.stdout.readline())
        if event == {'event': 'done'} and delivery is not None:
            process.stdin.close()
            if await process.wait() != 0:
                raise PiUnavailable()
            return delivery
        if delivery is not None:
            raise PiUnavailable()
        if event == {'event': 'infer'} and not pending and turns < max_turns:
            step = await infer(turns)
            turns += 1
            if isinstance(step, Delivery):
                if not step.valid:
                    raise PiUnavailable()
                delivery = step
                await send({'calls': []})
                continue
            if not isinstance(step, list) or not step:
                raise PiUnavailable()
            calls = step
            for call in calls:
                if call['name'] not in tools:
                    raise PiUnavailable()
                pending.append(({'id': uuid4().hex, 'name': call['name']}, call))
            await send({'calls': [handle for handle, _ in pending]})
        elif pending and event == {'event': 'tool', **pending[0][0]}:
            waiting = await execute(pending[0][1])
            if not waiting:
                pending.popleft()
            await send({'waiting': waiting})
        else:
            raise PiUnavailable()
