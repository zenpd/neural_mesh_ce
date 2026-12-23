# RPG NeuralMesh: Topic-Oriented Indexing and Ingestion Strategy

Status: NeuralMesh strategy proposal. This document is scoped to RPG NeuralMesh: its subsidiary-owned MCP nodes, knowledge packs, central context graph, upload paths, and consuming applications. The included knowledge is synthetic; no real company source data has been collected. Loading real material requires the owning company's approval and the production safeguards described in the real-data plan.

## 1. Purpose

Make NeuralMesh retrieval fast, relevant, explainable, and scoped to the right company and topic. The central orchestrator should use the context graph to choose candidate subsidiaries and domains; each selected subsidiary node searches only its own eligible pack indexes, applies its own datapoint policy, and returns bounded evidence. The central graph helps resolve and route a question; it is not a shared store of document text or vectors.

## 2. Current State

The repository already has a meaningful foundation:

| Area | Implemented |
|---|---|
| Node boundary | The registry contains seven subsidiary nodes (CEAT, KEC, Zensar, Harrisons Malayalam, Raychem RPG, RPG Life Sciences, and Asvata) plus the separate shared-input node `Others`. Each company's node is the content and policy boundary. |
| Knowledge hierarchy | Subsidiary packs are divided by domain, with catalogue datapoints, documents, concepts, skills, roles, and relationships. The core graph rules define types and allowed relationships in `app/config/graph/core.yaml`. |
| Vector partitioning | `knowledge/packgen.py` builds a Chroma store under each `<node>/packs/<domain>/build/chroma` directory. The store uses cosine distance. This is not one group-wide vector collection. |
| Text access | The node's exposure mode controls indexed text: RAG bodies are chunked, summary-only items index their summary, metadata-only items index their title, and LIVE items are not vector-indexed. Gated bodies are excluded from the vector build. |
| Hybrid retrieval | `mcp_nodes/knowledge_view.py` combines FTS5, vector, and routed-concept results with reciprocal-rank fusion. Vector retrieval can skip domains when the route supplies them. |
| Query routing | `services/neuralmesh.py` resolves concepts, curated topics, and subsidiaries, routes by graph relationships, and sends domain/topic hints to node search. |
| Topic filtering | Topic and domain filters apply before FTS/vector ranking. The CEAT engineering pilot defines three curated topics and assigns them to six documents without creating per-topic collections. |
| Incremental update | Vector rows are upserted when text/title changes, metadata-only changes avoid re-embedding, obsolete topic filters are cleared, and removed rows are deleted. An upload rebuilds the affected node/domain pack rather than every vector store. |
| Source versioning | Individual uploads may supply a stable source ID scoped to node and catalogue item. Repeated raw bytes are no-ops; changed bytes create a new document ID linked with `supersedes`. |
| Central context graph | SQLite plus an in-memory NetworkX view holds graph entities, relationships, provenance, approvals, and application/domain vocabulary. Node exports are metadata-only; the central graph does not hold document bodies or chunk vectors. |
| Other NeuralMesh data paths | The upload path adds documents to a chosen node and domain pack. JSON context-graph ingestion is a separate graph-shaped input path. Snap and Score has an inspection ontology; live asset lookups and allow-listed aggregate views are node tools, not vector documents. Skillmesh consumes the context API and imports talent packs. |

Important limitations to address:

1. Chunks target 600 characters, with no overlap. Paragraphs are preferred, but long text can still split at an awkward boundary. The embedder truncates input at 256 model tokens, so character length alone does not guarantee that the full chunk is embedded.
2. The current vector metadata contains datapoint, exposure mode, sensitivity, version, stale/current state, title, and hashed topic filter keys. Node and domain are implicit in the store path; source/document revision, concept IDs, chunk ordinal, source location, language, content hash, and complete lifecycle fields are not all stored as vector metadata.
3. Explicit source-ID versioning currently covers individual uploads only. Batch uploads, knowledge-pack imports, and context-graph ingestion do not share the same source revision lifecycle.
4. Domain filtering depends on routing hints. If no domain is resolved, the node searches all its domain stores. This is still narrower than searching the whole group, but may do unnecessary work within that node.
5. Uploaded material is not yet a complete catalogue-role-reviewed, real-data ingestion workflow. The local POC writes upload records to `data_pack/<node>/contributions/`, rebuilds the affected domain pack, and marks the upload accepted; a separate-network deployment must move ingestion and publication inside the corresponding node.
6. There are several different structures that should not be confused: a knowledge pack is a node/domain boundary; a context graph is a named grouping of uploaded inputs; a central graph layer is a metadata/relationship view; and a live aggregate or inspection lookup is fetched from the node. A context-graph name should not automatically become a new vector collection.
7. NeuralMesh has distinct knowledge, talent, and inspection concerns. Consented expert discovery, Skillmesh role/skill context, and Snap and Score live inspections need their own retrieval rules; they should not be indiscriminately flattened into document chunks.
8. The current rebuild is not yet a complete atomic generation switch: `rebuild_domain_pack` replaces the pack file, rewrites FTS rows, and incrementally updates Chroma. A validation failure can leave independent artifacts in different states. The target is a staged immutable generation published as one unit.

