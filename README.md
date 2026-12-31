# CROSSBAR LLM

## Project Layout

```text
crossbar_llm_github/
├── crossbar_llm/
│   ├── agent_tools/       # Knowledge Graph agent, entity resolution, and Neo4j integration
│   ├── api/               # FastAPI routes, schemas, services, and application setup
│   ├── frontend/          # React chat application
│   ├── orchestrator/      # Multi-agent coordination and answer synthesis
│   ├── paperclip_tools/   # Paperclip literature-search agent
│   ├── pubtator3_tools/   # PubTator3 biomedical-literature agent
│   └── tests/             # Backend and agent tests
├── benchmarks/            # Separate uv project for benchmark and analysis code
│   ├── bioasq/            # BioASQ benchmark workflows
│   └── biohopr/           # BioHopR benchmark workflows
├── docker/                # Container startup resources
├── scripts/
│   └── neo4j/             # Neo4j setup and maintenance scripts
├── pyproject.toml         
├── uv.lock                
├── requirements.txt       # Dependency list used to initialize/update the uv project
└── .env.example           # Template for required environment variables
```

The main Python application is managed with `uv`. The frontend is a separate React app under `crossbar_llm/frontend`.

## Install the Backend

From the repository root:

```bash
uv sync
```

For exact reproducibility from the committed lockfile:

```bash
uv sync --locked
```

If you need to recreate the project from `requirements.txt`:

```bash
uv init --bare
uv python pin 3.12.11
uv add --requirements requirements.txt
uv sync
```

## Environment File

Copy `.env.example` and create the runtime `.env` file at:

```text
crossbar_llm/agent_tools/.env
```

Use `.env.example` as the template for required variables:

```text
OPENAI_API_KEY=
GEMINI_API_KEY=
ANTHROPIC_API_KEY=
GROQ_API_KEY=
OPENROUTER_API_KEY=
PAPERCLIP_API_KEY=
PAPERCLIP_DISABLE_REST=

NEO4J_USER=
NEO4J_PASSWORD=
NEO4J_DB_NAME=
NEO4J_URI=

APP_ENV=
BROWSER_COOKIE_SECRET=
RATE_LIMIT_IP_HASH_SECRET=
KG_API_KEYS=
KG_API_ASK_ENABLED=
```

Paperclip and PubTator3 are optional literature-evidence tools and are disabled
by default. Each can be enabled independently from the chat settings. When both
are enabled, they run concurrently after the biological-relevance check;
Paperclip requires `PAPERCLIP_API_KEY`. Set `PAPERCLIP_DISABLE_REST=1` to force
its MCP-only transport.

## Create the Neo4j Indexes

Creating the configured Neo4j full-text and vector indexes is required for
some repository functionality. In particular, full-text indexes support entity
resolution, while vector indexes support embedding search in Knowledge Graph.

After configuring the Neo4j environment variables, run this command from the
repository root:

```bash
uv run python scripts/neo4j/create_indexes.py
```

## Run the Backend API

Start the FastAPI backend from the repository root:

```bash
uv run uvicorn crossbar_llm.api.main:app --host 127.0.0.1 --port 8001 --reload --no-server-header
```

Keep this terminal running while using the frontend.

## Use the Knowledge Graph from Other Programs

Besides the chat UI, the API exposes CROssBARv2 to other programs (BioAgents,
notebooks, scripts, any MCP client) in two equivalent forms:

- **REST** under `/v1/kg`, for plain HTTP clients.
- **MCP** at `/mcp` (Streamable HTTP, stateless, JSON responses), for agent
  frameworks and assistants that speak the Model Context Protocol.

Both use the same service, API keys and per-key limits. They are off until
there is a way to get a key: operator keys in `KG_API_KEYS`, self-service keys,
or both.

**Operator keys** are comma-separated `client-name:secret` pairs (secrets of at
least 16 characters, e.g. `openssl rand -hex 32`):

```text
KG_API_KEYS=bioagents:<long-random-secret>,notebooks:<another-secret>
```

Each gets `Settings.kg_api_rate_limit` (default 120/min) and at most
`Settings.kg_api_max_concurrent_per_key` (default 4) requests in flight.

**Self-service keys** are issued on the website's *API & MCP* page (also
reachable as `…/#developers`), which explains the API and shows setup snippets
for cURL, Python, Claude Code and other MCP clients. Turn them on with:

```text
KG_API_SELF_SERVICE_ENABLED=true
KG_API_KEY_DB_PATH=/app/data/kg_api_keys.sqlite3   # optional; on a persistent volume
```

A visitor gives a name, e-mail and purpose (not verified) and gets a
`cbk_…` key at once, shown only that one time; only its SHA-256 digest is
stored. Self-service keys get lower limits
(`Settings.kg_api_self_service_rate_limit`, default 60/min, 1000/h, 5000/day;
2 in flight), cannot use `ask`, and are capped per network
(`kg_api_keys_per_ip_per_day`, default 3) and per e-mail
(`kg_api_active_keys_per_email`, default 3 active). The holder can revoke a key
with `DELETE /v1/kg/keys/current`. Operators see the requests (name, e-mail,
purpose) and revoke keys on the dashboard's *API keys* page, or from a shell:

