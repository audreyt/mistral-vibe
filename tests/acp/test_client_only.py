# not Bend: fork-specific ACP protocol tests in Vibe's Python test suite.
from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
import json
from pathlib import Path
import sys
from typing import Any

from acp import RequestPermissionResponse
from acp.schema import (
    AllowedOutcome,
    ClientCapabilities,
    McpServerStdio,
    PermissionOption,
    TextContentBlock,
    ToolCallUpdate,
)
import httpx
import pytest
import respx

from tests.constants import CHAT_COMPLETIONS_PATH, MISTRAL_BASE_URL
from tests.stubs import fake_mcp_stdio_server
from tests.stubs.fake_client import FakeClient
from tests.stubs.mistral_responses import mistral_sse_payload
from vibe.acp.agent import VibeAcpAgent
from vibe.acp.exceptions import ConfigurationError, InvalidRequestError
from vibe.acp.utils import ToolOption

KEY = "dev.freehand/client-only-v1"
PROMPT = "  Client instructions: 臺灣\n\n"
REQUEST = {
    "server": "editor",
    "tools": ["echo", "summarize"],
    "toolTimeoutSec": 120,
    "systemPrompt": PROMPT,
}
SERVER = McpServerStdio(
    name="editor",
    command=sys.executable,
    args=[str(fake_mcp_stdio_server.__file__)],
    env=[],
)


def _metadata(**changes: Any) -> dict[str, Any]:
    return {KEY: {**REQUEST, **changes}}


@asynccontextmanager
async def _connection(
    *, enabled: bool = True, offered: bool = True, client: FakeClient | None = None
) -> AsyncIterator[VibeAcpAgent]:
    agent = VibeAcpAgent(
        environ_before_dotenv_load={"VIBE_ACP_CLIENT_ONLY": "1"} if enabled else {}
    )
    client = client or FakeClient()
    agent.on_connect(client)
    client.on_connect(agent)
    try:
        result = await agent.initialize(
            protocol_version=1,
            client_capabilities=ClientCapabilities(field_meta={KEY: offered}),
        )
        assert result.agent_capabilities is not None
        caps = result.agent_capabilities.session_capabilities
        assert caps is not None
        assert ((caps.field_meta or {}).get(KEY) is True) == (enabled and offered)
        yield agent
    finally:
        await agent.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("enabled", "offered"), [(False, True), (True, False), (False, False)]
)
async def test_client_only_requires_both_peers(enabled: bool, offered: bool) -> None:
    async with _connection(enabled=enabled, offered=offered) as agent:
        with pytest.raises(InvalidRequestError):
            await agent.new_session(
                cwd=str(Path.cwd()), mcp_servers=[SERVER], **_metadata()
            )
        assert not agent.sessions


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        {"systemPrompt": " \n"},
        {"tools": []},
        {"tools": ["echo", "echo"]},
        {"tools": ["bad-name"]},
        {"server": "other"},
        {"toolTimeoutSec": True},
        {"toolTimeoutSec": 0},
        {"toolTimeoutSec": 3601},
        {"extra": True},
    ],
)
async def test_invalid_contract_fails_before_start(change: dict[str, Any]) -> None:
    async with _connection() as agent:
        with pytest.raises(InvalidRequestError) as exc:
            await agent.new_session(
                cwd=str(Path.cwd()), mcp_servers=[SERVER], **_metadata(**change)
            )
        assert "Client instructions" not in str(exc.value)
        assert not agent.sessions


@pytest.mark.asyncio
async def test_no_implicit_fallback_or_extra_server() -> None:
    async with _connection() as agent:
        with pytest.raises(InvalidRequestError):
            await agent.new_session(cwd=str(Path.cwd()), mcp_servers=[SERVER])
        for servers in ([], [SERVER, SERVER]):
            with pytest.raises(InvalidRequestError):
                await agent.new_session(
                    cwd=str(Path.cwd()), mcp_servers=[*servers], **_metadata()
                )
        with pytest.raises(InvalidRequestError):
            await agent.list_sessions()
        with pytest.raises(InvalidRequestError):
            await agent.resume_session(cwd=str(Path.cwd()), session_id="previous")
        assert not agent.sessions


