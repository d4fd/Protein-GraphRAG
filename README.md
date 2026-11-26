# Protein GraphRAG

Turn public protein literature into an evidence graph. Explore proteins, papers and claims, then follow a claim back to the source and passage that supports it. The graph builds incrementally and saves its progress so a run can resume.

![Hsp42 example in the Protein GraphRAG viewer](docs/hsp42-viewer.png)

## Start here

With Python 3.12 or newer, run these commands from the repository root.

```text
python -m graphrag init
python -m graphrag view
```

Open `http://127.0.0.1:8000` to explore the bundled **Hsp42** example. The viewer and example work offline. The example contains curated paraphrases linked to three public articles. Live builds distinguish model-proposed claims, passage matches and uncalibrated edge scores.

## Give it to your agent

> Set up this repository following `AGENTS.md`. Verify the offline example. I’ll provide the research task, protein and organism. Keep my brief and all run files local, and confirm what may be sent to providers before a live build.

Your agent fills in `.graphrag/brief.json` and follows the [setup and research workflow](docs/workflow.md). It can start with public paper discovery, check sources independently as the graph builds, and ask for specific papers it cannot retrieve. You can drop additional articles into the run’s paper inbox while the watcher is active.

## How it fits together

```mermaid
flowchart LR
  A[Task and protein] --> B[Local brief]
  B --> C[Discover papers]
  C --> D[Screen accessible sources]
  E[Paper inbox] --> D
  D --> F[Extract and check passages]
  F --> G[Graph snapshots]
  G --> H[Viewer and agent queries]
  G --> I[Groups and edge scores]
```

## Verify locally

```text
python -m graphrag check
```

The [workflow guide](docs/workflow.md) covers live builds, optional PDF support, graph queries and OpenAlex. Local briefs, downloaded text, credentials and checkpoints are excluded from Git.

## License and citation

The [Protein GraphRAG Citation License](LICENSE) covers the project’s original software, documentation and example materials. Credit the repository when sharing copies or adaptations. Cite it in papers and public reports that materially rely on the project or an adaptation. The [citation file](CITATION.cff) provides the reference. Include the release or commit you used if known.

The viewer bundles [Cytoscape.js 3.35.0](https://github.com/cytoscape/cytoscape.js/releases/tag/v3.35.0) under its [MIT license](viewer/vendor/LICENSE) with upstream notices retained in the bundle. The original papers linked in the example retain their own terms.
