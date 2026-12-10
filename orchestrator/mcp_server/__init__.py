"""Phase 4D: local MCP (stdio) interface over the existing orchestration services.

Layering (nothing below imports anything above):

    server.py / tools.py / schemas.py   protocol only (needs the isolated ``mcp`` SDK environment)
    service.py                          tool logic: composes the Phase 4A-4C services (stdlib only)
    authorization.py / workspace.py     operator-controlled authorization, path canonicalisation
    store.py / settings.py              MCP-side persistence and configuration
    response_formatter.py               bounding, redaction, untrusted-output framing

Everything except ``server.py``, ``tools.py`` and ``schemas.py`` is standard-library only so the
operator CLI (``mcp-auth``) and most tests run on the harness's own interpreter.
"""

SERVER_NAME = "ai-orchestrator"
SERVER_VERSION = "4e.1"
