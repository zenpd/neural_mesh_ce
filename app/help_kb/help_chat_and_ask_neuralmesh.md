# NeuralMesh help chat

## What the help chat answers

The chat icon at the bottom right of every page opens the NeuralMesh help chat. It answers questions about the application itself: what each page shows, how to do a task, what a term means (exposure mode, datapoint, context graph, knowledge pack, approval, purpose) and which features are built or only planned. It reads the NeuralMesh guides and planning documents and the list of registered Mesh Nodes. It never reads company documents and never calls a Mesh Node.

## Help chat compared with Ask NeuralMesh

- **Help chat:** questions about using NeuralMesh. Example: "How do I add an input to an existing context graph?"
- **Ask NeuralMesh** (the Ask NeuralMesh page): questions about the knowledge of the companies. Each Mesh Node searches its own documents under its own policy and returns cited evidence, and the answer is written only from that evidence. Example: "What CEAT learnings could reduce Harrisons Malayalam's latex spoilage?"
- **Expert Finder:** questions about who knows a topic. Names appear only after an approved introduction.

## How the help chat answers

The chat finds the guide sections that match the question, and the answer model of the model policy (the "answer" step in config/model_policy.json) writes a short answer from those sections only. Each answer lists the guides it used. When no answer model is available (no API key, or a cloud model outside development), the chat shows the matching guide sections instead. Each answer is recorded in the central audit with the model and token counts, never with the question or the answer text.

## Common tasks

- **Add an input (a document) to a context graph:** open **Data ingest**, choose **Files**, choose the file, check the topic, title and tags, and press **Add**. Each topic is one context graph. To start one, choose **New topic** and type its name. Only a mesh admin adds documents.
- **Add an input to an existing context graph:** choose its topic on **Data ingest**, or open the graph under **Context graph** and press **Upload input to this graph**.
- **Add a web page:** open **Data ingest**, choose **Website URL**, type the address, press **Read page**, check the fields, and press **Add**.
- **Add your own graph as JSON:** open **Data ingest**, choose **Graph JSON**, choose the file or paste it, press **Check**, then **Add**. **Download sample** shows the JSON structure.
- **Share a topic with all companies, or close it again:** a mesh admin opens the topic under **Context graph**, presses a file, and presses **Share with all companies** or **Own company only**. Until then other companies see nothing of the files.
- **Download a context graph:** open the graph and choose a format under "Download this context graph as".
- **Change which companies a question goes to:** use **Scope** in the top bar, or pick companies on the Ask NeuralMesh page.
- **Clear the chat:** press the bin icon in the chat header. The conversation is kept only in this browser tab.

## How a company keeps its data at its own node

- Each company runs its own Mesh Node, an MCP server with its own documents, keyword index, vector index, policy file and audit log. Uploaded source documents are never copied to the centre.
- The node's policy enforcement point decides what leaves, item by item, from the caller's role and purpose and the exposure ceiling of the datapoint: **MD** metadata only, **SUM** the owner-approved summary, **RAG** cited text chunks, **LIVE** the result of an allow-listed grouped view.
- Restricted datapoints (for example formulations, bid prices, pre-results finance) stay metadata only, so a search shows that they exist and why they are withheld, never their content.
- The centre holds only titles, tags, links and counts in the mesh graph. A graph ingested as JSON is the exception: the central service keeps it as written and shows it only as its sharing rule allows. The **Dashboard** shows the count of source records copied to the centre, which stays at 0.

## How approvals and access requests work

- When an item needs approval, Ask NeuralMesh lists it among the withheld items with the reason "Owner approval is required".
- An access request names the datapoint, the purpose and a justification. It goes to the owner role of that datapoint at the owning company.
- The owner approves or denies it on the **Governance** page. An approval is a grant for that one person, purpose and level, for a limited time of up to 7 days, and it can be revoked.
- An expert's name is released the same way: an introduction request that the company approves.
- Every decision is written to the node's audit log with the rule that decided it, never with the content.
