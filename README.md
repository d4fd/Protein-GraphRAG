# Protein GraphRAG

Protein GraphRAG brings retrieval-augmented generation (RAG) workflows and knowledge graphs together for protein research. It extracts ideas such as findings and hypotheses from papers about a protein of interest, links them to supporting passages, and groups related ideas by topic. The aim is to make it easier for people and agents to follow chains of evidence and develop new hypotheses.

With suitable external tools and infrastructure, a Researcher agent could propose, plan and run in silico experiments, then use the computational results to refine its hypotheses or formulate new ones.

**Early-stage research prototype.** You can try the bundled example offline. Live builds depend on source access and model providers, and can produce partial graphs that need manual follow-up. Check important claims against their original sources.

## Start here

With Python 3.12 or newer, run these commands from the repository root.

```text
python -m graphrag init
python -m graphrag view
```

Open `http://127.0.0.1:8000` to explore the bundled **Hsp42** example. Select a claim to see its source link. The example contains curated paraphrases from three public articles. In a live run, the graph CLI can also show passage matches and uncalibrated model scores.

![Hsp42 example showing two protein records, three paper records, and five claims](docs/hsp42-viewer.png)

## Give it to your agent

> Set up this repository following `AGENTS.md`. Verify the offline example. I’ll provide the research task, protein and organism. Keep my brief and all run files local, and confirm what may be sent to providers before a live build.

Your agent fills in `.graphrag/brief.json` and follows the [setup and research workflow](docs/workflow.md). It can start with public paper discovery, check sources independently as the graph builds, and ask for specific papers it cannot retrieve. You can drop additional articles into the run’s paper inbox while the watcher is active.

## How it fits together

Start the graph builder in a separate terminal. The Researcher can start reviewing evidence and [planning in silico checks](docs/workflow.md#researcher-in-silico-loop) while snapshots are being built.

```mermaid
flowchart TB
  start(["You provide the task,<br/>protein and organism"])
  brief["Save a local brief"]
  done(["Findings with sources and test results"])

  subgraph graphBuild["Graph building"]
    direction TB
    screen["Python runner<br/>Find and screen papers"]
    extract["Extract claims and check passages"]
    snapshot["Save local graph snapshots"]
    inbox["You add articles to the PDF inbox"]
    screen --> extract --> snapshot
    screen -.->|Full text unavailable| inbox
    inbox -.->|During a run or on resume| screen
  end

  subgraph toolLoop["Researcher in silico loop"]
    direction TB
    question["Interactive Researcher<br/>Propose a test for the task"]
    tools["Run the analysis with an approved<br/>external tool"]
    assess["Compare results with the evidence<br/>and decide what to check next"]
    question --> tools --> assess
    assess -.->|Another test needed| question
  end

  start --> brief
  brief -->|Start with user approval| graphBuild
  brief -->|Begin review in parallel| toolLoop
  graphBuild -->|Use graph evidence as context| toolLoop
  toolLoop --> done

  classDef step fill:#f0ebfb,stroke:#9b85d8,color:#241b38
  classDef startNode fill:#ffffff,stroke:#9b85d8,color:#241b38
  classDef endNode fill:#d9cef7,stroke:#9b85d8,color:#241b38
  class brief,screen,extract,snapshot,inbox,question,tools,assess step
  class start startNode
  class done endNode
  style graphBuild fill:#faf8ff,stroke:#c0b3df,color:#241b38
  style toolLoop fill:#faf8ff,stroke:#c0b3df,color:#241b38
```

ProteinMCP and Tamarind Bio MCP need to be configured separately in the agent client. The Researcher uses the analysis tools available in that session. See the [tool setup](docs/workflow.md#optional-agent-tools).

## Examples

```mermaid
flowchart TB
  subgraph yeast["Bundled example · Hsp42"]
    direction TB
    h1["Does Hsp42 affect where aggregates form?"]
    h2["Open the claim about peripheral aggregates"]
    h3["Read the linked paper for the heat-stress conditions"]
    h1 --> h2 --> h3
  end
  subgraph fluorescent["Illustrative in silico check · GFP"]
    direction TB
    g1["Are these GFP structures comparable?"]
    g2["Inspect public records 1GFL and 1EMA"]
    g3["Check the construct and residue coverage before comparing"]
    g1 --> g2 --> g3
  end
  classDef step fill:#f0ebfb,stroke:#9b85d8,color:#241b38
  class h1,h2,h3,g1,g2,g3 step
  style yeast fill:#faf8ff,stroke:#c0b3df,color:#241b38
  style fluorescent fill:#faf8ff,stroke:#c0b3df,color:#241b38
```

- **Hsp42.** Search the offline example for `peripheral` and follow the claim to the study. [Study record](https://pubmed.ncbi.nlm.nih.gov/22065637/)
- **GFP.** The structure check illustrates the Researcher’s role with an external analysis tool. These public records provide inputs for the comparison. [RCSB PDB 1GFL](https://www.rcsb.org/structure/1GFL) · [RCSB PDB 1EMA](https://www.rcsb.org/structure/1EMA)

## Case study · Protein Design Hackathon Basel 2026

We tried the prototype on a protein binding discovery challenge at ETH Zürich’s D-BSSE in Basel. The plan was to build a literature graph in the background while the team and Researcher investigated leads independently. [Event page](https://protein-design.fun/)

The graph did not build reliably during the event, so it played a limited role in the discovery work. The team continued with manual literature review, public records and external in silico tools. That experience reinforced the value of early graph snapshots, resumable runs and a paper inbox. This case study describes the workflow. The repository examples use public records.

## Verify locally

```text
python -m graphrag check
```

The [workflow guide](docs/workflow.md) covers live builds, optional PDF support, graph queries and OpenAlex. Local briefs, downloaded text, credentials and checkpoints are excluded from Git.

## License and citation

The [Protein GraphRAG Citation License](LICENSE) covers the project’s original software, documentation and example materials. Credit the repository when sharing copies or adaptations. Cite it in papers and public reports that materially rely on the project or an adaptation. The [citation file](CITATION.cff) provides the reference. Include the release or commit you used if known.

The viewer bundles [Cytoscape.js 3.35.0](https://github.com/cytoscape/cytoscape.js/releases/tag/v3.35.0) under its [MIT license](viewer/vendor/LICENSE) with upstream notices retained in the bundle. The original papers linked in the example retain their own terms.
