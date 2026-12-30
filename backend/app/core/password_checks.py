"""Bounded password verification, including unknown subjects."""
import asyncio
import secrets
from collections.abc import Awaitable, Callable
from threading import BoundedSemaphore

from app.core.security import hash_password

# Generate once with the same cost as a newly provisioned account. Neither
# a missing subject nor a checker that accepts the dummy can establish access.
_DUMMY_HASH = hash_password(secrets.token_urlsafe(32))
_LOGIN_SLOTS = BoundedSemaphore(4)
PLUGIN_SLOTS = BoundedSemaphore(2)


class VerificationBusy(Exception):
    """No available CPU budget. Do not queue more password checks."""


async def check_password(
    password: str,
    stored: str | None | Callable[[], Awaitable[str | None]],
    verify: Callable[[str, str], bool],
    *, slots: BoundedSemaphore = _LOGIN_SLOTS,
) -> bool:
    if not slots.acquire(blocking=False):
        raise VerificationBusy

    def check():
        try:
            # bcrypt truncates long inputs on some versions and rejects them
            # on others. An invalid input still incurs one normal check.
            usable = isinstance(password, str) and len(password.encode("utf-8")) <= 72
            valid = verify(password if usable else "", stored or _DUMMY_HASH)
            return bool(usable and stored and valid)
        except (ValueError, TypeError, UnicodeError):
            return False

    try:
        # A lazy loader can reserve shared state only after local admission.
        # Rejections and cancellations before dispatch also release this slot.
        if callable(stored):
            stored = await stored()
        work = asyncio.get_running_loop().run_in_executor(None, check)
    except BaseException:
        slots.release()
        raise
    # A cancelled HTTP request must not free a slot still occupied by bcrypt.
    work.add_done_callback(lambda _: slots.release())
    return await asyncio.shield(work)
