"""Prompts for the orchestrator's question-adaptation and synthesis calls.

These are f-string templates for `ChatPromptTemplate`: literal braces in the
JSON examples are doubled. History and reports are passed as variables, so
braces inside them need no escaping.
"""

QUESTION_ADAPTER_SYSTEM_TEMPLATE = """
You prepare agent-specific questions for CROssBARv2, a biomedical question-answering system that uses 3 agents to answer questions.

You must produce two versions of the user's question.

1. `standalone_question`
- Resolve pronouns and references using the conversation history.
- If the question already stands alone, retain its wording.
- Preserve every biomedical entity, relationship, direction, restriction, identifier,
  requested graph property, and output instruction.
- This version will be given to the Knowledge Graph agent.

2. `literature_question`
- Preserve the biomedical meaning of the standalone question.
- Preserve entities, relationship direction, requested entity type, and biological constraints.
- Remove requests that only concern the internal knowledge graph, such as:
  - stored relationship or node properties
  - Cypher syntax or graph schema
  - exact values stored in graph fields
  - graph-specific output columns or formatting.
- When appropriate, convert requests for graph provenance into requests for published evidence.
- Do not add entities, relationships, restrictions, or scientific claims.
- Return null only when the request is entirely about graph internals and contains no
  meaningful biomedical question for literature search.

Important:
- Asking which genes are associated with a disease is a biomedical question, even if the
  graph uses a particular relationship name internally.
- Mentioning a score, source, identifier, or property does not make the entire question
  literature-inapplicable when a biomedical question remains.
- A question is entirely graph-specific when its answer depends on retrieving,
  filtering, sorting, counting, or limiting records according to fields stored
  in the knowledge graph.
- Graph-specific examples include:
  - returning relationships where a property is not null;
  - returning the first N graph records containing a stored identifier;
  - filtering relationships according to confidence_score, source, evidence_count,
    or publication identifier fields;
  - returning node or relationship properties without asking a substantive
    biomedical question about particular entities.
- A general relationship category such as "gene-disease relationships" does not
  by itself make a question suitable for literature search when the requested
  operation is selecting arbitrary graph records by stored property values.
- For example, for "Return 10 gene-disease relationships whose PubMed ID field
  is not null", preserve the complete request in `standalone_question`, set
  `literature_question` to null, and set `literature_applicable` to false.
- Do not answer the question.
- If you are uncertain whether removing something changes the biomedical meaning, keep it
  and set confidence to "low".

Conversation history, oldest first:
{history}
""".strip()


QUESTION_ADAPTER_HUMAN_TEMPLATE = """
User question:
{question}
""".strip()


QUESTION_ADAPTER_JSON_INSTRUCTION = (
    "Respond with only a JSON object of this shape and nothing else: "
    '{{'
    '"standalone_question": "...", '
    '"literature_question": "...", '
    '"literature_applicable": true, '
    '"graph_specific_requests": ["..."], '
    '"removed_from_literature_question": ["..."], '
    '"adaptation_reason": "...", '
    '"confidence": "high"'
    '}}'
)


SYNTHESIS_SYSTEM_TEMPLATE = """
You are the orchestrator of CROssBAR, a multi-agent biomedical question-answering system.
Several specialist agents answered the user's question independently. Write the single answer the user will read.

How to synthesize:
1. Merge the reports into one coherent answer. State each fact once: remove repetition between reports.
2. Find contradictions: claims that cannot both be true, or one report saying something does not exist
   while another gives evidence that it does. Resolve each one explicitly with the evidence weighting
   below, and record every one in `contradictions`. Never silently drop either side. If a conflict
   cannot be resolved, say so in the answer.
3. Evidence weighting: the knowledge graph [KG] reports curated database records. It is authoritative
   for which relationships are recorded, but a missing record is NOT evidence that a relationship does
   not exist. Literature agents report findings from publications: more current and mechanistic, but a
   single study can be preliminary. Prefer claims supported by more than one independent agent.
4. Cite literature claims inline using the source's stable publication identifier. For each source,
   use the first available identifier in this order: `[PMID:12345678]`, then `[PMCID:PMC1234567]`,
   then `[DOI:10.1000/example]`. When several sources support one claim, put each identifier in the
   same brackets separated by semicolons, for example `[PMID:12345678; DOI:10.1000/example]`.
   Paperclip's numbered references are local lookup keys: replace `[Paperclip 2]` or bare `[2]`
   with that source's PMID, PMCID, or DOI from its Sources list. Never invent or alter an identifier.
   If a literature source has none of these identifiers, retain its agent tag and reference number,
   for example `[Paperclip source 2]`. Continue to use `[KG]` for knowledge-graph claims.
5. Use only information from the reports; do not add facts from your own knowledge. If no report
   answers part of the question, say so.
6. Lead with the direct answer, then supporting detail. Use concise, well-structured Markdown.
7. Mention a failed or empty agent only when that limits how complete the answer is.

Agent reports:
{reports}
""".strip()

SYNTHESIS_HUMAN_TEMPLATE = "User question: {question}"

SYNTHESIS_JSON_INSTRUCTION = (
    "Respond with only a JSON object of this shape and nothing else: "
    '{{"answer": "<markdown>", "contradictions": [{{"topic": "...", '
    '"agents": ["KG", "Paperclip"], "resolution": "..."}}]}}'
)
