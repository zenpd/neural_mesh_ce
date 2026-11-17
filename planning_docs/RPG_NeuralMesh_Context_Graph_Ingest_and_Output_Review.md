# RPG NeuralMesh: Review of the Context Graph Ingest and the Output Mapping

Review date: 13 November 2026. Working tree after commit `54ba905`, API running on `config/model_policy.dev-llm.json`.

## Verdict

Reading the text with a model was the missing piece, and it is now in place. On the three real graphs the model found the things a reader looks for: systems, roles, teams, forms, and who approves or raises what. Code alone had found a named relation in none of the 43 links it read from the same documents.

The split the code uses is the right one and should stay: **the model proposes, and code keeps only what the text holds.** An entity is kept only when its name is in the text. A link is kept only when its evidence sentence is in the text word for word and names both ends.

Four things now hold the graphs back. None of them is the model's reading:

| # | What holds the graph back | Measured on the Onboarding graph |
|---|---|---|
| 1 | The graph falls into separate pieces, because nothing joins a model entity to its document or to a topic | 181 nodes in 34 separate pieces |
| 2 | The topics still come from a phrase match against a vocabulary written for plants and projects | 29 of 70 topic matches are "every word appears somewhere in the text" |
| 3 | The model invents a new relation name for almost every second link | 54 relation names for 115 links |
| 4 | Every model link waits for a person | 137 of 226 links wait for review |

The output has a fifth problem: one graph leaves the application in three different JSON shapes.

## What Was Measured

All figures are read from the stored extraction files and from the running API on 13 November.

| Measure | Onboarding AI Buddy Doc | Meeting transcripts app | Tyre Analysis |
|---|---|---|---|
| Inputs, all real | 3 | 16 | 6 |
| Characters of text | 320,797 | 211,823 | 30,908 |
| Entities kept | 142 (139 by the model, 3 by code) | 143 (60 by the model, 83 statements by code) | 28 (all by the model) |
| Entity types | 23 | 28 | 8 |
| Links by the model | 115 | 47 | 15 |
| Relation names in those links | 54 | 32 | 5 |
| Model links that touch a vocabulary topic | 0 | 0 | 0 |
| Links by code | 25 (22 "related to") | 142 (121 for statements, 21 "related to") | 10 (all "related to") |
| Links that wait for a person | 137 | 189 | 25 |

The model audit holds 339 calls of the extract step and 20 of the describe step on Claude Sonnet 5.5, the last at 11:20 UTC on 13 November.

## What Is Good and Should Stay

| # | What | Why it is good |
|---|---|---|
| 1 | The check of every model entity and link against the text | A link cannot be invented. Each one carries the sentence it stands on |
| 2 | The rule "never list a person", with entities of type Person dropped by code | A role or a team is an entity, a person is not |
| 3 | One extraction file for each document, written apart from the upload record | The extraction can be made again without touching the upload, the pack or the index |
| 4 | A person's approve or reject is kept when the extraction is made again | Review work is not lost |
| 5 | The model gate reads the item's sensitivity and the real or invented mark of the upload | Outside development a cloud model is refused whatever the policy file says |
| 6 | The description written by the model from the graph's own facts | The Onboarding description names OneRPG, ZenFusion, the Reporting Manager and the kinds of question the graph answers. A reader and the Ask routing can both use it |
| 7 | The graph API reads an uploaded graph through the same access rules as the page | The page and the API cannot disagree on what a caller may see |

## Findings on the Ingest

