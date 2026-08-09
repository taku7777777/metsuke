"""Keep tests independent from the operator's installed metsuke settings."""

import os
import re
from pathlib import Path


for name in tuple(os.environ):
    if name.startswith("METSUKE_"):
        os.environ.pop(name)
os.environ["METSUKE_CONFIG"] = str(Path(__file__).with_name(".nonexistent-config.env"))
os.environ["METSUKE_CODEX_ENABLED"] = "0"


# Server-owned state/trace-job pages carry no scripts or inline handlers.
_SCRIPT_OPEN = re.compile(rb"<script[^>]*>", re.IGNORECASE)
# A real inline handler always has a literal quote after ``=``; html.escape() turns
# an attacker-supplied ``"`` into ``&quot;``, so escaped data such as
# ``onerror=alert(1)`` cannot match this and only genuine handlers do.
_INLINE_HANDLER = re.compile(rb'\son\w+="', re.IGNORECASE)
def assert_csp_safe(body, *, context: str = "") -> None:
    """Assert server-owned markup carries no scripts or inline handlers."""

    if isinstance(body, str):
        body = body.encode()
    where = f" ({context})" if context else ""
    scripts = _SCRIPT_OPEN.findall(body)
    assert scripts == [], f"unexpected <script> tags{where}: {scripts!r}"
    handler = _INLINE_HANDLER.search(body)
    assert handler is None, f"inline event handler{where}: {handler.group()!r}"
