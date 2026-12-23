/**
 * Setup snippets for the Developers page.
 *
 * Every snippet reads the key from the CROSSBAR_API_KEY environment variable so
 * that copying an example never pastes a secret into source code.
 */

const KEY_ENV = 'CROSSBAR_API_KEY';

/** @param {string} base REST/MCP base URL, without a trailing slash. */
const curl = (base) => `export ${KEY_ENV}="<your-key>"
BASE="${base}/v1/kg"

# 1. Turn a name into node ids (full-text search)
curl -H "Authorization: Bearer $${KEY_ENV}" \\
  "$BASE/entities/search?q=imatinib&label=SmallMolecule"

# 2. Walk from a node to its neighbours
curl -H "Authorization: Bearer $${KEY_ENV}" \\
  "$BASE/neighbors?label=Protein&id=uniprot:P00519&direction=in&limit=20"

# 3. Run read-only Cypher, with parameters
curl -H "Authorization: Bearer $${KEY_ENV}" \\
  -H "Content-Type: application/json" \\
  -d '{"query": "MATCH (d:Drug)-[:Drug_targets_protein]->(p:Protein {id: $id}) RETURN d.id, d.name", "parameters": {"id": "uniprot:P00519"}, "limit": 25}' \\
  "$BASE/cypher"`;

const python = (base) => `# pip install httpx
import os

import httpx

kg = httpx.Client(
    base_url="${base}/v1/kg",
    headers={"Authorization": f"Bearer {os.environ['${KEY_ENV}']}"},
    timeout=60,
    # Fail loudly on 401 (bad key) and 429 (over the limit; see Retry-After).
    event_hooks={"response": [lambda response: response.raise_for_status()]},
)

# Name -> node ids
hits = kg.get("/entities/search", params={"q": "imatinib", "label": "SmallMolecule"}).json()["hits"]

# What points at ABL1 (drugs, compounds, ...), 20 at most
neighbors = kg.get(
    "/neighbors",
    params={"label": "Protein", "id": "uniprot:P00519", "direction": "in", "limit": 20},
).json()["neighbors"]

# Read-only Cypher
result = kg.post("/cypher", json={
    "query": "MATCH (d:Drug)-[:Drug_targets_protein]->(p:Protein {id: $id}) RETURN d.id, d.name",
    "parameters": {"id": "uniprot:P00519"},
    "limit": 25,
}).json()
print(result["columns"], result["rows"][:3], result["truncated"])`;

const claudeCode = (base) => `# The shell fills in the key now; Claude Code keeps it in its own config.
claude mcp add --transport http crossbar ${base}/mcp \\
  --header "Authorization: Bearer $${KEY_ENV}"

# then, inside Claude Code:
#   "Which approved drugs target ABL1? Use the crossbar tools."`;

const mcpConfig = (base) => `{
  "mcpServers": {
    "crossbar": {
      "type": "http",
      "url": "${base}/mcp",
      "headers": {
        "Authorization": "Bearer \${${KEY_ENV}}"
      }
    }
  }
}`;

const pythonMcp = (base) => `# pip install mcp
import asyncio
import os

from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

URL = "${base}/mcp"
HEADERS = {"Authorization": f"Bearer {os.environ['${KEY_ENV}']}"}


async def main():
    async with streamablehttp_client(URL, headers=HEADERS) as (read, write, _):
        async with ClientSession(read, write) as session:
            await session.initialize()
            result = await session.call_tool(
                "search_entities", {"query": "imatinib", "labels": ["SmallMolecule"]}
            )
            print(result.structuredContent)


asyncio.run(main())

# LangChain / LangGraph agents: load the same tools with
#   (pip install langchain-mcp-adapters)
#   from langchain_mcp_adapters.client import MultiServerMCPClient
#   client = MultiServerMCPClient({"crossbar": {
#       "transport": "streamable_http", "url": URL, "headers": HEADERS}})
#   tools = await client.get_tools()`;

/**
 * The quick-start tabs, in display order.
 * @param {string} base
 * @returns {{ id: string, label: string, language: string, caption: string, code: string }[]}
 */
export const buildSnippets = (base) => [
  {
    id: 'curl',
    label: 'cURL',
    language: 'bash',
    caption: 'Plain HTTP. Every request carries the key as a bearer token.',
    code: curl(base),
  },
  {
    id: 'python',
    label: 'Python',
    language: 'python',
    caption: 'Notebooks, pipelines and agents that write their own code (BioAgents works this way).',
    code: python(base),
  },
  {
    id: 'claude-code',
    label: 'Claude Code',
    language: 'bash',
    caption: 'Registers the graph as an MCP server; the assistant then picks the tools itself.',
    code: claudeCode(base),
  },
  {
    id: 'mcp-config',
    label: 'MCP config',
    language: 'json',
    caption: 'A project .mcp.json for Claude Code, which fills the key in from the environment. Other clients that take remote HTTP servers use the same shape but spell environment variables differently (Cursor wants env: before the name) or not at all; check yours, or paste the key in.',
    code: mcpConfig(base),
  },
  {
    id: 'python-mcp',
    label: 'Python MCP',
    language: 'python',
    caption: 'The official MCP SDK, and the LangChain adapter for agent frameworks.',
    code: pythonMcp(base),
  },
];

export const KEY_ENV_NAME = KEY_ENV;

/** REST route ↔ MCP tool reference. */
export const OPERATIONS = [
  {
    what: 'Labels, properties, relationship patterns and search indexes',
    rest: 'GET /schema',
    tool: 'get_schema',
  },
  {
    what: 'Name → node ids (full-text search)',
    rest: 'GET /entities/search?q=TP53&label=Gene',
    tool: 'search_entities',
  },
  {
    what: 'One node with all its properties',
    rest: 'GET /node?label=Protein&id=uniprot:P04637',
    tool: 'get_node',
  },
  {
    what: "A node's relationships, filtered by type, neighbour label and direction",
    rest: 'GET /neighbors?label=…&id=…&relationship_type=…&direction=in',
    tool: 'get_neighbors',
  },
  {
    what: 'Read-only Cypher with parameters',
    rest: 'POST /cypher  {query, parameters, limit}',
    tool: 'run_cypher',
  },
  {
    what: 'Natural-language question → answer via the CROssBAR Cypher agent',
    rest: 'POST /ask  {question}',
    tool: 'ask',
    operatorOnly: true,
  },
];