```bash
# in the container (locally: uv run python -m ...)
docker exec <container> python -m crossbar_llm.api.kg_api_keys list   # --all includes revoked keys
docker exec <container> python -m crossbar_llm.api.kg_api_keys revoke <key_id>
```

The dashboard's API (`/dashboard/api/*`: key requests here, and the chat
records behind the *Overview* and *Logs* pages) is reachable through the same
backend as the public API, so it does not rely on the proxy's login alone: it
answers only requests carrying `X-Dashboard-Proxy-Secret` equal to
`DASHBOARD_PROXY_SECRET`, a header the proxy adds on its OAuth-protected
dashboard route and nowhere else. Without that variable the dashboard's API is
off in production (in development it is open, for local work).

Each chat request (question, review approval) is recorded as one JSON line in
`query_log_YYYY-MM-DD.jsonl` (UTC day) under `QUERY_LOG_DIR`, by default
`crossbar_llm/agent_tools/logs/queries`; keep it on a volume. A record holds
the question, model, status, timings, generated Cypher, result count with a
three-row sample, the answer, per-agent steps and token counts. It never holds
the client's IP, the raw browser cookie or a user's own API key; the browser is
identified by a one-way hash only. A failed write is logged and never fails the
request.

`GET /v1/kg/info` (public) reports what the server offers; `POST /v1/kg/keys`
(public) issues keys.

Every request sends `Authorization: Bearer <secret>`. Rate-limit and
concurrency counters live in memory, per process.

| What | REST | MCP tool |
|------|------|----------|
| Labels, properties, relationship patterns, indexes | `GET /v1/kg/schema` | `get_schema` |
| Name → node ids (full-text) | `GET /v1/kg/entities/search?q=TP53&label=Gene` | `search_entities` |
| One node | `GET /v1/kg/node?label=Protein&id=uniprot:P04637` | `get_node` |
| A node's relationships | `GET /v1/kg/neighbors?label=Protein&id=...&relationship_type=...&neighbor_label=...&direction=in` | `get_neighbors` |
| Read-only Cypher | `POST /v1/kg/cypher` `{"query", "parameters", "limit"}` | `run_cypher` |
| Question → answer via the LLM Cypher agent | `POST /v1/kg/ask` `{"question"}` | `ask` |

Notes:

- Everything is read-only. Cypher runs in a read transaction with a 30 s
  timeout, and write clauses, `LOAD CSV`, `SHOW` and procedures other than the
  `db.index.*` / `db.labels`-style lookups (so no `apoc`, `dbms`, `gds`) are
  refused before they reach Neo4j. Results are capped at 500 rows and 10 MiB.
- That static check is a deny-list, so harden the database too: connect as a
  read-only user where your Neo4j edition supports roles, and in `neo4j.conf`
  restrict procedures (`dbms.security.procedures.allowlist`) and file/URL
  loading for `LOAD CSV`.
- Results leave out `*_embedding` vectors unless a query returns one explicitly.
- `ask` runs the LLM agent on this server's provider keys, so it is off unless
  `KG_API_ASK_ENABLED=true`, uses the model fixed in `Settings.kg_api_ask_model`,
  and has its own tighter limit (`Settings.kg_api_ask_rate_limit`).

Examples (production base URL: `https://crossbarv2.hubiodatalab.com/llm/api`):

```bash
curl -H "Authorization: Bearer $KEY" \
  "$BASE/v1/kg/entities/search?q=imatinib&label=SmallMolecule"

curl -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"query": "MATCH (d:Drug)-[:Drug_targets_protein]->(p:Protein {id: $id}) RETURN d.id, d.name", "parameters": {"id": "uniprot:P00519"}}' \
  "$BASE/v1/kg/cypher"

# Add as an MCP server in Claude Code
claude mcp add --transport http crossbar "$BASE/mcp" --header "Authorization: Bearer $KEY"
```

The live tests in `crossbar_llm/tests/test_kg_data_service_live.py` run these
queries against a throwaway Neo4j; see the file header for how to start one.

## Install the Frontend

Open a second terminal and install frontend dependencies:

```bash
cd crossbar_llm/frontend
npm install
```

## Run the Frontend

First, make sure the backend API is already running:

```bash
uv run uvicorn crossbar_llm.api.main:app --host 127.0.0.1 --port 8001 --reload --no-server-header
```

Then, in a second terminal:

```bash
cd crossbar_llm/frontend
npm start
```

The React development server will open the chat app in the browser, usually at:

```text
http://localhost:3000
```

During frontend development, changes to JavaScript and CSS files should reload automatically while `npm start` is running.

## Benchmarks

Benchmark and analysis code has its own `uv` project under `benchmarks/`. See:

```text
benchmarks/README.md
```
