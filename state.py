"""State that must survive hot reloads of logic.py (kept outside the reloadable code)."""
import asyncio

JOBS: dict = {}
_slots: asyncio.Semaphore | None = None
_size: int | None = None


def slots(n: int) -> asyncio.Semaphore:
    """Shared limit on concurrent Ollama calls."""
    global _slots, _size
    if _slots is None or _size != n:
        _slots, _size = asyncio.Semaphore(n), n
    return _slots