## 3. Target Ontology and Storage Hierarchy

Use NeuralMesh's core and domain ontologies to describe meaning and relationships; use node/domain pack boundaries and metadata to constrain retrieval. Do not create a separate physical vector collection for every fine-grained topic or every named context graph: that creates collection sprawl and makes cross-topic questions harder. Keep the existing practical physical partition, then apply precise concept and datapoint filters inside it. A context graph groups related uploads for display and graph traversal; it does not replace the corresponding node's pack as the search boundary.

```text
NeuralMesh group
└── Node boundary (subsidiary or shared "Others")
    └── Domain
        └── Catalogue item / datapoint (policy, responsible role, sensitivity, sharing ceiling, purposes)
            └── Source document (kind, title, version, date, provenance)
                └── Section / table / logical passage
                    └── Chunk (text, vector, offsets, inherited policy)

Shared ontology:
  Domain ──has topic──> Concept ──broader/narrower/related──> Concept
  Document ──mentions──> Concept
  Document ──belongs to──> Catalogue item
  Catalogue item ──assigned to──> Responsible role
```

Here, a node means the service and storage boundary for a subsidiary or shared input. The catalogue item's `owner_role` field means the business role responsible for that catalogue item's policy and review. A subsidiary is not that role; node scope and responsible role are separate pieces of information.

### Ontology levels and identifiers

| Level | Example | Meaning |
|---|---|---|
| Node | `ceat` | Subsidiary's storage/security boundary; not the catalogue owner role |
| Domain | `engineering` | A broad business area implemented as a knowledge pack |
| Catalogue item/datapoint | `E-03` | A catalogue record defining the content category and its policy |
| Responsible role | Value in `owner_role` (for example, `Node owner` in current packs) | The business role accountable for the catalogue item's review/policy; it is not the subsidiary itself |
| Topic | `natural-rubber-storage` | A curated subject used for routing and filtering |
| Concept | `latex-pre-coagulation` | A semantic entity or phenomenon mentioned by documents |
| Document | `ceat:latex-handling-report` | The identity of a source/knowledge record |
| Revision | `ceat:latex-handling-report@2026-10` | A particular saved state of a document. The upload path currently records a `YYYY-MM` version; the target revision identity combines the document ID with its version or immutable revision key |
| Section/passage | `storage-temperature` | A structured source location |
| Chunk | document revision plus ordinal, e.g. `...#0042` | A searchable indexed passage |

Identifiers are machine-readable labels used consistently in packs, graph links, and indexes. They distinguish records even if a human-readable title changes or two records have similar names. Display names and aliases are for people and query matching; they are not reliable record identity.

The storage hierarchy is:

```text
ceat node
  engineering domain
    E-03 catalogue item (responsible role, exposure and purposes)
      latex-handling-report document
        2026-10 revision
          storage-temperature section
            chunk 0042
```

Topics are not required to form a strict tree and do not have to be nested as document folders. A document can be linked to multiple curated topics and concepts. Keep those links as metadata/graph relationships while the document remains stored in its node/domain/catalogue-item pack.

### Topic and concept rules

- One topic belongs to one canonical domain and normally one or more catalogue items.
- A topic may be used by more than one subsidiary, but the ID can have subsidiary-specific membership records.
- A document may mention many concepts and may belong to many topics; this is stored on the document/chunk metadata, not as copied vector collections.
- Topic IDs, concept IDs, and catalogue IDs are controlled by curation and aliases.
- Names and aliases may match many labels, but routing must resolve to stable IDs.
- Cross-subsidiary topic sharing affects routing only after the relevant catalogue responsible roles approve it. It does not grant access to subsidiary content.
- The graph may say that a topic is related to another topic or that a document mentions a concept. It may not authorize the document.
- The central graph stores topic relationships, node scope, and responsible-role metadata; it does not store chunk vectors or document bodies.

