#!/usr/bin/env python3
"""
Kimi ACP → MCP Bridge

Runs Kimi Code CLI in ACP (Agent Communication Protocol) mode as a subprocess
and exposes it as an MCP (Model Context Protocol) server on stdio.

Any MCP client (Claude Code, Claude Desktop, etc.) can then call the
``kimi_chat`` tool to send prompts to Kimi and get responses back.

Architecture::

    MCP Client  ← MCP/stdio  →  Bridge  ← ACP/stdio  →  kimi acp
   (Claude Code)   JSON-RPC     (this       JSON-RPC    (Kimi-k2.6)
                                 script)

Environment variables
---------------------
KIMI_BIN
    Path to the ``kimi`` executable.  Default: ``kimi`` (searched on $PATH).
KIMI_WORK_DIR
    Working directory for the Kimi ACP session.  Default: current directory.

Requirements
------------
- Python ≥ 3.11
- ``fastmcp`` and ``acp`` packages (bundled with ``kimi-cli``)
"""

from __future__ import annotations

import asyncio
import os
import sys
from contextlib import asynccontextmanager
from typing import Any

import acp
from acp.client.connection import ClientSideConnection
from fastmcp import FastMCP

# ── Configuration (env vars with sensible defaults) ────────────────────

KIMI_BIN = os.environ.get("KIMI_BIN", "kimi")
WORK_DIR = os.environ.get("KIMI_WORK_DIR", os.getcwd())


# ── ACP Client ─────────────────────────────────────────────────────────


class KimiACPClient:
    """Implements the :class:`acp.Client` protocol so we can talk to kimi acp.

    Collects streaming ``AgentMessageChunk`` texts from Kimi into
    ``response_chunks``.  ``AgentThoughtChunk`` s are dropped (they contain
    the model's chain-of-thought which most callers don't need).
    """

    def __init__(self) -> None:
        self.response_chunks: list[str] = []
        self.think_chunks: list[str] = []

    # -- lifecycle -------------------------------------------------------

    def on_connect(self, conn: acp.Agent) -> None:  # noqa: D401
        self.agent_conn = conn

    # -- permission requests: auto-approve (kimi has default_yolo=true) --

    async def request_permission(
        self,
        options: list[acp.schema.PermissionOption],
        session_id: str,
        tool_call: acp.schema.ToolCallUpdate,
        **kwargs: Any,
    ) -> acp.RequestPermissionResponse:
        option_id = options[0].option_id if options else "approve"
        return acp.RequestPermissionResponse(
            outcome=acp.schema.AllowedOutcome(option_id=option_id)
        )

    # -- session_update: where Kimi streams text/thinking back -----------

    async def session_update(
        self,
        session_id: str,
        update: Any,
        **kwargs: Any,
    ) -> None:
        match update:
            case acp.schema.AgentMessageChunk(
                content=acp.schema.TextContentBlock(text=text)
            ):
                self.response_chunks.append(text)
            case acp.schema.AgentThoughtChunk(
                content=acp.schema.TextContentBlock(text=text)
            ):
                self.think_chunks.append(text)
            case _:
                pass  # tool calls, plan updates, etc.

    # -- remaining Client methods (stubs) --------------------------------

    async def write_text_file(
        self, content: str, path: str, session_id: str, **kwargs: Any
    ) -> acp.WriteTextFileResponse | None:
        return None

    async def read_text_file(
        self,
        path: str,
        session_id: str,
        limit: int | None = None,
        line: int | None = None,
        **kwargs: Any,
    ) -> acp.ReadTextFileResponse:
        return acp.ReadTextFileResponse(content="")

    async def create_terminal(
        self,
        command: str,
        session_id: str,
        args: list[str] | None = None,
        cwd: str | None = None,
        env: list[acp.schema.EnvVariable] | None = None,
        output_byte_limit: int | None = None,
        **kwargs: Any,
    ) -> acp.CreateTerminalResponse:
        return acp.CreateTerminalResponse(terminal_id="stub")

    async def terminal_output(
        self, session_id: str, terminal_id: str, **kwargs: Any
    ) -> acp.TerminalOutputResponse:
        return acp.TerminalOutputResponse(output="")

    async def release_terminal(
        self, session_id: str, terminal_id: str, **kwargs: Any
    ) -> acp.ReleaseTerminalResponse | None:
        return None

    async def wait_for_terminal_exit(
        self, session_id: str, terminal_id: str, **kwargs: Any
    ) -> acp.WaitForTerminalExitResponse:
        return acp.WaitForTerminalExitResponse(exit_code=0)

    async def kill_terminal(
        self, session_id: str, terminal_id: str, **kwargs: Any
    ) -> acp.KillTerminalCommandResponse | None:
        return None

    async def ext_method(
        self, method: str, params: dict[str, Any]
    ) -> dict[str, Any]:
        return {}

    async def ext_notification(
        self, method: str, params: dict[str, Any]
    ) -> None:
        pass


