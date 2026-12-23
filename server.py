"""ollama-mcp shell: registers the tools defined in logic.py and hot-reloads logic.py
whenever it changes on disk, so fixes apply without rebuilding the image or
restarting Claude. (Adding a tool or changing a tool's parameters still needs a
Claude restart, because tool signatures are read once at startup.)
"""
import functools
import importlib
import logging
import os
import sys

SRC = os.environ.get("SRC_DIR", "/app/src")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # state.py
sys.path.insert(0, SRC)  # logic.py (optionally mounted from the repo folder)

import logic  # noqa: E402
from mcp.server.fastmcp import FastMCP  # noqa: E402

logging.basicConfig(stream=sys.stderr, level=logging.INFO, format="[ollama-mcp] %(message)s")
log = logging.getLogger("ollama-mcp")

_stamp = None


def _file_stamp():
    st = os.stat(logic.__file__)
    return (st.st_mtime_ns, st.st_size)


def maybe_reload() -> str:
    """Reload logic.py if it changed. Returns an error message if the new code is broken
    (the previous code keeps running in that case)."""
    global _stamp
    try:
        stamp = _file_stamp()
        if stamp == _stamp:
            return ""
        with open(logic.__file__, encoding="utf-8") as fh:
            compile(fh.read(), logic.__file__, "exec")  # syntax check before touching the module
        importlib.reload(logic)
        _stamp = stamp
        log.info("reloaded logic.py (v%s)", getattr(logic, "VERSION", "?"))
        return ""
    except Exception as e:  # keep serving with the old code
        _stamp = stamp if "stamp" in locals() else _stamp
        log.error("logic.py reload failed: %s", e)
        return f"{type(e).__name__}: {e}"


_stamp = _file_stamp()
mcp = FastMCP("ollama", instructions=logic.claude_instructions())


def register(name: str):
    original = getattr(logic, name)

    @functools.wraps(original)
    async def tool(*args, **kwargs):
        err = maybe_reload()
        result = await getattr(logic, name)(*args, **kwargs)
        if err:
            result = f"[WARNING: logic.py has an error, previous code was used: {err}]\n{result}"
        return result

    mcp.tool()(tool)


for _name in logic.TOOLS:
    register(_name)

if __name__ == "__main__":
    log.info("v%s starting; src=%s", logic.VERSION, SRC)
    mcp.run()