For subsidiary catalogue items, the current domain mapping is E → engineering, O → operations, C → commercial, R → research, F → corporate, L → lessons, and M → mesh. Talent has its own pack/domain for roles, skills, and expert context. The shared `Others` node uses the `general` domain. A group concept can connect relevant documents from different node boundaries without merging their content indexes.

### Example: the NeuralMesh latex-spoilage question

This example uses existing synthetic material only. The real-data prerequisites document says that no real company documents have been collected.

```text
Question: Why does latex spoil, and what storage/transport practices may help?
  ├─ concept:latex-pre-coagulation
  ├─ concept:latex-collection-and-transport
  └─ concept:raw-material-storage

Route from graph metadata
  ├─ CEAT node / engineering / E-03
  │    └─ E-03 documents are SUM: search only approved summaries, not full source bodies
  └─ Harrisons Malayalam node / operations / O-05
       ├─ O-05 approved summary documents are searchable in its operations pack
       └─ approved aggregate views are queried through the node; estate/worker base rows
          are not embedded or returned
```

The graph resolves concepts and routes only to nodes/domains that can answer. Each node searches its own per-domain Chroma store and node-local FTS5 index, applies its own O-05/E-03 exposure policy, and returns cited evidence. The orchestrator combines only those returned records. Zensar's delivery packs are not searched for this query unless the graph resolves a relevant concept there. `Others` is searched only where group-shared material is relevant and permitted.

This example also shows why the system must not put every record into a single chunking path: CEAT's E-03 is summary-only; Harrisons O-05 has approved summaries plus live/aggregate views with suppression rules. A vector index can find the explanatory documents, while the aggregate tool handles approved numeric facts. The row-level database stays at Harrisons.

## 4. What to Store

Keep the original source in the corresponding node or its approved source system. The vector database is a derived retrieval index, not the system of record.

### Source/document record

- Stable document ID, node/subsidiary boundary, catalogue item, domain, and topic/concept IDs.
- Title, document kind, language, version, effective date, and lifecycle status (current, superseded, withdrawn).
- Source reference, source checksum, ingestion time, parser/version, and provenance.
- Sensitivity, exposure ceiling, allowed purposes, responsible catalogue role (`owner_role`), and approval state.
- Synthetic/real status. Missing status must be treated conservatively as real.
- Extracted text or a secure pointer to it, retained only where policy permits.
- Stable `source_id`, immutable `revision_id`, and monotonically ordered revision number.
- Raw-source SHA-256 and normalized extracted-content SHA-256.
- Parser, chunker, exposure, and embedding pipeline versions.
- Submission/approval state. A real-data POC upload must not be assumed approved by the catalogue's responsible role merely because it was accepted by the local upload path.

### Chunk record and vector metadata

Each chunk should retain:

- Stable chunk ID; document ID; section/heading path; chunk ordinal; character or page offsets.
- Subsidiary, domain, datapoint, concept/topic IDs, kind, language, and document version.
- Exposure mode, sensitivity, allowed purposes, approval state, and lifecycle status inherited from the source item/document.
- Raw and extracted-content hashes, chunk content hash, source location, embedding model/version, and ingestion pipeline version.
- Search text and vector in the node-local vector store; never copy restricted/gated text into a less-protected index.

Use compact, stable IDs for filtering and joins. Keep large payloads and mutable policy definitions out of vector metadata where possible; resolve policy from the authoritative catalogue and re-check every returned candidate before release.

### Graph/ontology record

Store concepts, aliases, taxonomy relationships, document metadata, catalogue items, node scope, responsible catalogue roles, and provenance in the central graph. Keep document bodies, chunk text, vectors, private expert names, and live values out of the central graph. The graph provides routing and explanation; the corresponding node's vector index provides approximate nearest-neighbour retrieval.

Keep the following NeuralMesh data on its appropriate path rather than treating it as generic searchable prose:

