"""Claude Agent SDK wrapper for running specialist agents."""

import asyncio
import json
import logging
import re

from claude_agent_sdk import (
    ClaudeAgentOptions,
    ClaudeSDKClient,
    ClaudeSDKError,
    CLINotFoundError,
    ProcessError,
    ResultMessage,
    TextBlock,
    ThinkingBlock,
    ToolResultBlock,
    ToolUseBlock,
)

log = logging.getLogger(__name__)


async def run_agent(
    system_prompt: str,
    user_prompt: str,
    model: str = "sonnet",
    allowed_tools: list[str] | None = None,
    max_turns: int = 30,
    timeout_seconds: int = 120,
    cwd: str | None = None,
    mcp_servers: dict | str | None = None,
) -> dict:
    """Run a Claude agent and return structured results.

    Args:
        system_prompt: System instructions for the agent.
        user_prompt: The user query/task.
        model: Model to use (haiku, sonnet, opus).
        allowed_tools: List of allowed tool names. None = no tools.
        max_turns: Maximum agentic turns.
        timeout_seconds: Timeout for the entire run.
        cwd: Working directory for the agent (for repo access).
        mcp_servers: MCP server config — a dict, a file path string, or None.

    Returns:
        Dict with keys: result (str), tools_used (list), error (str|None).
    """
    tools_used: list[str] = []
    text_parts: list[str] = []
    final_result: str | None = None

    options = ClaudeAgentOptions(
        system_prompt=system_prompt,
        allowed_tools=allowed_tools or [],
        model=model,
        max_turns=max_turns,
        permission_mode="bypassPermissions",
    )
    if cwd:
        options.cwd = cwd
    if mcp_servers:
        options.mcp_servers = mcp_servers

    try:
        async with ClaudeSDKClient(options=options) as client:
            await client.query(user_prompt)

            async with asyncio.timeout(timeout_seconds):
                async for message in client.receive_response():
                    if hasattr(message, "content"):
                        for block in message.content:
                            if isinstance(block, TextBlock) and block.text:
                                text_parts.append(block.text)
                            elif isinstance(block, ToolUseBlock):
                                tools_used.append(block.name)
                                log.debug(f"Tool call: {block.name}")
                            elif isinstance(block, ToolResultBlock):
                                is_error = getattr(block, "is_error", False)
                                if is_error:
                                    log.warning(f"Tool error: {block.content!s:.200}")
                            elif isinstance(block, ThinkingBlock):
                                log.debug(f"Thinking: {block.thinking[:80]}...")

                    # ResultMessage.result contains the complete final text.
                    # Use it as the authoritative response to avoid duplication
                    # with streamed TextBlocks.
                    if isinstance(message, ResultMessage) and message.result:
                        final_result = message.result

    except CLINotFoundError as e:
        log.error(f"Claude CLI not found: {e}")
        return {"result": "", "tools_used": [], "error": f"CLI not found: {e}"}
    except ProcessError as e:
        log.error(f"Claude process error: {e}")
        partial = final_result or _join_text(text_parts)
        return {"result": partial, "tools_used": tools_used, "error": f"Process error: {e}"}
    except ClaudeSDKError as e:
        log.error(f"Claude SDK error: {e}")
        partial = final_result or _join_text(text_parts)
        return {"result": partial, "tools_used": tools_used, "error": f"SDK error: {e}"}
    except asyncio.TimeoutError:
        partial = final_result or _join_text(text_parts)
        if partial:
            log.warning(f"Agent timed out after {timeout_seconds}s but has partial response ({len(partial)} chars)")
            return {"result": partial, "tools_used": tools_used, "error": None}
        log.error(f"Agent timed out after {timeout_seconds}s with no response")
        return {"result": "", "tools_used": tools_used, "error": "timeout"}

    # Prefer ResultMessage.result (complete final text) over streamed TextBlocks
    # to avoid duplication. Fall back to text_parts if no ResultMessage received.
    final_text = final_result if final_result else _join_text(text_parts)
    log.debug(f"Agent response ({len(final_text)} chars): {final_text[:500]}")
    return {"result": final_text, "tools_used": list(set(tools_used)), "error": None}


