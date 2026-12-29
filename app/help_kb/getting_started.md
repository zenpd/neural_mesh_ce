# Getting started with NeuralMesh

## Quick overview of NeuralMesh: what it is and how it helps you

NeuralMesh lets a person in one RPG company ask a question and get an answer from what the other RPG companies have written down: lessons learned, procedures, failure analyses, playbooks and test results. Each company keeps its documents on its own node, a server it runs, and the node decides what may leave the company. The answer cites the documents it comes from, so you can see where every statement stands. NeuralMesh also helps you find people in other companies who have done the work before.

## Where to start as a new user

A first visit usually follows the menu in this order:

1. **Dashboard:** check that the company nodes are online and see recent activity.
2. **Ask NeuralMesh:** ask your question in your own words and choose a purpose.
3. **Expert Finder:** find people who have solved the same problem.
4. **Governance:** for data owners, approve or deny requests for their company's information. You see the requests and decision-log entries your company is part of: the ones its node holds and the ones its people made of other companies. A mesh admin sees every company's.
5. **Mesh Nodes** and **Applications:** see which companies and applications are connected and what each shares.

The **Admin** page (node addresses, the model of each step, the guardrails) is shown to mesh admins only. An operator grants the mesh admin role on the server. Signing up never gives it.

Use **Scope** in the top bar to choose which companies your questions and your expert searches go to. With "All connected companies" NeuralMesh finds the right ones itself. The help chat (this chat) answers questions about using the app at any time.

## How to ask a question across RPG companies

1. Open **Ask NeuralMesh**.
2. Type the question in your own words, for example "What went wrong in the first 100 days of our overseas acquisitions?"
3. Choose a purpose: problem solving, compliance, bid support, learning or career mobility. Each company decides which purposes may see which information.
4. Leave the companies to NeuralMesh, or pick them yourself. NeuralMesh chooses them from the topics of the question.
5. Read the answer. Each statement carries the number of its evidence card. A sentence the evidence does not support starts with "Not in the evidence:". Items a company did not release are listed with a plain reason.

## How to find an expert in another company

1. Open **Expert Finder** and describe the problem or skill, for example "supplier quality" or "overseas integration".
2. The list shows people who opted in, with their role, skills, company and the documents that show their work. Names are not shown.
3. Press **Request intro**. The owning company reviews the request, and **Governance** shows whether it still waits. When it approves, the name is shown to you only, for 24 hours.

## Why some information is withheld

Each company decides what leaves its node, item by item. An item can be withheld because:

- it is restricted and shared as a title only (for example formulations, bid prices, pre-results finance figures or legal files),
- your purpose is not one the company allows for that information,
- it is in a blackout window, such as the weeks before a listed company's results,
- it needs the owner's approval first ("Owner approval is required"),
- the company's node is not available at the moment.

The withheld list shows the reason for each item. Withheld is the company's decision and not an error.

## How to add a document

Only a mesh admin adds documents. If you are not one, give the file to a mesh admin.

1. Open **Data ingest** and choose **Files**.
2. Choose the file: .txt, .md, .csv, .json, .pdf, .docx, .pptx or .xlsx, up to 20 MB.
3. Check the topic, the title and the tags. They are filled from the file and you can change them. Each topic is one context graph.
4. To start a topic, choose **New topic** and type its name.
5. Press **Add**.

The file belongs to your own company. To add it for another company, press **Change** beside "Uploading for". **Others** is for material that belongs to no one company, and every connected company may read it. A file in a new topic is seen by people of its own company only. The document stays on that company's node.

## How to add many files or a folder

Choose several files or a .zip in the file field, or press **Choose a folder**. Each subfolder becomes one topic with the name of the folder. The page lists every file with its topic, title and tags, and the files that cannot be added with the reason. You can change the topic, title and tags in the list. Then press **Add** once. At most 100 files and 200 MB are taken at once. A file inputs.csv at the top of the folder may give a file its topic, title, company, catalogue item and whether it is real data.

## How to add a web page

Open **Data ingest** and choose **Website URL**. Type the address of a public https page and press **Read page**. Check the topic, title and tags and press **Add**. A page that needs a login is not read. When your company already has the page of this address, the button says **Replace the earlier version**.

## How to replace a document with a new version

Choose the new file on **Data ingest**, under the company the document belongs to. When the page finds an earlier document with the same name or title, it asks "Is this a new version of this document?". With **Yes, replace it** questions use the new text, and the old one stays as an older version. With **No, keep both** each one is a document of its own, such as the notes of two weeks. A file that is there already is not added again.

## How to share a topic with other companies

People of other companies see nothing of a new topic: no text, no title and no topic name. A file added to a topic that your company has shared already is shared too. A mesh admin can share a topic:

1. Open **Context graph** and choose the topic.
2. Press one of your company's files in it.
3. Under "Who can read it" press **Share with all companies**.
4. The page says how many files this is about. Confirm.

The files of that company in this topic are then shared. Files of other companies in the topic do not change. Press **Own company only** to close them again. Files added before topics keep the sharing they had and have no such button.

## How to add your own graph as JSON

Open **Data ingest** and choose **Graph JSON**. Choose a .json file with nodes and edges or paste it, then press **Check**. A .json file of this kind chosen under **Files** opens here too. Check keeps nothing yet. It lists each place to fix, counting from 0, or it shows the topic. Choose **New topic** for a new graph, or an existing graph to replace it. Then press **Add**.

The JSON names the graph ("graph"), the company that owns the data ("company"), the nodes (each with "type" and "name") and the edges (each with "type", "source" and "target"). **Download sample** gives a small invented example. A missing sensitivity is Restricted. A missing sharing keeps the graph to your company and mesh admins. A missing "synthetic" means the data is real, so no cloud model reads it. A graph of **Others** is read by every company, so its JSON says "sharing": "group" and a sensitivity of Internal or Public. A person who is not a mesh admin adds a graph as JSON for their own company only.

The graph is queried by its id with POST /api/v1/context-graphs/<id>/query and a signed-in person's token. An application's service token reads only the graphs shared with the group. A mesh admin may also download the JSON of a topic, change it, and add it with that topic chosen. It changes the drawing of the topic and is shown as "Corrected with JSON". The files stay.

## Is my company's data safe when I use NeuralMesh

- Uploaded documents stay on their own company's node. The centre keeps only their titles, topics, links and counts, and the Dashboard shows that no source record was copied to the centre.
- A graph ingested as JSON on **Data ingest** is the exception: the central service keeps it as written and shows it only as its sharing rule allows. The Dashboard shows how many such graphs it keeps.
- Your company's node applies your company's rules to every question, including questions from other companies.
- Restricted information never leaves the node, only its title.
- Every decision of a node is recorded in its audit log with the rule that decided it, without the content.
- People appear in Expert Finder only when they opted in, and their names only after an approved introduction.