| NeuralMesh data | Store and retrieval path |
|---|---|
| Approved document text | Owning node's document/pack and its local FTS/vector indexes, at the exposure mode the datapoint allows |
| Catalogue, concept, alias, node scope, responsible-role, and approved relationship metadata | Knowledge packs and central metadata graph, used for discovery and routing |
| Restricted or gated source bodies | Node-local source storage only; never included in the group-searchable FTS/vector corpus |
| LIVE expert lookup | Consent-controlled node tool; do not make a vector copy of personal profiles |
| LIVE / aggregate operational values | Allow-listed node query or aggregate view with the configured minimum-group suppression; do not vectorize base rows |
| Snap and Score assets, conditions, and standards | Inspection ontology and approved reference packs; actual inspection/cover state is queried live at the corresponding node where specified |
| Skillmesh roles, required skills, and learning evidence | Talent packs and context tools with the learning/career-mobility purpose checks; employee CV or personal profile text is not a NeuralMesh corpus |
| Uploaded document context graph | The uploaded documents remain in their node/domain packs; their `context_graph` field groups related inputs and their metadata links in the central mesh graph. It is not a new vector partition. |
| JSON-ingested context graph | Its own graph-file/API query path; it is distinct from the central mesh graph and is not automatically vectorized. |

## 5. Physical and Logical Index Design

### Physical partition

1. Preserve subsidiary isolation: each company's content, local source records, FTS rows, and vectors remain in its node boundary. The local POC's shared filesystem is not the target production boundary.
2. Keep a vector collection or equivalent index per subsidiary and broad domain, matching the current pack organization. Retain the separate shared `Others` node and its explicit group-sharing policy.
3. Keep the central mesh graph for metadata and routing, not a central group vector index. A query may fan out to multiple eligible nodes, but each node searches locally.
4. Within each node/domain collection, use metadata filters for catalogue item, concept/topic, language, kind, version/status, and query purpose where supported. Apply equivalent scope to the node's FTS path.
5. Use an approximate-nearest-neighbour index with cosine distance for vector candidates. ANN avoids an exhaustive exact vector comparison against every stored record; node/domain partitioning and pre-filters further reduce the candidate population.

### Partition-selection rule

Retrieval must select indexes before comparing vectors:

```text
Question
  -> canonical topic/concept resolution
  -> named subsidiary resolution, if present
  -> catalogue/datapoint resolution
  -> domain resolution
  -> caller purpose and authorization
  -> minimum eligible (subsidiary, domain) partition list
  -> metadata-filtered FTS/vector search
  -> node policy re-check
  -> evidence ranking and citation
```

Examples:

- CEAT engineering question: search CEAT/engineering only.
- A resolved operations topic: search only the operations store on routed subsidiaries.
- A company name plus topic: search only that subsidiary/domain partition.
- A group-shared topic: search approved `Others` and approved subsidiary partitions, never every unapproved store.
- Unresolved domain: search all eligible domains of the routed node(s), but show the broad fallback in the trace.

The node/domain partition is a capability boundary. Topic and catalogue metadata remain available inside the partition for precise filtering and explainability.

Do not create a separate physical collection for every topic. Too many collections increase build, cache, monitor, backup, and routing costs. Use controlled metadata filters after selecting the minimum node/domain collection.

Every chunk stored in a node/domain Chroma collection must carry filterable fields:

```text
node_id
domain_id
datapoint_id
topic_ids
concept_ids
document_id
revision_id
chunk_id
section_path
page_number
chunk_ordinal
content_hash
exposure_mode
sensitivity
allowed_purposes
approval_state
lifecycle_status
embedding_model
pipeline_version
```

For exact Chroma support, apply the fields that the configured backend supports as pre-filters. Apply the remaining scope in the node's FTS/document-record step before release. This is a metadata-scoped search, not a silent broad-vector search.

The implementation mapping is:

- `app/config/nodes.yaml` defines the node ownership boundary.
- `app/knowledge/packgen.py` assembles one pack per node/domain and one FTS index at `<node>/index.db`.
- `app/knowledge/vector_index.py` opens one Chroma collection under the affected pack's `build/chroma` directory.
- `app/mcp_nodes/knowledge_view.py` executes node-local FTS, vector, and concept retrieval.
- `app/services/neuralmesh.py` performs graph resolution and routes eligible nodes/domains.

For a future hosted vector service, preserve one logical tenant boundary per company and domain, with node-owned credentials and metadata filters. A hosted service must not silently centralize vectors across company networks. The choice of backend must follow deployment, residency, and security requirements; this plan does not require migrating away from the existing embedded Chroma implementation.

### Separate indexes that serve different jobs