def _join_text(parts: list[str]) -> str:
    """Join text parts, filtering out None values."""
    return "\n".join(p for p in parts if p)


def extract_json_from_response(text: str) -> dict | None:
    """Extract a JSON object from a Claude response (looks for ```json blocks first)."""
    parsed = _try_parse_json(text)
    if parsed is not None and _validate_findings_schema(parsed):
        return parsed
    if parsed is not None:
        # Parsed but didn't validate — still return it (may be non-findings JSON like dedup)
        return parsed
    return None


def _try_parse_json(text: str) -> dict | None:
    """Try to parse JSON from text, looking for fenced blocks first."""
    # Try fenced code blocks
    matches = re.findall(r"```json\s*\n(.*?)\n```", text, re.DOTALL)
    if matches:
        for match in reversed(matches):
            try:
                return json.loads(match)
            except json.JSONDecodeError:
                continue

    # Try raw JSON object
    brace_match = re.search(r"\{[\s\S]*\}", text)
    if brace_match:
        try:
            return json.loads(brace_match.group())
        except json.JSONDecodeError:
            pass

    return None


def _validate_findings_schema(parsed: dict) -> bool:
    """Validate that parsed JSON has the expected findings structure.

    Returns True if valid or if it's not a findings response (e.g., dedup response).
    Returns False only if it looks like a findings response but is malformed.
    """
    if "findings" not in parsed:
        return True  # Not a findings response — don't reject

    findings = parsed["findings"]
    if not isinstance(findings, list):
        return False

    required_fields = {"category", "file", "title", "body", "confidence"}
    for f in findings:
        if not isinstance(f, dict):
            return False
        if not required_fields.issubset(f.keys()):
            log.warning(f"Finding missing required fields: {required_fields - f.keys()}")
            return False

    return True


async def run_agent_with_repair(
    system_prompt: str,
    user_prompt: str,
    model: str = "sonnet",
    allowed_tools: list[str] | None = None,
    max_turns: int = 30,
    timeout_seconds: int = 120,
    cwd: str | None = None,
    mcp_servers: dict | str | None = None,
) -> dict:
    """Run agent with one retry on malformed JSON output.

    Calls run_agent, then checks if the response contains valid JSON.
    If not, sends a repair prompt and tries once more.
    """
    result = await run_agent(
        system_prompt=system_prompt,
        user_prompt=user_prompt,
        model=model,
        allowed_tools=allowed_tools,
        max_turns=max_turns,
        timeout_seconds=timeout_seconds,
        cwd=cwd,
        mcp_servers=mcp_servers,
    )

    if result["error"]:
        return result

    # Check if we got valid JSON
    parsed = _try_parse_json(result["result"])
    if parsed is not None:
        # Got JSON — validate schema
        if _validate_findings_schema(parsed):
            return result
        log.warning("Agent returned JSON with invalid findings schema, attempting repair")
    else:
        log.warning("Agent returned no valid JSON, attempting repair")

    # Repair attempt: ask the model to fix its output
    repair_prompt = (
        "Your previous response was not valid JSON. Return ONLY a valid JSON object "
        "matching this schema:\n"
        '{"findings": [{"category": "...", "severity": "...", "confidence": N, '
        '"file": "...", "title": "...", "body": "..."}]}\n\n'
        "If you have no findings, return: {\"findings\": []}"
    )

    log.info("Running repair attempt for malformed JSON")
    repair_result = await run_agent(
        system_prompt=system_prompt,
        user_prompt=repair_prompt,
        model=model,
        allowed_tools=[],
        max_turns=1,
        timeout_seconds=30,
    )

    if repair_result["error"]:
        log.warning(f"Repair attempt failed: {repair_result['error']}")
        return result  # Return original result

    repair_parsed = _try_parse_json(repair_result["result"])
    if repair_parsed is not None:
        log.info("Repair attempt succeeded — using repaired JSON")
        return repair_result

    log.warning("Repair attempt also returned invalid JSON — using original response")
    return result