| # | Finding | Evidence | Suggestion | Priority |
|---|---|---|---|---|
| 1 | A model entity is joined only to other model entities. No link runs from the document to an entity it names, and no model link ends on a topic | 0 model links touch a topic on all three graphs. The Onboarding view has 34 separate pieces, the two largest with 62 and 42 nodes | Write a "mentions" link from the document to every entity kept from it. Ask the model which topic each entity belongs to, from the list it is given | Now |
| 2 | Topics are matched by phrase against the group vocabulary. The third match rule accepts a topic when every word of its name appears anywhere in the text | An HR manual of 124,721 characters is linked to 23 topics, among them "Acquisition integration", "Batch record practice" and "AI-assisted delivery" | Remove the "every word somewhere" rule. For a long text, require the phrase, or the model's confirmation | Now |
| 3 | The model's choice of topics is thrown away at save. The form asks the model which candidate topics are main topics, but `add_upload` runs the phrase match on the full text again | `services/uploads.py`: `matches = concepts_in(rt, text, document["tags"])`. The map prompt tells the model to leave out a topic that only shares a common word, and the save step puts it back | Keep the topics the model confirmed, and store beside each one how it was found | Now |
| 4 | The vocabulary has no topics for employee, HR and delivery documents, and the ingest cannot add one | The plan of 13 November lists "Vocabulary entries for employee and delivery topics" as open, waiting for a person | Let the model propose new topics from the document (name, other names, one-line meaning). Keep them as proposed vocabulary entries until a curator approves them | Next |
| 5 | Relation names are free text | 54 names for 115 links. The same idea appears as APPROVED_BY and APPROVES_ON, as GOVERNS and GOVERNED_BY, as PRECEDES, FOLLOWS, FOLLOWED_BY and REQUIRED_BEFORE. On one meeting, "queue-depth alert" and "controlled load test" are linked both ways, once as PRECEDES and once as FOLLOWS | Give the model a closed list of about 20 relations, each with its direction and one example. Map a reply outside the list to the nearest one or to "related to" with the model's wording kept as a note. Store one direction only | Now |
| 6 | Entity types are free text | 23 types on Onboarding, 28 on the meetings, with "Process" beside "Process Step" and "Policy" beside "Insurance Policy" | A closed list of about 12 types in the prompt, and "Other" with a two-word label | Next |
| 7 | The same thing under two spellings becomes two entities | "Practice Head" and "Practice Heads" are two nodes. The id is the lowercased name | Merge on singular and plural, on a short form in brackets such as "Zensarian Assistance Program (ZAP)", and keep the other spellings as aliases | Next |
| 8 | Every model link waits for a person, however clear its sentence | 115 on Onboarding, 47 on the meetings. The settling rule applies to code links only | Settle a model link by rule when its relation is on the closed list and code has verified the sentence. Send to a person only a link that contradicts another, a link between two companies, and a relation mapped from outside the list | Now |
| 9 | Decisions, actions and risks are found by fixed wordings, at most three of each for one document | 83 statements on 16 meetings. A decision worded another way is missed, and the node is named by the whole sentence | Let the model list them with a short name, the owner as a role, and a due date when the text gives one. Keep the code check that the sentence is in the text | Next |
| 10 | Names of people leave the node inside evidence sentences and statement names | The code removes a speaker's name only at the start of a line. Sentences such as "<name> will prepare the rollout readiness checklist" are stored as evidence and as the name of an Action node, and both are in the JSON download and the graph API | Replace a person's name with the role where the text gives one, or with "a participant", before the sentence is stored | Now. Done on 2026-11-16: the model lists the people of each part, code reads the speakers, and roles stand in their place before anything is kept |
| 11 | A long document is read in parts of 6,000 characters that know nothing of each other | 22 parts for one manual. A relation whose two ends stand in different parts cannot be found, and each part names its entities afresh | Send the section heading with each part and the entity names found so far. Add one closing call for each document that merges the entity list | Later |
| 12 | A table or a key-value file is turned into text and then read by the model | The Tyre Analysis links such as "POL-RPG-CEAT-09 underwritten by ..." come from rows written as "policy_ref: ..., underwriter: ..." | For .csv and .json inputs, map columns to entities and links by code from a small column mapping. Use the model only to propose that mapping | Later |
| 13 | The upload holds the one write lock while the model reads every part | `add_upload` is wrapped in `_one_at_a_time` and calls `extract_record` before it returns. A manual of 22 parts keeps every other upload, removal and drop waiting | Save the upload, release the lock, and run the extraction as a background job with a visible state such as "7 of 22 parts read" | Now. Done in part on 2026-11-16: the model reads after the lock is released. No background job with a visible state |
| 14 | The extraction file does not say which model and which prompt made it | The file holds "model": "made, 22 of 22 parts read". The model id and the prompt version are only in the central audit, without the document id | Store the model id, the prompt version and the policy file name in the extraction file | Next |
| 15 | No count of what the check dropped | The note says how many parts were read, not how many entities and links the model proposed and how many code kept | Store proposed and kept counts for entities and links. A sudden fall in the kept share shows a prompt or model problem | Next |
| 16 | No measure of whether the kept links are right | Tests cover the code path. No document has a hand-made list of the links a reader expects | Take two real documents, list the expected links by hand (about 30 each), and report after each prompt change how many are found and how many kept links are wrong | Next |
| 17 | Real company documents were read by a public cloud model | The API runs on `model_policy.dev-llm.json`, which sets `development_cloud_for_real` to true. All 25 inputs of the three graphs are real, and 339 extract calls went to the cloud model | Treat this as a choice made for one developer machine and one company's own documents. Before a document of another company is loaded, start the API on `model_policy.group-gateway.json`, and record on each graph which policy read it | Now |