- **Vector ANN:** semantic similarity over allowed text chunks.
- **FTS/BM25 keyword index:** exact terms, identifiers, codes, names, and numbers.
- **Ontology/graph index:** resolve aliases, domain membership, ownership, and approved cross-company links.
- **Optional structured index:** typed values and dates for numeric/table queries; do not rely on embeddings for exact calculations.

These are complementary retrieval paths, not copies of a universal index. Apply the same node, domain, and policy scope to each path.

## 6. Chunking and Embedding Rules

Chunk by document structure first, not by an arbitrary character count, and honor the NeuralMesh datapoint's exposure mode before building either index:

1. Extract text while preserving headings, paragraphs, lists, table boundaries, page numbers, and source locations. Route scanned PDFs through approved OCR or refuse them with a clear reason.
2. Split on semantic sections and paragraphs. Keep a heading path with each chunk so the passage remains understandable out of context.
3. For RAG items, target a token range below the embedder's effective input limit. Keep a small, configurable overlap only where it improves boundary recall; do not split sentences or numeric values simply to meet a character count.
4. For tables and CSVs, index meaningful row groups with column headers repeated in the chunk; retain typed columns separately when exact filtering or aggregation is needed.
5. For structured JSON, preserve object paths and field names; do not flatten unrelated objects into one passage.
6. For SUM items, index only the summary approved by the catalogue's responsible role; do not create chunks from the private full body. For MD items, index only the permitted title/metadata. For LIVE items, use the node's approved lookup or aggregate tool and do not create a document vector.
7. Store one vector per coherent RAG passage (or table-row group), not one vector per file and not a vector for every tiny sentence. Keep policy metadata and canary/leak checks as part of build validation.
8. Record the embedding model and version. Re-embed deliberately when the model changes; do not mix incompatible vector spaces in one collection.

The current embedder is `all-MiniLM-L6-v2` through ONNX Runtime, with 384-dimensional vectors and tokenizer truncation at 256 tokens. The pack currently targets 600-character chunks with 0-character overlap. These are baseline implementation values, not approved production targets.

Before changing them, run a controlled comparison on representative approved files and the existing golden/reworded query set. The test matrix must include structural paragraph splitting, configurable overlap, table/CSV row grouping, and JSON object-path preservation. Record retrieval hit rate, source/citation correctness, chunk count, index size, build time, and latency. Set the production target from that evidence, not from a character count alone.

## 7. Ingestion Pipeline

```text
Approved source / upload
  -> authenticate writer and identify the target node, stable source ID, catalogue item, and data class
  -> validate file format, size, source rights, catalogue placement, and sharing ceiling
  -> calculate raw SHA-256 and normalized extracted-content SHA-256
  -> compare source/revision/pipeline fingerprints; report unchanged and stop before rebuild
  -> node-local quarantine; pending review where the real-data workflow requires it
  -> extract structure and text; OCR only when approved
  -> assign kind, language, effective/version date, node, domain, catalogue item, topic IDs, and concept IDs
  -> curators verify new/ambiguous topics; unknown topics are held for review instead of guessed
  -> the catalogue's responsible role confirms item, concepts, summary/exposure ceiling, purpose, and sharing
  -> scan/redact or refuse prohibited personal, restricted, or third-party content
  -> produce document/revision metadata and exposure-appropriate structural chunks
  -> attach stable chunk IDs, section/page offsets, content hashes, concept/topic IDs, and pipeline metadata
  -> validate pack schema, ontology links, ownership, references, policy, and canaries
  -> add only changed/revised FTS and Chroma rows in the already-selected node/domain partition
  -> smoke-test search, evidence citations, policy decisions, and expected graph export
  -> publish pack + FTS + vectors as one immutable generation; export only approved topic/document metadata
  -> audit content-free decisions; monitor freshness, latency, quality, and removals
```

Today, uploads in the local development POC write into the node's data-pack folders and rebuild the affected pack. For the intended separate-network NeuralMesh architecture, ingestion and index construction should run inside the node that holds the data, through its node interface; the central API must not write directly into another company's folder. The pack, FTS index, and Chroma collection should be built as one immutable generation and switched atomically, addressing the publication gap identified in the architecture review.

Ingestion must be idempotent: the same stable source identity, raw/extracted checksum, placement, exposure, and pipeline version must create no duplicate document or vector. A changed source creates or supersedes a revision, replaces only affected chunks, and preserves an audit trail. A failed validation or publication leaves the previous published generation usable.

