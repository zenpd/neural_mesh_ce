# RPG NeuralMesh: Current Architecture, Key Issues, and Updated Improvement Plan

**Purpose:** A clear overview of how RPG NeuralMesh runs today, the bugs and design gaps identified after recent topic-indexing and upload-versioning updates, the target architecture flow, and a practical step-by-step improvement plan.

---

## 1. How the Current Platform Runs

RPG NeuralMesh follows a federated design: **each company owns and stores its own documents, search indexes, and access policies inside its own node**. The central services route questions and assemble verified answers using **metadata only**—document bodies and private data never live centrally.

### How Data Storage & Partitioning Work Today
 
* **Partitioned locally by Company + Domain:**
  * Each of the **8 nodes** (7 operating companies plus the shared `Others` node) runs independently with its own local keyword database.
  * Inside each node, content is organized into **knowledge domains** (`engineering`, `operations`, `commercial`, `research`, `corporate`, `lessons`, `talent`, `mesh`, and `general` for shared items).
  * Each domain maintains its own separate local vector store—keeping every company and domain isolated locally without a shared sharded database cluster.
* **Exposure levels protect sensitive material:**
  * **Full Text (RAG):** Approved passages split into searchable chunks.
  * **Summary Only (SUM):** Only the owner-approved summary leaves the company node.
  * **Metadata Only (MD):** Restricted or never-leave items only report title and policy refusal reason.
  * **Live Views (LIVE):** Never vectorized; queried live from operational databases at group aggregate level.

### How a Question Flows Today (7 Steps)

1. **Resolve:** Strip any emails or phone numbers from the question, then match phrases against shared group concepts, skills, curated company topics, and company names.
2. **Route:** Walk approved graph links to pick only the relevant companies and domains. If nothing matches, use the question classifier or default to the asker's own company.
3. **Fan Out:** Send the query and short-lived node tokens only to the selected nodes in parallel. Each node enforces its own access rules, searches both keyword and vector indexes, and merges results.
4. **Scope:** Remove any prompt-injection phrases, select the top documents fairly across companies, and run an optional relevance re-ranker.
5. **Expand:** Attach approved cross-company judgement links (supporting, conflicting, or gap-filling relationships) and live operational figures.
6. **Build Answer:** Fit evidence within the prompt size budget, select an allowed AI model based on sensitivity and real-vs-demo status, generate the answer, and run **7 automated safety checks** (citations on every sentence, no leaked markers, no withheld content, both sides of conflicts shown, max 10 sentences, no contact details).
7. **Assemble:** Return the checked answer (or clear reason if withheld), source cards, policy decisions, and step timings.

---

## 2. What Needs to Change and Why (Current Issues)

Recent updates introduced curated domain **Topics** and optional **Source ID versioning**. While the direction is right, testing and code review uncovered critical gaps that affect accuracy, upload reliability, and data governance.

### A. Key Application Issues Found

