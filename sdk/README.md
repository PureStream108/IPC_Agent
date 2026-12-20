# IPC SDK 0.1.0

Internal Rust library and Python binding for text conversations. No application imports, command execution, tools, or HTTP server. The SDK persists each complete exchange in PostgreSQL. Even the echo-only `mock` protocol requires PostgreSQL for sessions. Text estimation alone requires no database.

## Build and install

Run from `sdk/`. For Rust use the pinned toolchain and a platform linker (MSVC C++ Build Tools and Windows SDK for native Windows builds). For Python use a clean CPython 3.11, 3.12 or 3.13 environment. The application requires this internal wheel before installing the root project. Do not resolve its name from a public index.

```sh
cargo test --locked
cargo doc --locked --no-deps
python -m pip install maturin==1.9.6
maturin build --release --locked -m bindings/python/Cargo.toml -i python -o dist
python -m pip install --no-index --find-links=dist ipc-sdk==0.1.0
python tests/test_wheel.py
```

For Rust consumers in this checkout add `ipc-sdk = { path = "../sdk/crates/ipc-sdk" }` relative to the consuming manifest. See [Rust example](examples/chat.rs) and [Python example](examples/chat.py). Applications call `Client::connect` in a Tokio runtime or `async with Client(...)` in Python. The wheel exposes inline typed public interfaces and a stub for the private extension.

## Sessions

Create a dedicated PostgreSQL database. Apply every file under `migrations/` in name order as its owner (`for migration in migrations/*.sql; do psql -v ON_ERROR_STOP=1 -f "$migration"; done`) using the correct connection environment. They are explicit and idempotent; neither imports nor `Client` apply DDL. The current schema version is 5 (see migrations 001–005); a database at an older version is refused with `version`. Use a runtime role with schema USAGE, version-table SELECT, sessions SELECT/INSERT/UPDATE and turns SELECT/INSERT. Set `IPC_SDK_DATABASE_URL` for the client. Keep it outside source control. For the examples:

```sh
cargo run --locked --example chat
python examples/chat.py
```

```python
from ipc_sdk import Client, ModelConfig

async def summarize(notes: str):
    async with Client(ModelConfig.from_env()) as client:
        chat = await client.create_session()
        result = await chat.send(notes)
        return chat.id, result.text, result.usage
```

`ModelConfig.from_env()` reads `IPC_SDK_PROTOCOL`, `IPC_SDK_MODEL`, `IPC_SDK_ENDPOINT` and `IPC_SDK_API_KEY`. Use the full endpoint including its path, not a base URL. Remote endpoints must support HTTPS and streaming; plain HTTP is for loopback fixtures. Non-mock protocols require a model and key. Never pass untrusted endpoint configuration. PostgreSQL stores text in plaintext; use an appropriately protected database. A session UUID is not authorization. The embedding application must enforce ownership before resume and history reads.

| Protocol | Request format | Completion signal |
| --- | --- | --- |
| `chat_completions` | Chat Completions, including streamed usage | `[DONE]` |
| `responses` | Responses text input, store disabled | `response.completed` |
| `anthropic` | Messages with 4096 output-token limit | `message_stop` |
| `mock` | local echo | immediate |

Messages carry `role` (`system`, `user`, `assistant`, `tool`), `content`, optional `tool_calls` and `tool_call_id`.
Text-only messages keep the original two-field wire shape. System messages travel in each protocol own slot
(chat `messages`, Responses `instructions`, Anthropic `system`) and the projection always keeps them;
the rest of the history is cut into whole exchanges, so a tool call never separates from its results.
Tool execution is not part of this version: sending tool parts fails with `config`.

Per-request limits: `Client(..., timeout_seconds=..., max_output_tokens=...)` or `session.send(text, timeout_seconds=90)`.
The timeout is the whole-request deadline (1-600 s); the ceiling is validated to 1-65536.
`await session.send_json(text)` returns `(object, usage)` from one turn: code fences and surrounding prose are tolerated,
a non-object reply raises `model`, and the raw reply is what gets persisted.

`await client.resume(id)` reopens **SDK** sessions only. `await chat.history(after=0, limit=50)` pages by exchange, not individual messages. Limits: 1–200 exchanges. Text projection applies the input budget (8192 estimated tokens by default) to the last 200 exchanges; trimming never edits original rows. `ipc_sdk::preview` creates a deterministic short excerpt, not an LLM-generated summary.

`async for event in chat.stream(text)` yields `delta`, `tool_call`, `usage`, `completed`. `usage` fields are nullable. Only completion confirms persistence. Truncated text raises `truncated`; blank replies raise `model`. Neither is committed. On cancellation before commit, partial text is not recorded; if cancellation races a commit, reload history before retrying. `SdkError.args[0]` is one of `config`, `model`, `storage`, `version`, `missing`, `conflict`, `truncated`, `cancelled`. An optimistic revision conflict requires reloading history. No automatic retry. Close sessions by exiting the client context; Rust callers explicitly await `client.close()`.

## Tools

`await session.send_tools(text, tools)` runs one turn with tool definitions and returns
`Turn(text, tool_calls, usage)`; each definition is `ToolDefinition(name, description, parameters)` with a JSON Schema object.
Schemas are re-encoded per protocol (chat `function.parameters`, Responses `parameters` with `strict=false`,
Anthropic `input_schema`); streamed calls accumulate per call index in provider order, and a malformed or non-object
arguments payload fails the turn instead of reaching the host. Result messages are encoded per protocol when replayed
(`role=tool` / `function_call_output` / `tool_result`).

A turn that produced tool calls is **not committed**: it is one half of an exchange and committing it alone would leave a
history the projection cannot pair. The tool loop that writes the turn together with its results is P2.

## Tool loop

`await session.run(text, tools, executor)` drives the whole loop and commits one structured exchange:
model turn → tool calls → host execution → results → next turn, until a turn has no calls or a terminal tool ran.

- Grouping: adjacent `parallel_safe` calls share a group up to `max_parallel_tools` (default 4); every other call runs alone.
  Results are recorded in provider order even though a group completes in any order.
- A call whose definition sets `terminal` stops the loop after its group; remaining calls in that batch are not executed.
- A turn repeating the previous batch `repeated_batch_limit` times (default 8) aborts with `tool`.
- `executor` is a **sync** callable receiving the call as JSON text and returning result text; it runs on a worker
  thread, so blocking subprocess work is fine. Raising aborts the run; a tool-level failure the model should read
  belongs in the returned text.

The committed row stores the transcript after the prompt (assistant turns with their tool calls, tool results, final
assistant text) in `turns.messages`, while `prompt`/`reply` keep the text projection, so legacy rows replay unchanged.
Rust callers implement `ipc_sdk::ToolHandler` instead of passing a callable.

## Verification

With `IPC_SDK_TEST_URL` pointing only at an isolated, migrated test database, run `cargo test --locked --test contracts -- --include-ignored` and `python tests/test_wheel.py`. Test data is persisted there. No real model credentials are required. Run `python benches/text.py` against a release wheel. See [migration and recovery](docs/migration.md) and [baseline](docs/baseline.md).

For the paired JSON and PostgreSQL benchmark, run `python benches/roundtrip.py` with the same isolated test database and Cargo available. This writes 50 synthetic exchanges.