The three current ingestion paths have distinct contracts:

| Path | Current behavior | Required lifecycle alignment |
|---|---|---|
| File/batch upload | `uploads.py` extracts text and creates an accepted contribution; `upload_batch.py` calculates file SHA-256 and deduplicates matching batch uploads. | Resolve stable source/revision identity, compare raw/extracted/pipeline hashes, review real or sensitive uploads, and rebuild affected node/domain only when needed. |
| Knowledge-pack import | `context_import.py` validates and imports a canonical pack through node-authorized context contracts. | Preserve canonical pack/import SHA-256, source/document revision, and source-free audit history; never let an import expand ownership or ceiling. |
| Context-graph JSON | `context_graph_ingest.py` canonicalizes and hashes graph JSON, supports create/replace/checked-only/correct/drop, and stores graph JSON separately. | Treat graph JSON as graph state, not document text. Keep sensitivity/synthetic/sharing fields and never broaden document-vector access through graph membership. |

Real-data review by the catalogue's responsible role and corporate identity are prerequisites for loading real internal content. The current local upload flow accepts local POC uploads as development contributions; it is not that production approval workflow. Upload records currently carry `synthetic: false` by default unless the caller marks them invented, so missing real/synthetic status must fail closed.

### Revision and change rules

- SHA-256 of raw file bytes is the exact-source fingerprint. It detects a changed PDF, office file, or payload even when extracted text is identical.
- SHA-256 of normalized extracted text is a second fingerprint for indexing decisions. It must be combined with parser and pipeline versions.
- A raw or extracted change creates a new immutable source revision or an explicit supersession relationship. Normal retrieval defaults to active revisions.
- Rebuild and embedding decisions compare the relevant source, text, chunk, placement, exposure, concept, and pipeline values. Re-ingesting an unchanged source writes no duplicate revision or chunks.
- A parser, chunker, exposure-rule, graph-ontology, or embedding-model migration is a pipeline change and may require reprocessing even when source bytes are unchanged.
- A source is withdrawn only after a complete successful scan or removal confirmed by the catalogue's responsible role. A partial or failed scan must not infer removal.
- A hierarchy, node-scope, or sharing correction is a deliberate administrative action and must be audited. It must not silently move content across subsidiary boundaries.
- Topic or concept assignment changes do not move the source vector to a new collection unless its domain or node scope changes. The source remains in the existing node/domain partition and metadata is updated in place or by revision.

### Immutable publication

The target publication unit is a staged node/domain generation containing the validated pack, FTS rows, exposure-approved Chroma vectors, and graph-metadata delta. Publication must proceed in this order:

1. Build and validate the staged pack and source lineage.
2. Build staged FTS rows and staged Chroma vectors.
3. Run canary, leak, policy, citation, and representative retrieval smoke checks.
4. Build the approved central graph-metadata delta; do not include document bodies or private fields.
5. Switch the generation pointer or atomically rename the generation directory.
6. Refresh node-local knowledge and central graph metadata.
7. Retain the previous generation for rollback and explicit historical reads.

The current POC is close for a successful rebuild, but not atomic: `rebuild_domain_pack` replaces `pack.json`, rewrites FTS rows, and incrementally updates Chroma. A staged implementation must prevent a failed vector or graph step from leaving an advertised pack that references missing or inconsistent index state. No central process may publish directly into another subsidiary's network in production.

### Ontology curation controls

- Prefer controlled IDs and aliases over free-text-only topic labels.
- Keep each concept in one canonical place; merge duplicates through reviewed aliases or `SAME_AS` relationships.
- Mark the broader/narrower and related relationships explicitly, without using a tree where the domain is naturally a graph.
- Keep core types in the core ontology and domain-specific types/edge signatures in domain rules such as `inspection.yaml`. Application ontology entries, including Snap and Score's, remain proposed until the relevant owners approve them.
- Require a human curator or the relevant catalogue responsible roles to approve new canonical concepts and cross-company links. Cross-company relationships are usable for routing only under NeuralMesh's approval rules.
- Use a distinct domain ID and catalogue mapping for each subject. Do not map unrelated content to a shared topic just to increase recall; use explicit aliases and reviewed `RELATED_TO`/`BROADER` links where justified.

## 8. Retrieval Pipeline