## Findings on the Output Mapping

One graph leaves the application in three JSON shapes. The table shows the same node and the same link in each.

| Part | Download "JSON (entities and links)" | Graph API `GET /context-graphs/{id}` | Standard template (`json_templates.DEFAULT`) |
|---|---|---|---|
| Top-level keys | `nodes`, `edges` | `graph_id`, `graph`, `company`, `description`, `sensitivity`, `sharing`, `synthetic`, `nodes`, `edges` | `graph_id`, `graph`, `companies`, `documents`, `nodes`, `edges` |
| Name of a node | `label` | `name` | `name` |
| Company of a node | `subsidiary` | not given | `company` |
| Evidence of a link | `evidence` | `properties.evidence` | not given |
| Who made the link | `by` | not given | not given |
| Document the link came from | `document` | not given | not given |
| Status of a link | `status` | `properties.status` | `status` |
| List of documents | not given | not given | `documents` |
| Description of the graph | not given | `description` | not given |

| # | Finding | Suggestion | Priority |
|---|---|---|---|
| 18 | Three shapes with different field names for the same thing. An application written against one cannot read the others | One shape for the download, the graph API and the correction file. Section "One Output Shape" below proposes it | Now |
| 19 | No shape carries everything. The download has the evidence and no description or document list. The graph API has the description and no "made by". The template has the documents and no evidence | The one shape holds all of them | Now |
| 20 | The output mixes approved and proposed links, and 137 of 226 links of the Onboarding graph are proposed | Give applications approved links by default, and proposed ones on request (`status=all`). Keep both for the page | Now |
| 21 | A link settled by rule and a link approved by a person look the same in the graph API | Carry `decided_by` with the values rule, person or none | Next |
| 22 | The output has no schema version | Add `schema_version` and publish the JSON schema file next to the application contract | Next |
| 23 | Evidence sentences and statement names with people's names go out in every format | Solved at the ingest by finding 10. Until then, leave evidence out of the output for callers of another company | Now. Done on 2026-11-16 through finding 10 |
| 24 | The CSV format has no evidence column and writes a value that starts with =, +, - or @ as it is | Add the evidence column and put a single quote in front of such a value | Next |
| 25 | The Cypher and Mermaid formats write relation names that are now free text from a model | Not checked in this review. Check that a relation name with an unusual character cannot break the file, which the closed list of finding 5 also prevents | Next |

### One Output Shape

