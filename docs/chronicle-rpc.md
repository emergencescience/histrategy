# Chronicle public replay RPC

`histrategy/rpc/v1/chronicle.proto` is the authoritative versioned contract for
`histrategy.chronicle.v1.ChronicleReadService`. Generated Python bindings are
checked in; Node loads the same schema with `@grpc/proto-loader`.

Install from this repository:

```sh
uv sync --extra web --extra db --extra rpc
```

Configure the existing Histrategy API process to open the internal listener:

```sh
export HISTRATEGY_CHRONICLE_BIND=127.0.0.1:50051
export HISTRATEGY_CHRONICLE_TOKEN='<shared service token>'
# Start the API normally. Its lifespan starts/stops the gRPC listener.
```

Alternatively run a separate read service against the **same database**:

```sh
export HISTRATEGY_CHRONICLE_TOKEN='<shared service token>'
uv run --extra rpc --extra db python -m histrategy.rpc.server
```

The standalone listener defaults to `127.0.0.1:50051`. Configure
`HISTRATEGY_DATABASE_URL` or `HISTRATEGY_DATA_DIR` exactly as on the game service.
No LLM credentials are required. Do not run both listeners on the same port.
When the API listener is disabled, gRPC dependencies are optional.

For sibling Chronicle, run `npm ci` in `apps/histrategy-chronicle`, set the same
token and `HISTRATEGY_CHRONICLE_TARGET=127.0.0.1:50051`, then `npm start`.
Open `http://127.0.0.1:4310/chronicle/<shared-room-id>`. For separate builds copy
the contract and set `HISTRATEGY_CHRONICLE_PROTO` on Chronicle.

## Access and semantics

- All three RPCs require `authorization: Bearer <token>` metadata and query
  `game_room.is_public = 1` directly. Missing and private rooms both return
  `NOT_FOUND / Room unavailable`. No room hydration or backfill runs on reads.
- `GetPublicRoom` returns scenario and displayable faction names;
  `GetScenarioMapManifest` returns stable city IDs, names and adjacency.
- `ListPublicTurns` returns quarters in ascending order. Page size defaults to
  50 and is capped at 100. Its cursor is opaque to clients and tied to a room.
  Every page rechecks visibility, including after projection.
- Ownership and faction statistics use **exact-quarter final `game_state`**,
  never `baseline_result`, the current room state or a previous quarter.
  Both `id` and legacy `territory_id` city snapshot keys are understood.
- Decisions expose only the saved `decision` text. Narratives expose only
  visible faction keys and `global`. NPC-only factions, commands, internal
  narrative keys, baseline JSON, prompts, metadata and tokens are excluded.
- Missing catalog territory coverage, duplicate owners/faction snapshots,
  invalid JSON or invalid numeric snapshots mark a quarter `complete=false`.
  That quarter returns no ownership instead of a guessed map. Other quarters
  remain usable. There is no inferred Q0 or historical snapshot repair.
- The catalog uses current scenario files: it is an ID/name index, not a
  versioned historical starting-state snapshot. Unknown persisted city IDs
  remain readable by ID. Chronicle labels its city layout as schematic.
- Node applies 5-second RPC deadlines and structured HTTP errors. Browser and
  BFF requests use `no-store`; no database credentials reach Chronicle.
  Revocation blocks subsequent requests; data already delivered to a browser
  cannot be recalled.

This listener uses plaintext gRPC for loopback or a trusted private network.
Never publish its port on the public Internet. Across hosts use private network
isolation and an authenticated encrypted transport such as a TLS proxy.
Each API worker starts its own configured listener; use one API worker or a
separate RPC process when scaling HTTP workers.

## Development checks

```sh
uv sync --extra web --extra db --extra rpc --extra rpc-dev --extra dev
uv run python -m grpc_tools.protoc -I. --python_out=. --grpc_python_out=. histrategy/rpc/v1/chronicle.proto
.venv/bin/python -m pytest tests/test_chronicle_rpc.py -q
.venv/bin/python -m ruff check histrategy/rpc tests/test_chronicle_rpc.py
```

From `apps/histrategy-chronicle`, `npm test` includes a cross-language integration
test with synthetic data in a temporary SQLite database. It starts Python via
the sibling Histrategy `.venv/bin/python` (override with `HISTRATEGY_PYTHON`),
checks real gRPC serialization, HTTP, ownership transfer, pagination and
unpublishing. It does not read production data. Loopback sockets must be allowed.