1. The central resolver maps question phrases to group concepts, aliases, explicitly named subsidiaries, and domain hints. The central graph contains metadata and routing relationships only.
2. The route step selects eligible subsidiary nodes and their domains. If resolution is uncertain, make the fallback visible; do not silently claim that every node was searched.
3. The orchestrator fans out only to those nodes (and the shared `Others` node where relevant). It sends the query, purpose, and user-scoped node credentials, not private source records.
4. Each node authorizes the caller, searches its own FTS5 index and only the eligible domain's Chroma store(s), and applies the datapoint exposure policy. FTS must enforce domain and, where available, datapoint/lifecycle scope before BM25 top-k. It must not retrieve 30 node-wide matches and filter domains afterward.
5. The node combines keyword, vector, and routed-concept rankings with reciprocal-rank fusion, then returns policy-approved evidence records. Live aggregates and expert/inspection lookups use their node tools, not document-vector search.
6. The central scope step selects the bounded document set (currently top 12, round-robin by node rank; re-ranking demotes but does not drop), then expands through approved links, summaries, and aggregate facts under their separate policies.
7. Build the context within the configured budget, answer from evidence, and run the existing code checks. Keep citations, node status, withheld reasons, and trace information visible.
8. Cache only by a key that includes caller identity, purpose, evidence identity, node/domain, document revision, exposure mode, and the policy/model generation that produced the answer. Never treat a vector score, graph link, or cached answer as authorization.

This follows NeuralMesh's existing `resolve -> route -> fan_out -> scope -> expand -> build -> answer -> check` flow. The target change is to reduce and accurately constrain work before candidate selection, without moving the node's policy enforcement to the centre.

## 9. NeuralMesh Integration Boundaries

NeuralMesh serves several related but distinct consumers. Reuse its versioned graph/evidence contracts and context tools; do not combine all consumer data into a single text index.

| NeuralMesh area | Ontology/data | Retrieval boundary |
|---|---|---|
| Cross-subsidiary knowledge mesh | Core concepts, subsidiary/domain packs, documents, datapoints, links approved by responsible catalogue roles | Route centrally by metadata; search only selected node/domain stores; node returns policy-approved evidence |
| Knowledge contribution and Context Graph page | Uploaded source documents, catalogue item, concepts, named context graph | Build in the corresponding node's domain pack; context graph is a grouping/graph view, not an independent vector partition |
| Skillmesh context | Roles, required skills, study sources, consented expert discovery | Talent packs and purpose-aware context tools; expert identities remain consent-controlled at nodes |
| Snap and Score | Assets, conditions, views, grade scales, standards and inspection ontology | Static ontology/reference material follows its node/domain pack; live inspection or cover state is queried through the corresponding node and is not embedded |
| Group/shared inputs | `Others` node and group-owned vocabulary or guidance | Separate shared-node index with explicit group-sharing rules; do not use it as a shortcut for subsidiary content |

Any later application may call NeuralMesh's context contract, but its own transactional records and ontology are not automatically part of the NeuralMesh knowledge corpus. The application registry, ontology ownership rules, and node policy determine what it may send or read.

## 10. Phased Work Plan

| Phase | Work | Exit evidence |
|---|---|---|
| 0. Baseline NeuralMesh | Record per-node/domain pack, FTS row, chunk, and vector counts; measure route fan-out, ingest/build duration, per-node retrieval latency, recall/ranking, citation quality, and policy outcomes. Include synthetic golden, labelled, and reworded questions. | Reproducible synthetic baseline by node/domain with source, row, chunk, vector, latency, and policy failure reports. |
| 1. Revision and metadata contract | Add stable source ID, document/revision ID, raw/extracted/pipeline hashes, lifecycle, source location, chunk ordinal, concept IDs, language, and policy fields. Preserve existing month versions and `supersedes` relationships during migration. | Validated fixtures prove unchanged, changed, superseded, withdrawn, duplicate, failed, and rolled-back ingestion behavior. |
| 2. Scoped retrieval | Apply domain/datapoint/lifecycle scope before FTS top-k; retain per-domain vector stores; re-authorize every candidate; cap fan-out with explicit fallback traces. | Tests prove irrelevant domains cannot crowd scoped keyword results and unrelated nodes are not called for a resolved query. |
| 3. Chunking and atomic publication | Compare structural chunking against the 600-character/no-overlap baseline; respect RAG/SUM/MD/LIVE modes; stage pack, FTS, Chroma, and graph metadata as one immutable generation. | Non-regressed or improved retrieval, complete citations, no canary/policy regressions, and verified rollback from staged publication failures. |
| 4. Governed node pilot | After approval by the relevant catalogue responsible role and production controls, pilot one low-risk node/domain. Run synthetic replay first, then load real documents only after catalogue, sharing, rights, identity, and node-local ingestion approval. | Responsible-role sign-off, source-to-chunk lineage, tested update/removal, zero cross-subsidiary leakage, and recorded source-free audit decisions. |
| 5. Rollout across NeuralMesh | Expand by company/domain; separately validate shared `Others`, talent, live aggregates, and inspection flows. Monitor generation, graph freshness, quality, latency, and withdrawal. | Per-node/domain readiness sign-off and ongoing quality/latency reporting. |

