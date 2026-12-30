# ==============================================================================
# Creator: Anshul Vashist
# Email: vashistanshul.7@gmail.com
# LinkedIn: https://www.linkedin.com/in/av-0001/
# ==============================================================================
"""
HoudiniMind — MCP Bridge v2

Bridge that exposes all HoudiniMind tools to
MCP-compatible clients (Gemini CLI, Claude Desktop, Cursor, VS Code).

Architecture:
  [MCP Client] --(stdio/SSE)--> [This Bridge] --(TCP)--> [Houdini MCP Server]

Transports:
  - stdio (default): For Gemini CLI, Claude Desktop, Cursor
  - sse / streamable-http: For web-based clients

Works with version 1.x and 2.x of the `mcp` SDK.

HOUDINIMIND_MCP_MODE=compact exposes find_tools / call_tool / run_tool_script in
place of one MCP tool per Houdini tool. Clients that load every tool definition into
the prompt then start with a handful of schemas instead of about 150.
"""

import asyncio
import inspect
import json
import logging
import os
import socket
import sys
import threading
import traceback
from typing import Annotated, Any

# Ensure all logs go to stderr to avoid corrupting JSON-RPC stdout stream
logging.basicConfig(
    level=logging.INFO,
    stream=sys.stderr,
    format="%(asctime)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger("mcp_bridge")

try:
    from mcp.types import ToolAnnotations
    from pydantic import Field

    try:
        from mcp.server.fastmcp import FastMCP as _McpServer

        _SDK_V1 = True
    except ImportError:  # mcp 2.x renamed the class
        from mcp.server.mcpserver import MCPServer as _McpServer

        _SDK_V1 = False
except ImportError:
    logger.error("The MCP SDK is not installed. Run: pip install mcp")
    sys.exit(1)

DEFAULT_HOUDINI_HOST = "127.0.0.1"
DEFAULT_HOUDINI_PORT = 9876


def _env_int(name: str, default: int) -> int:
    value = os.environ.get(name, "").strip()
    if not value:
        return default
    try:
        return int(value)
    except ValueError:
        logger.warning("Ignoring invalid integer for %s: %r", name, value)
        return default


# Configuration
HOUDINI_HOST = os.environ.get("HOUDINI_HOST") or os.environ.get(
    "HOUDINIMIND_MCP_HOST", DEFAULT_HOUDINI_HOST
)
HOUDINI_PORT = _env_int("HOUDINI_PORT", _env_int("HOUDINIMIND_MCP_PORT", DEFAULT_HOUDINI_PORT))
HOUDINIMIND_MCP_TOKEN = os.environ.get("HOUDINIMIND_MCP_TOKEN", "").strip()
MCP_TRANSPORT = os.environ.get("MCP_TRANSPORT", "stdio")  # stdio | sse | streamable-http
MCP_SSE_HOST = os.environ.get("MCP_SSE_HOST", "127.0.0.1")
MCP_SSE_PORT = _env_int("MCP_SSE_PORT", 8765)
MCP_MODE = os.environ.get("HOUDINIMIND_MCP_MODE", "full").strip().lower()  # full | compact

# Make the package importable when this file is run directly
SRC_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if SRC_ROOT not in sys.path:
    sys.path.append(SRC_ROOT)
DATA_DIR = os.path.join(os.path.dirname(SRC_ROOT), "data")

try:
    from houdinimind.agent.request_modes import READ_ONLY_TOOLS
    from houdinimind.agent.skill_library import SkillLibrary
    from houdinimind.agent.tool_script import ToolScriptError, ToolScriptRunner
    from houdinimind.agent.tools import TOOL_SAFETY_TIERS, TOOL_SCHEMAS
    from houdinimind.rag.bm25 import BM25
except ImportError as exc:
    logger.error(
        "Could not import the houdinimind package (%s). Set PYTHONPATH to its src folder.", exc
    )
    sys.exit(1)

# Load system prompt for context resource
SYSTEM_PROMPT_PATH = os.path.join(DATA_DIR, "system_prompt_base.txt")


# ══════════════════════════════════════════════════════════════════════
#  FastMCP Server Setup
# ══════════════════════════════════════════════════════════════════════

mcp = _McpServer(
    "HoudiniMind",
    instructions=(
        "AI agent bridge for SideFX Houdini. "
        "Provides 100+ tools for scene inspection, node creation, "
        "simulation setup, material management, USD/Solaris operations, "
        "and more. Prefer run_tool_script when a step needs several calls. "
        "Whether an effect looks right is the artist's call: say what to open and ask."
    ),
)


# ══════════════════════════════════════════════════════════════════════
#  TCP Communication with Houdini
# ══════════════════════════════════════════════════════════════════════


def call_houdini(method: str, params: dict, timeout: float = 30.0) -> dict:
    """Send a request to the Houdini TCP server and return the result."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            s.connect((HOUDINI_HOST, HOUDINI_PORT))
            request = {"method": method, "params": params}
            if HOUDINIMIND_MCP_TOKEN:
                request["auth"] = HOUDINIMIND_MCP_TOKEN
            payload = json.dumps(request)
            s.sendall(payload.encode("utf-8"))

            # Receive response (up to 10MB for large geometry data)
            chunks = []
            while True:
                chunk = s.recv(65536)
                if not chunk:
                    break
                chunks.append(chunk)

            response_data = b"".join(chunks).decode("utf-8")
            if not response_data:
                return {"status": "error", "message": "No response from Houdini."}
            response = json.loads(response_data)
            if isinstance(response, dict) and "jsonrpc" in response:
                if "error" in response:
                    error = response.get("error") or {}
                    return {
                        "status": "error",
                        "message": error.get("message", "Houdini returned a JSON-RPC error."),
                        "error": error,
                    }
                result = response.get("result")
                return result if isinstance(result, dict) else {"status": "ok", "result": result}
            return response
    except ConnectionRefusedError:
        return {
            "status": "error",
            "message": (
                f"Connection refused at {HOUDINI_HOST}:{HOUDINI_PORT}. "
                "Is the MCP server running in Houdini? "
                "(Use 'Houdini Agent > Toggle MCP Server')"
            ),
        }
    except TimeoutError:
        return {
            "status": "error",
            "message": f"Timeout ({timeout}s) waiting for Houdini response.",
        }
    except Exception as e:
        return {"status": "error", "message": f"Bridge error: {e!s}"}


# One request at a time: Houdini runs tools on its main thread anyway, and the order of
# a client's scene edits must be kept.
_houdini_lock = threading.Lock()


def _tool_timeout(tool_name: str) -> float:
    if any(kw in tool_name for kw in ("render", "bake", "cache", "cook", "sim")):
        return 120.0
    return 30.0


def call_tool_structured(tool_name: str, args: dict) -> dict:
    """Run one Houdini tool and return its own {'status', 'message', 'data'} dict."""
    # An omitted optional argument reaches us as None; the tool's own default must apply.
    params = {k: v for k, v in args.items() if v is not None}
    with _houdini_lock:
        response = call_houdini(tool_name, params, timeout=_tool_timeout(tool_name))
    structured = response.get("structuredContent")
    if isinstance(structured, dict):
        return structured
    if "content" in response:  # a Houdini session still running an older server
        text = "\n".join(str(c.get("text", "")) for c in response["content"])
        return {"status": "error" if response.get("isError") else "ok", "message": text}
    return response


def check_houdini_connection() -> bool:
    """Quick ping to check if Houdini is reachable."""
    result = call_houdini("ping", {}, timeout=15.0)
    return result.get("status") == "ok"


# ══════════════════════════════════════════════════════════════════════
#  MCP Resources (context for the LLM)
# ══════════════════════════════════════════════════════════════════════


@mcp.resource("houdini://scene/summary")
def get_scene_context() -> str:
    """Current Houdini scene summary — nodes, connections, and status."""
    result = call_tool_structured("get_scene_summary", {})
    if result.get("status") == "error":
        return f"Scene unavailable: {result.get('message', 'unknown error')}"
    return json.dumps(result, indent=2, default=str)


@mcp.resource("houdini://agent/system-prompt")
def get_system_prompt() -> str:
    """The HoudiniMind agent system prompt with execution rules."""
    try:
        if os.path.exists(SYSTEM_PROMPT_PATH):
            with open(SYSTEM_PROMPT_PATH, encoding="utf-8") as f:
                return f.read()
    except Exception:
        pass
    return "HoudiniMind system prompt not found."


# ══════════════════════════════════════════════════════════════════════
#  Built-in Tools
# ══════════════════════════════════════════════════════════════════════


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True), structured_output=False)
def houdini_ping() -> str:
    """Check if Houdini is running and the MCP server is active."""
    result = call_houdini("ping", {}, timeout=15.0)
    if result.get("status") == "ok":
        return "✅ Houdini is connected and ready."
    return f"❌ Houdini is not reachable: {result.get('message', 'unknown')}"


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True), structured_output=False)
def houdini_tool_list() -> str:
    """List all available Houdini tools with their descriptions."""
    tools = []
    for schema in TOOL_SCHEMAS:
        func = schema.get("function", {})
        name = func.get("name", "")
        desc = func.get("description", "")
        if name:
            tools.append(f"• {name}: {desc[:80]}")
    return f"Available tools ({len(tools)}):\n" + "\n".join(tools)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True), structured_output=False)
def houdini_skill(name: str = "") -> str:
    """Load a tested Houdini procedure by name. Leave name empty to list what is available."""
    library = SkillLibrary(DATA_DIR)
    if not name:
        return "\n".join(f"- {s.name}: {s.description}" for s in library.all()) or "No skills."
    skill = library.get(name)
    if skill is None:
        return f"No skill named '{name}'. Available: {', '.join(s.name for s in library.all())}"
    return skill.body


@mcp.tool(
    description=(
        "Run a short Python-syntax script that calls Houdini tools, for loops, repeated parts or "
        "reading many nodes. Every tool is a function returning {'status','message','data'}; only "
        "what you print() comes back. A failed call stops the script; attempt('tool_name', arg=...) "
        "returns the failure instead. No imports, no hou. Example:\n"
        "for i in range(4):\n"
        "    create_node(parent_path='/obj/geo1', node_type='box', name=f'leg{i}')\n"
        "print('4 legs created')"
    ),
    annotations=ToolAnnotations(readOnlyHint=False),
    structured_output=False,
)
async def run_tool_script(code: str) -> str:
    return await asyncio.to_thread(_run_script, code)


def _run_script(code: str) -> str:
    params = {
        s["function"]["name"]: list(s["function"]["parameters"].get("properties", {}))
        for s in TOOL_SCHEMAS
    }
    runner = ToolScriptRunner(call_tool_structured, params)
    error, value = "", None
    try:
        value = runner.run(code)["result"]
    except ToolScriptError as exc:
        error = str(exc)
    failed = [c for c in runner.calls if c["status"] == "error"]
    report: dict[str, Any] = {
        "status": "error" if error else "ok",
        "tool_calls": len(runner.calls),
        "output": runner.output[:6000],
    }
    if value is not None:
        report["result"] = value
    if failed:
        report["failed_calls"] = failed[:5]
    if error:
        report["message"] = (
            f"Script stopped at {error}. Earlier calls are still applied; continue from there "
            "instead of re-running them."
        )
    return json.dumps(report, default=str)


# ══════════════════════════════════════════════════════════════════════
#  Dynamic Tool Registration
# ══════════════════════════════════════════════════════════════════════

# Map JSON schema types to Python type annotations
_TYPE_MAP = {
    "string": str,
    "integer": int,
    "number": float,
    "boolean": bool,
    "array": list,
    "object": dict,
}


def tool_annotations(name: str) -> ToolAnnotations:
    """Hints a client uses to decide which calls need the user's approval."""
    if name in READ_ONLY_TOOLS:
        return ToolAnnotations(readOnlyHint=True)
    destructive = TOOL_SAFETY_TIERS.get(name, "safe") in {"confirm", "dangerous"}
    return ToolAnnotations(readOnlyHint=False, destructiveHint=destructive)


def _parameter(name: str, info: dict, required: bool) -> inspect.Parameter:
    kind = _TYPE_MAP.get(info.get("type"), Any)
    if not required and info.get("default") is None and kind is not Any:
        kind = kind | None
    extra = {k: info[k] for k in ("enum", "items") if k in info}
    field = Field(description=info.get("description"), json_schema_extra=extra or None)
    return inspect.Parameter(
        name,
        inspect.Parameter.KEYWORD_ONLY,
        default=inspect.Parameter.empty if required else info.get("default"),
        annotation=Annotated[kind, field],
    )


def _make_tool(tool_name: str, properties: dict, required: set[str]):
    async def tool_wrapper(**kwargs):
        result = await asyncio.to_thread(call_tool_structured, tool_name, kwargs)
        return json.dumps(result, default=str)

    tool_wrapper.__signature__ = inspect.Signature(
        [_parameter(p, info, p in required) for p, info in properties.items()],
        return_annotation=str,
    )
    return tool_wrapper


def register_tools() -> int:
    """Register every entry of TOOL_SCHEMAS as its own MCP tool."""
    registered = set()
    for schema in TOOL_SCHEMAS:
        func_info = schema.get("function", {})
        name = func_info.get("name")
        if not name or name in registered:
            continue
        spec = func_info.get("parameters", {})
        try:
            wrapper = _make_tool(name, spec.get("properties", {}), set(spec.get("required", [])))
            mcp.tool(
                name=name,
                description=func_info.get("description", f"Houdini tool: {name}"),
                annotations=tool_annotations(name),
                structured_output=False,
            )(wrapper)
            registered.add(name)
        except Exception as e:
            logger.error(f"Failed to register tool {name}: {e}")

    logger.info(f"Registered {len(registered)} Houdini tools from TOOL_SCHEMAS.")
    return len(registered)


def register_compact_tools() -> None:
    """Register search-then-call access to the tool library instead of every tool."""
    by_name = {s["function"]["name"]: s["function"] for s in TOOL_SCHEMAS}
    names = list(by_name)
    index = BM25()
    index.index(
        [f"{n.replace('_', ' ')} {n.replace('_', ' ')} {by_name[n]['description']}" for n in names]
    )

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True), structured_output=False)
    def find_tools(query: str) -> str:
        """Search the Houdini tool library. Returns names, descriptions and argument schemas to
        use with call_tool or run_tool_script."""
        hits = [names[i] for i, _score in index.top_k(query, k=6, min_score=0.1)]
        if query.strip() in by_name:
            hits = [query.strip(), *(h for h in hits if h != query.strip())]
        return json.dumps(
            [
                {
                    "name": n,
                    "description": by_name[n]["description"],
                    "read_only": n in READ_ONLY_TOOLS,
                    "parameters": by_name[n].get("parameters", {}),
                }
                for n in hits
            ]
        )

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=False), structured_output=False)
    async def call_tool(name: str, arguments: dict | None = None) -> str:
        """Call one Houdini tool found with find_tools."""
        if name not in by_name:
            return json.dumps(
                {"status": "error", "message": f"Unknown tool '{name}'. Use find_tools first."}
            )
        result = await asyncio.to_thread(call_tool_structured, name, arguments or {})
        return json.dumps(result, default=str)


def run_server(transport: str) -> None:
    if transport == "stdio":
        mcp.run(transport="stdio")
        return
    if transport not in {"sse", "streamable-http"}:
        raise ValueError(f"Unknown MCP_TRANSPORT '{transport}'")
    if _SDK_V1:
        mcp.settings.host, mcp.settings.port = MCP_SSE_HOST, MCP_SSE_PORT
        mcp.run(transport=transport)
    else:
        mcp.run(transport=transport, host=MCP_SSE_HOST, port=MCP_SSE_PORT)


# ══════════════════════════════════════════════════════════════════════
#  Entry Point
# ══════════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    try:
        if MCP_MODE == "compact":
            register_compact_tools()
        else:
            register_tools()
        logger.info(f"Starting MCP Bridge ({MCP_TRANSPORT}, {MCP_MODE})...")
        run_server(MCP_TRANSPORT.lower())
    except KeyboardInterrupt:
        logger.info("MCP Bridge stopped.")
    except Exception as e:
        logger.error(f"MCP Bridge failed: {e}\n{traceback.format_exc()}")
        sys.exit(1)