| Area | What Happens Today | Why It Is a Problem |
|---|---|---|
| **1. Cross-company & upload search drops results** | When a query matches a single company's topic phrase (for example, a CEAT topic), the orchestrator sends that **CEAT-only** topic filter to **all** routed companies. Uploaded documents also never receive topic tags. | Other companies (such as Harrisons) have no documents with CEAT's topic ID and return **zero results**. Newly uploaded files are also hidden whenever a topic phrase matches. |
| **2. New uploads can vanish from keyword search** | During a file upload rebuild, the document catalog updates *before* the keyword database finishes updating, and the node reload watcher does not track keyword database changes. | If the company node reloads between the two steps, the new upload is missing from the active keyword filter list and becomes invisible to keyword searches. |
| **3. Deleting an old document version crashes** | When Version 2 replaces Version 1, deleting Version 1 marks it removed first and then checks pack integrity. The checker sees Version 2 still pointing to the missing Version 1 and fails. | Admins cannot delete old document versions cleanly, and the old record is left in an inconsistent half-deleted state. |
| **4. Manual Source ID versioning is error-prone** | Versioning only works if the uploader remembers to manually type the exact same optional Source ID every time. Leaving it blank disables versioning; changing it creates a separate unlinked document. Batch uploads have no versioning at all. | Real users mistype or forget IDs, creating duplicate documents across uploads instead of clean revision chains. |
| **5. Raw-bytes-only hashing & month-only dates** | Deduplication compares only raw file bytes (no hash of the cleaned extracted text, page, or chunk) and restricts version dates to Year-Month (`YYYY-MM`). | Re-saving an identical PDF creates an unnecessary duplicate version; edits in the same month share identical version strings; updating only title or tags is ignored; and editing 1 paragraph of a 50-page document re-embeds all 50 pages. |
| **6. Comparison questions hide current policies** | Asking *"Compare the old version with the current policy"* triggers a keyword rule (`"old version"`) that restricts search to **old documents only**. | Users comparing old and current guidance lose visibility into the current active document. |
| **7. Stale answer cache & incomplete UI/test wiring** | The answer cache does not include text hashes, revision status, or topics. The Ask screen labels concepts as topics, preview routing ignores topics, automated test transports skip topic parameters, deleted topics stay in the central graph, and several existing uploads lack or have mismatched real-vs-demo flags. | Editing a file within the same month can return an old cached answer; test runs give false confidence; and synthetic uploads without the flag trigger real-data restrictions. |

### B. What to Avoid from the Earlier Indexing Proposal

1. **Mixing Concepts and Topics:** The earlier proposal blurs group-wide **Concepts** with company-owned **Topics**, even though platform rules strictly isolate Topics inside a single company and domain.
2. **Storing changing permissions in vectors:** It advises against placing mutable policy rules in vectors, while still asking every vector chunk to carry allowed purposes, sensitivity, and approval state—which go stale whenever approvals change. Enforce access rules live at the node instead.
3. **Relying on month-only (`document@YYYY-MM`) keys:** Multiple updates within one month collide without monotonic revision numbers and full `YYYY-MM-DD` dates.

---

## 3. Updated Target Architecture & Flows

### Clear Roles: Concept vs Topic vs Context Graph

| Structure | Ownership | Role in NeuralMesh |
|---|---|---|
| **Concept** | Group-wide (shared vocabulary) | Connects common ideas across companies (for cross-subsidiary discovery and routing). |
| **Topic** | Owned by **one** company & domain | Narrows retrieval inside that company's domain (while documents and Concepts handle cross-company discovery). |
| **Context Graph** | Grouping of related uploads or JSON graph | Organizes related inputs for viewing and graph exploration—**never** creates a separate vector store. |

### Target Platform Architecture (With Required Fixes)

*Left: users, apps, and owners with guided upload and version controls. Middle: central services with per-company topic scoping, dual file/text hashing, and version-aware caching. Right: company nodes with synced keyword scope tables, built local vector stores, and chunk-hash vector reuse.*