No phase assumes a specific real document has been collected. The public-source options and the required company decisions are recorded in `RPG_NeuralMesh_Data_Prerequisites_and_Public_Sources.md`.

## 11. Acceptance Criteria

- A query scoped to one subsidiary cannot return another subsidiary's non-shared content.
- A query with a resolved domain searches only that domain's eligible pack indexes on selected nodes; broad fallback and every fan-out node are visible in the trace.
- Domain and topic filters are applied before candidate ranking, not only after a top-k list has already been selected.
- Every returned chunk is linked to a source document, location, version, catalogue item, and approved concepts.
- No gated or prohibited text is present in group-searchable FTS/vector indexes; every result is re-authorized at the node that holds the data.
- `SUM`, `MD`, and `LIVE` behavior is preserved: approved summaries, permitted metadata, and node-side live/aggregate calls are not confused with RAG body chunks.
- Cross-company graph relationships affect routing only when their NeuralMesh approval requirements are met; context-graph membership does not broaden access.
- Re-ingesting an unchanged source is idempotent: no duplicate revision or chunk is created and no unnecessary embedding/rebuild occurs.
- A changed source creates or supersedes a revision and replaces only affected chunk IDs. A failed build or scan leaves the previous active generation unchanged.
- Partial or failed source scans never infer removals. Withdrawals are explicit and confirmed by the relevant catalogue responsible role or a complete scan.
- Retrieval quality is measured against a versioned test set, and latency is measured by stage and partition count. Improvement thresholds are set from the Phase 0 baseline, not guessed in advance.
- The staged pack, FTS rows, Chroma vectors, and central graph metadata represent the same published generation. A rollback restores all of them together.
- A resolved subsidiary/domain/topic query searches only its minimum eligible partitions. An unrelated subsidiary/domain partition is not called or vector-compared.
- A topic query uses canonical topic IDs and controlled aliases; free-text topic guesses are visible as unresolved or broad fallback, not silent authorization.
- Same-named topics on CEAT and Zensar remain separate source records and only the routed node's partition is searched.

## 12. Related Repository Material

- `app/knowledge/packgen.py` — pack generation, current chunking, and per-domain build flow.
- `app/knowledge/vector_index.py` — current embedded Chroma collection and vector metadata.
- `app/mcp_nodes/knowledge_view.py` — FTS5/vector/concept retrieval and rank fusion.
- `app/services/neuralmesh.py` — concept and subsidiary routing.
- `app/config/graph/core.yaml` — graph ontology rules.
- `app/config/graph/inspection.yaml` — Snap and Score inspection ontology rules.
- `app/config/nodes.yaml` — registered subsidiary nodes and the shared `Others` node.
- `app/knowledge/knowledge-pack.schema.json` — knowledge-pack contract.
- `app/services/uploads.py` and `app/services/upload_batch.py` — file and batch contribution intake; local SHA-256 and deduplication behavior.
- `app/services/context_import.py` — canonical knowledge-pack import and validation.
- `app/services/context_graph_ingest.py` — distinct graph-JSON intake and lifecycle path.
- `app/knowledge/embedder.py` — ONNX MiniLM embedding, 384 dimensions, and 256-token tokenizer truncation.
- `planning_docs/RPG_NeuralMesh_Context_Graph_Platform_Plan.md` — core/domain graph layers, live lookups, and ownership model.
- `planning_docs/RPG_NeuralMesh_Real_Data_and_Use_Case_Improvement_Plan.md` — real-data governance and production-readiness gaps.
- `planning_docs/RPG_NeuralMesh_Knowledge_Contribution_and_Graph_Search_Plan.md` — contribution, review, and pack rebuild path.