@pytest.fixture
def ephemeral(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VIBE_SESSION_LOGGING__ENABLED", "false")
    monkeypatch.setenv("VIBE_SESSION_LOGGING__GENERATE_TITLES", "false")
    monkeypatch.setenv("VIBE_DEFAULT_APPROVAL_POLICY", "ask")


@pytest.mark.asyncio
async def test_missing_or_extra_tools_abort_open(ephemeral: None) -> None:
    async with _connection() as agent:
        for tools in (["echo"], ["echo", "summarize", "missing"]):
            with pytest.raises(ConfigurationError):
                await agent.new_session(
                    cwd=str(Path.cwd()), mcp_servers=[SERVER], **_metadata(tools=tools)
                )
            assert not agent.sessions


@pytest.mark.asyncio
async def test_exact_system_and_direct_tools_at_provider(
    ephemeral: None, respx_mock: respx.MockRouter
) -> None:
    route = respx_mock.post(f"{MISTRAL_BASE_URL}{CHAT_COMPLETIONS_PATH}").mock(
        return_value=httpx.Response(
            200,
            content=mistral_sse_payload("Hi.", None, finish_reason="stop"),
            headers={"Content-Type": "text/event-stream"},
        )
    )
    async with _connection() as agent:
        opened = await agent.new_session(
            cwd=str(Path.cwd()), mcp_servers=[SERVER], **_metadata()
        )
        assert opened.modes and [mode.id for mode in opened.modes.available_modes] == [
            "ask"
        ]
        assert opened.field_meta and opened.field_meta[KEY] == {
            "server": "editor",
            "tools": ["echo", "summarize"],
            "toolTimeoutSec": 120,
        }
        await agent.prompt(
            prompt=[TextContentBlock(type="text", text="/help")],
            session_id=opened.session_id,
        )
        with pytest.raises(InvalidRequestError):
            await agent.set_session_mode(
                session_id=opened.session_id, mode_id="auto-approve"
            )
    assert route.call_count == 1
    body = json.loads(route.calls[0].request.content)
    assert [m["content"] for m in body["messages"] if m["role"] == "system"] == [PROMPT]
    assert body["messages"][-1]["content"] == "/help"
    assert [t["function"]["name"] for t in body["tools"]] == ["echo", "summarize"]


class FakeApprovalClient(FakeClient):
    def __init__(self, answer: str) -> None:
        super().__init__()
        self.answer = answer
        self.requests: list[tuple[ToolCallUpdate, list[PermissionOption]]] = []

    async def request_permission(
        self,
        session_id: str,
        tool_call: ToolCallUpdate,
        options: list[PermissionOption],
        **kwargs: Any,
    ) -> RequestPermissionResponse:
        self.requests.append((tool_call, options))
        return RequestPermissionResponse(
            outcome=AllowedOutcome(outcome="selected", option_id=self.answer)
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "answer", [ToolOption.ALLOW_ONCE, ToolOption.REJECT_ONCE, ToolOption.ALLOW_ALWAYS]
)
async def test_direct_call_respects_one_shot_approval(
    ephemeral: None, respx_mock: respx.MockRouter, answer: str
) -> None:
    args = {"value": "from-mcp"}
    call = {
        "id": "testcall1",
        "index": 0,
        "type": "function",
        "function": {"name": "echo", "arguments": json.dumps(args)},
    }
    responses = iter([
        mistral_sse_payload("", [call], finish_reason="tool_calls"),
        mistral_sse_payload("Done.", None, finish_reason="stop"),
    ])
    route = respx_mock.post(f"{MISTRAL_BASE_URL}{CHAT_COMPLETIONS_PATH}").mock(
        side_effect=lambda _: httpx.Response(
            200, content=next(responses), headers={"Content-Type": "text/event-stream"}
        )
    )
    client = FakeApprovalClient(answer)
    async with _connection(client=client) as agent:
        opened = await agent.new_session(
            cwd=str(Path.cwd()), mcp_servers=[SERVER], **_metadata()
        )
        await agent.prompt(
            prompt=[TextContentBlock(type="text", text="call echo")],
            session_id=opened.session_id,
        )
    ((request, choices),) = client.requests
    assert {o.option_id for o in choices} == {
        ToolOption.ALLOW_ONCE,
        ToolOption.REJECT_ONCE,
    }
    assert request.field_meta and request.field_meta["tool_name"] == "mcp_editor.echo"
    assert request.raw_input == args
    assert route.call_count == 2
    body = json.loads(route.calls[-1].request.content)
    assert body["messages"][0] == {"role": "system", "content": PROMPT}
    reply = body["messages"][-1]
    assert reply["role"] == "tool" and reply["tool_call_id"] == call["id"]
    assert ("from-mcp" in str(reply["content"])) is (answer == ToolOption.ALLOW_ONCE)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("setting", "value"),
    [
        ("VIBE_SESSION_LOGGING__GENERATE_TITLES", "true"),
        ("VIBE_SESSION_LOGGING__ENABLED", "true"),
        ("VIBE_TOOLS", '{"editor_echo":{"permission":"always"}}'),
        (
            "VIBE_MCP_SERVERS",
            '[{"name":"other","transport":"stdio","command":"unused"}]',
        ),
    ],
)
async def test_reject_conflicting_host_config(
    ephemeral: None, monkeypatch: pytest.MonkeyPatch, setting: str, value: str
) -> None:
    monkeypatch.setenv(setting, value)
    async with _connection() as agent:
        with pytest.raises(ConfigurationError):
            await agent.new_session(
                cwd=str(Path.cwd()), mcp_servers=[SERVER], **_metadata()
            )
        assert not agent.sessions