```json
{
  "schema_version": "1.0",
  "graph": {
    "id": "g-cc6dd657",
    "name": "Onboarding AI Buddy Doc",
    "description": "This graph covers onboarding and employee guidance at Zensar ...",
    "description_by": "model",
    "companies": ["Zensar"],
    "sensitivity": "Internal",
    "synthetic": false,
    "read_by": {"policy": "group-gateway", "model": "<model id>", "prompt": "extract v2"}
  },
  "documents": [
    {"id": "zensar:F-02-U001", "title": "Zensar Employee Knowledge Enhanced", "kind": "Report",
     "catalogue_item": "F-02", "sharing": "Summary leaves Zensar", "uploaded": "2026-11-12",
     "topics": [{"id": "concept:employee-onboarding", "found_by": "model"}]}
  ],
  "nodes": [
    {"id": "entity:zensar:zenfusion", "type": "System", "name": "ZenFusion", "aliases": [],
     "company": "Zensar", "documents": ["zensar:F-02-U001"]}
  ],
  "edges": [
    {"id": "x-02059c9fd4", "type": "ACCESSED_VIA", "source": "entity:zensar:zenfusion",
     "target": "entity:zensar:onerpg", "status": "approved", "decided_by": "rule",
     "made_by": "model",
     "evidence": {"document": "zensar:F-02-U001",
                  "text": "Following credential setup, associates must access ZenFusion via OneRPG ..."}}
  ]
}
```

The graph id, name and description, the node and the link with its evidence are the ones the running API returned on 13 November. The other values (sensitivity, sharing, upload date, topics, `status`, `decided_by`, `read_by`) are examples that show the proposed fields.

## The Ingest as It Should Run

```
   file
     |
     v
   1. Read the text (code)              .txt .md .pdf .docx  ->  text
                                        .csv .json           ->  rows, mapped by a column mapping
     |
     v
   2. Save the upload, release the lock (code)
     |
     v
   3. Read each part (model)            entities with a type from the closed list
                                        links with a relation from the closed list
                                        topics: from the vocabulary, or a proposed new topic
                                        decisions, actions, risks with owner role and date
     |
     v
   4. Check against the text (code)     name in the text, sentence in the text, both ends named
                                        person names replaced by roles
     |
     v
   5. Join (code)                       same thing under two spellings -> one entity
                                        document -> mentions -> entity
                                        entity -> about -> topic
     |
     v
   6. Settle (code)                     relation on the list and sentence verified -> approved by rule
                                        a contradiction, a link between companies -> a person
     |
     v
   7. One output shape                  page, download, graph API, correction file
```

## Order of Work

1. **Now.** Findings 1, 2, 3, 5, 8, 10, 13, 17, 18, 19, 20 and 23. They join the graph into one piece, stop the wrong topics, cut the review list, take people's names out, free the upload lock, settle the model boundary, and give one output.
2. **Next.** Findings 4, 6, 7, 9, 14, 15, 16, 21, 22, 24 and 25.
3. **Later.** Findings 11 and 12.

After step 1, make the extraction of the three real graphs again and compare with the table "What Was Measured": the number of separate pieces, the topics of each input, the relation names, and the links that wait for a person.

## What Was Checked and What Was Not

- **Read in full:** `services/graph_extract.py`, the prompts `mesh_extract_v1`, `mesh_extract_v2`, `mesh_describe_v1`, `mesh_map_v2` and `mesh_kind_v1`, the three model policy files, and `RPG_NeuralMesh_Graph_Review_Plan_Description_Relations_API.md`.
- **Read in part:** `services/uploads.py` (the topic match, the model gate, `add_upload`, `suggest`, the graph view with extractions, `as_graph_record`), `services/json_templates.py`, `services/context/policy.py`.
- **Measured:** the stored upload and extraction files of every accepted input, the central model audit by step, and four read calls to the running API for the Onboarding graph (list, graph view, JSON download, graph API) and one each for the other download formats.
- **Not read:** `services/graph_describe.py` beyond its function list, `services/context_graph_ingest.py` changes since 12 November, the folder and zip upload path, the correction-by-JSON path, the Context graph page code.
- **Not done:** no file was uploaded, no extraction was made again, no link was approved or rejected, and no code was changed. Whether the kept links are correct was judged from the first six links of each graph only.
