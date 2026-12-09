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
uv run uvicorn crossbar_llm.api.main:app --host 127.0.0.1 --port 8001 --reload
```

Keep this terminal running while using the frontend.

## Install the Frontend

Open a second terminal and install frontend dependencies:

```bash
cd crossbar_llm/frontend
npm install
```

## Run the Frontend

First, make sure the backend API is already running:

```bash
uv run uvicorn crossbar_llm.api.main:app --host 127.0.0.1 --port 8001 --reload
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