```text
                         ┌──────────────────────────┐
                         │    NeuralMesh Central    │
                         │  Required Fixes Target   │
┌───────────────────┐    │ ┌──────────────────────┐ │
│       People      │    │ │    Pages (Web UI)    │ │
├───────────────────┤    │ ├──────────────────────┤ │
│ 7 firms use UI;   │    │ │ New vs Update picker │ │
│ New vs Update doc │--->│ │ (no manual IDs),     │ │
│ picker, Concept   │    │ │ Concept vs Topic UI, │ │
│ vs Topic & scope: │<---│ │ routing preview +    │ │
│ Current/Old/All   │    │ │ Current/Old/All mode │ │
└───────────────────┘    │ └──────────────────────┘ │
                         │            ↓             │
┌───────────────────┐    │ ┌──────────────────────┐ │
│    Applications   │    │ │    API & Gateway     │ │
├───────────────────┤    │ ├──────────────────────┤ │
│ Token API & MCP   │--->│ │ 58 routes (8000) +   │ │
│ calls pass topic  │    │ │ 14 MCP tools (8100); │ │
│ & history mode.   │<---│ │ pass topics, history │ │
│ SkillForge,       │    │ │ & external sync IDs  │ │
│ Snap and Score    │    │ └──────────────────────┘ │
└───────────────────┘    │            ↓             │
                         │ ┌──────────────────────┐ │    ┌───────────────────┐
                         │ │ Orchestrator & Cache │ │    │    8 Mesh Nodes   │
                         │ ├──────────────────────┤ │    ├───────────────────┤
                         │ │ Scope topics per     │ │    │ Ports 8101-8108   │
                         │ │ owner node; boost    │ │--->│ 7 firms + Others  │
                         │ │ hints; cache by text │ │    │ 9 tools per node  │
                         │ │ hash, topics, rev &  │ │<---│ Check policy per  │
                         │ │ policy state         │ │    │ item; reload only │
                         │ └──────────────────────┘ │    │ after pack and    │
                         │                          │    │ index sync finish │
                         │ ┌──────────────────────┐ │    └───────────────────┘
                         │ │     Smart Ingest     │ │             ↑ ↓
                         │ ├──────────────────────┤ │    ┌───────────────────┐
                         │ │ Raw + clean text     │ │    │   Each Node Data  │
                         │ │ hashes; full dates:  │ │    ├───────────────────┤
                         │ │ Skip, Meta, Rev N+1; │ │--->│ Domain packs &    │
                         │ │ tag upload topics,   │ │    │ local vectors;    │
                         │ │ batch & safe delete  │ │    │ scope & keyword   │
                         │ └──────────────────────┘ │    │ rows stay synced; │
┌───────────────────┐    │            ↓             │    │ chunk-hash reuse  │
│   Company Owners  │    │ ┌──────────────────────┐ │    │ (embed diffs      │
├───────────────────┤    │ │    Central Graph     │ │    │ only); no perms   │
│ Approve access    │    │ ├──────────────────────┤ │    │ in vectors;       │
│ grants, context   │--->│ │ Shared Concepts,     │ │<---│ grants & audit    │
│ links & expert    │    │ │ per-node Topics;     │ │    └───────────────────┘
│ intros on their   │<---│ │ retire deleted       │ │
│ own node.         │    │ │ topics; meta only    │ │
└───────────────────┘    │ └──────────────────────┘ │    ┌───────────────────┐
                         │ ┌──────────────────────┐ │    │   Model Backend   │
                         │ │Policy, Flags & Audit │ │    ├───────────────────┤
                         │ ├──────────────────────┤ │    │ Local embedder    │
                         │ │ Fix demo/real flags; │ │--->│ (384-dim); Cloud  │
                         │ │ 7 checks, budgets,   │ │<---│ AI (dev), Private │
                         │ │ leak checks &        │ │    │ AI or Stand-in    │
                         │ │ content-free audit   │ │    │ (port 11435)      │
                         │ └──────────────────────┘ │    └───────────────────┘
                         └──────────────────────────┘
```

### Updated End-to-End Target Flow

```text
┌─────────────────────┐    ┌──────────────────────┐    ┌─────────────────────┐
│   1. Smart Upload   │    │  2. Safe Node Build  │    │   3. Scoped Search  │
├─────────────────────┤    ├──────────────────────┤    ├─────────────────────┤
│ Pick New vs Update  │    │ Chunk-hash reuse:    │    │ Concepts shared;    │
│ doc from a list     │    │ - Copy unchanged     │    │ topics per company  │
│ (no manual IDs)     │    │   chunk vectors      │    │                     │
│                     │    │ - Embed diffs only   │    │ Route & filter:     │
│ Dual file + text    │    │                      │    │ - Never cross-apply │
│ hash (YYYY-MM-DD):  │    │ Build & sync:        │    │   company topics    │
│ - Exact -> Skip     │--->│ - Sync scope +       │--->│ - Boost hints; hard │
│ - Meta  -> In-place │    │   keyword rows       │    │   filter if asked   │
│ - Text  -> Rev N+1  │    │   during pack build  │    │ - Explicit Current, │
│                     │    │ - Build vectors on   │    │   Old, or All scope │
│ Tag upload topics;  │    │   every node         │    │                     │
│ version batches;    │    │ - Reload node only   │    │ Cache key includes  │
│ safe delete relink  │    │   after sync ends    │    │ text & topic hashes │
└─────────────────────┘    └──────────────────────┘    └─────────────────────┘
```