# ── Global bridge state ────────────────────────────────────────────────

_acp_client = KimiACPClient()
_acp_conn: ClientSideConnection | None = None
_acp_session_id: str | None = None


# ── Lifespan: start kimi acp on MCP server start, tear down on stop ────


@asynccontextmanager
async def bridge_lifespan(server: FastMCP) -> Any:  # noqa: ARG001
    """Start ``kimi acp`` subprocess and initialise ACP session."""
    global _acp_conn, _acp_session_id

    env = os.environ.copy()

    async with acp.spawn_stdio_transport(
        KIMI_BIN,
        "acp",
        env=env,
        cwd=WORK_DIR,
        limit=50 * 1024 * 1024,  # 50 MB buffer for multimodal
    ) as (reader, writer, process):
        _acp_conn = ClientSideConnection(
            _acp_client, writer, reader, use_unstable_protocol=True
        )

        # ── ACP Initialize ──────────────────────────────────────────
        init_resp = await _acp_conn.initialize(
            protocol_version=acp.PROTOCOL_VERSION,
            client_capabilities=acp.schema.ClientCapabilities(
                load_session=True,
                mcp_capabilities=acp.schema.McpCapabilities(
                    http=False, sse=False
                ),
            ),
            client_info=acp.schema.Implementation(
                name="kimi-mcp-bridge", version="0.2.0"
            ),
        )
        print(
            f"[kimi-bridge] ACP connected to {init_resp.agent_info.name} "
            f"v{init_resp.agent_info.version}",
            file=sys.stderr,
        )

        # ── Create ACP session ──────────────────────────────────────
        session_resp = await _acp_conn.new_session(cwd=WORK_DIR)
        _acp_session_id = session_resp.session_id
        print(
            f"[kimi-bridge] session: {_acp_session_id}",
            file=sys.stderr,
        )

        try:
            yield
        finally:
            print("[kimi-bridge] shutting down…", file=sys.stderr)
            await _acp_conn.close()
            _acp_conn = None
            _acp_session_id = None


# ── MCP Server ─────────────────────────────────────────────────────────

mcp = FastMCP(
    "kimi-bridge",
    instructions=(
        "Bridge to Kimi Code CLI (Kimi-k2.6) via ACP. "
        "Use kimi_chat to send a prompt to Kimi and get its response."
    ),
    lifespan=bridge_lifespan,
)


@mcp.tool(
    name="kimi_chat",
    description="Send a prompt to Kimi Code CLI and get the response.",
)
async def kimi_chat(prompt: str) -> str:
    """Ask Kimi to handle a task and return its text response.

    Args:
        prompt: Task or question to send to Kimi.

    Returns:
        Kimi's response text, or an error message if the bridge is down.
    """
    global _acp_conn, _acp_session_id

    if _acp_conn is None or _acp_session_id is None:
        return "Error: Kimi ACP bridge is not connected."

    _acp_client.response_chunks.clear()
    _acp_client.think_chunks.clear()

    resp = await _acp_conn.prompt(
        prompt=[acp.schema.TextContentBlock(type="text", text=prompt)],
        session_id=_acp_session_id,
    )

    text = "".join(_acp_client.response_chunks).strip()
    return text or f"[Kimi finished — stop_reason: {resp.stop_reason}]"


def main() -> None:
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
