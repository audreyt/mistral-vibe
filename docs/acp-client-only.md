# ACP client-only sessions (experimental fork)

This branch adds an opt-in profile for a **trusted local ACP client** that already supplies the model's instructions and tools. The client needs its own `bash`, for example, rather than a choice between two shells. Use a dedicated `vibe-acp` process, an isolated `VIBE_HOME` and a clean working directory. This is a prototype on Vibe 3.2.10, not a Mistral feature or a security sandbox.

## Reproduce without a model account

From a fresh checkout of `acp-client-only`, use the repository's Python 3.12, uv and Rust build prerequisites. Build the bundled Harness. The Python runtime in this branch changes along with the ACP adapter; a stock external Harness cannot run this profile.

```sh
uv sync --locked --all-extras
uv run pytest -n0 tests/acp/test_client_only.py
```

The tests run a real local Harness and the repository's stdio MCP fixture. They intercept the provider's HTTP request, check the exact system message (including spaces, Unicode and trailing newlines) and the complete list of tool names, then exercise a direct call. Only `allow_once` returns the fixture's value. Declining or returning an unoffered persistent grant does not. No live model or provider key is needed. On stock Vibe, the server does not acknowledge the capability in step 1 below. Stop there.

### Reproduce the two timeout layers

For a slow positive control, use a disposable copy. In `tests/stubs/fake_mcp_stdio_server.py`, import `time` and add `time.sleep(64)` as the first statement inside `if method == "tools/call":`. Leave discovery fast. Then run:

```sh
uv run pytest -n0 --timeout=100 tests/acp/test_client_only.py -k 'one_shot and allow_once'
```

With `toolTimeoutSec: 120`, expect two model requests, a single approval and a `from-mcp` result on `testcall1` after at least 64 seconds. For the negative control, set `toolTimeoutSec` in the test request to `60`. The direct call now hits the MCP deadline before the reply and the result assertion should fail. Neither case runs a TypeScript program. The `--timeout` flag controls pytest, not either runtime budget.

## Protocol example

1. Start `vibe-acp` with the following **process environment**, not a project `.env`. The opt-in is off by default. Keep the normal authentication and workspace trust flows. Do not point a client that expects this profile at an ordinary session.

   ```text
   VIBE_ACP_CLIENT_ONLY=1
   VIBE_DEFAULT_APPROVAL_POLICY=ask
   VIBE_ENABLE_AUTO_APPROVE=false
   VIBE_SESSION_LOGGING__ENABLED=false
   VIBE_SESSION_LOGGING__GENERATE_TITLES=false
   VIBE_DISABLE_CLIENT_HOOKS=1
   ```

   In `initialize`, include `{"dev.freehand/client-only-v1":true}` in `clientCapabilities._meta`. Require `true` at the same key in `agentCapabilities.sessionCapabilities._meta` in the reply. An older server may silently ignore unknown fields.

2. Send `session/new` with one client-owned HTTP or stdio MCP server and a contract in the request's `_meta`. Example `params` for the test fixture (replace the three absolute paths):

   ```json
   {
     "cwd": "/path/to/empty-workspace",
     "mcpServers": [{
       "name": "editor",
       "command": "/path/to/checkout/.venv/bin/python",
       "args": ["/path/to/checkout/tests/stubs/fake_mcp_stdio_server.py"],
       "env": []
     }],
     "_meta": {
       "dev.freehand/client-only-v1": {
         "server": "editor",
         "tools": ["echo", "summarize"],
         "toolTimeoutSec": 120,
         "systemPrompt": "  Client instructions: 臺灣\n\n"
       }
     }
   }
   ```

   This key is a fork extension. It does not advertise standard `systemPrompt` support. Do not send a second system prompt, extra roots or initial config options. The contract requires a nonblank string, 1–64 distinct tool names and an integer timeout of 1–3600 seconds. Use simple ASCII identifiers, up to 64 characters, with no leading digit. The names must survive MCP normalization unchanged.

3. The server waits for discovery. A missing, additional, disabled or renamed tool fails the open. The response's `_meta` at the same key must match the requested `server`, `tools` and `toolTimeoutSec`. It omits the prompt. Compare the receipt **before** `session/prompt`; do not send a turn on a missing or different receipt. The receipt confirms names at open, not tool schemas or a provider attestation.

4. The model calls `echo` directly. ACP updates and permission requests still identify the routed tool as `mcp_editor.echo`. Validate the session, tool call ID, routed name and full arguments. Vibe 3.2.10 includes details in `session/request_permission`; an ID-only 3.2.9 adapter is insufficient. Offer a single decision per call. On `allow_once`, the result returns to the original model call. The timeout applies to MCP execution, not permission wait or end-to-end latency. A timeout does not prove that a server stopped work. Do not blindly retry side effects.

## Boundaries

- A dedicated process only opens fresh sessions. Close the session and replay client-owned history to replace earlier text. The client owns compaction, slash commands and file mentions. Model and thinking settings remain selectable. Ordinary sessions in a process without the opt-in keep Vibe's normal behavior.
- The runtime uses custom guidance with the original prompt as `intro`, empty autonomy and no extra `system_instructions`. It disables built-in and programmatic tools, subagents, skills, connectors and plugins. MCP still uses Vibe's existing routing and permissions. Direct registration alone would leave MCP's separate 60-second default in effect.
- Use one trusted, stable MCP source. A later change in the discovered name set disables that direct group, not a new `session/new` receipt. The prototype does not pin schemas, handle live server replacement or guarantee isolation from project, provider or organization policy. Keep client-side permission checks and normal host protections. Do not relax a managed configuration to make the example work.
- This is a process flag and a session contract, not a persistent Vibe setting. No changes to Settings Manager or the Le Chat allowlist are required. The branch changes neither login nor billing. It does not include a Freehand client update or a prebuilt binary.