### Target Document Versioning & Hashing Rules

1. **System-managed version identity (replacing manual Source ID entry):**
   * For manual uploads, replace the optional Source ID text box with a clear **"New document"** vs **"Update existing document"** picker, backed by automatic duplicate checks. Reserve external Source ID tracking only for automated connectors.
2. **Dual hashing (Raw File Bytes + Cleaned Text):**
   * **Identical file bytes + identical metadata:** Return unchanged immediately (skip rebuild and AI extraction).
   * **Different file bytes, identical cleaned text:** Update title, tags, or metadata in-place without creating a duplicate version or re-embedding vectors.
   * **Changed cleaned text:** Create monotonic Revision N+1, mark Revision N as superseded, and copy existing vectors for unchanged chunks via chunk-level content hashes.
3. **Full dates and deletion safety:**
   * Support full `YYYY-MM-DD` dates alongside monotonic revision numbers (counting across deleted versions so numbers never repeat).
   * When deleting an older revision, relink or clear the newer revision's replacement reference before validating the pack, and roll back the upload status if validation fails.

---

## 4. Phased Implementation Plan (Required Changes Only)

### Phase 1 — Fix Topic Scoping, Sync Bugs, Safe Deletes & Demo Data
* **Scope Topics per company node:** Send routed Topics strictly to the company that owns them so one company's Topic never hides another company's documents; treat phrase-matched Topics as a ranking boost unless explicitly filtered.
* **Assign Topics & fix UI/preview/tests:** Allow assigning curated Topics to uploaded documents; label Concepts separately from Topics on the Ask page; include Topics in routing previews and automated test transports.
* **Fix keyword index sync & Topic retirement:** Write search scope tables together with pack rebuilds; watch keyword database timestamps so nodes reload only after keyword rows sync; include Topics in node-export retirement rules so deleted Topics are retired from the central graph.
* **Fix safe version deletion:** Relink or clear replacement pointers on newer versions before deleting an old revision, with full rollback on failure.
* **Verify real-vs-demo flags & build vector stores:** Audit existing uploads (fixing missing flags and demo seed files marked as real data) and build all missing local vector stores.

### Phase 2 — Guided Versioning, Dual Hashing & Chunk Vector Reuse
* **Guided upload picker & batch versioning:** Replace free-text Source ID entry with a **New vs Update existing document** list for users, and add revision handling to batch uploads instead of refusing repeated documents.
* **Dual hashes & full dates:** Store raw-file and cleaned-text hashes alongside `YYYY-MM-DD` dates and monotonic revision numbers (`Skip` -> `Metadata update` -> `Revision N+1`).
* **Chunk-level vector reuse:** Key embedding cache lookups by chunk content hash so partial document edits reuse existing vectors across revisions and embed only changed chunks.

### Phase 3 — Comparison Queries & Version-Aware Cache Safety
* **Explicit history scope selector:** Replace the keyword-only `"old version"` heuristic (which blocks current documents during comparisons) with an explicit `Current / Old / All` option across UI and API.
* **Hash- & version-aware answer cache:** Include cleaned text hash, active Topic filters, revision state, and policy state in answer cache keys so updated documents never serve stale cached answers.

---

## 5. Acceptance Criteria (Definition of Done)

* **Cross-company & upload search works:** Multi-company questions return valid evidence from every eligible company, uploads can be found under Topics immediately after upload, and nodes never serve incomplete keyword scope indexes.
* **Reliable versioning & chunk reuse:** Re-uploading an unchanged file skips rebuilding; re-saving with unchanged text updates metadata without re-embedding; partial edits re-embed only changed chunks; deleting an old revision leaves current revisions intact.
* **Accurate history & fresh cache:** Comparison queries can search both active and older revisions together, and updated documents never return stale cached answers.
* **Automated tests & leak checks pass:** All test suites pass with Topics enabled, real-vs-demo flags are verified accurately, and all local vector stores are built cleanly.
