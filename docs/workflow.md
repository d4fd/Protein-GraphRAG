# Setup and research workflow

## Prepare a brief

Run `python -m graphrag init` once. Fill in the task, target name and organism in `.graphrag/brief.json`. Add aliases or a UniProt accession when they help disambiguate the target. The command preserves an existing brief. See the [blank schema](../examples/brief.template.json) and [Hsp42 example](../examples/hsp42-brief.json).

The `task` field guides the Researcher and stays local. The graph builder uses the public target identity, explicit `pmcids` and optional `research_questions`. A research-question entry has a `question`, a Europe PMC `query` and optional `citation_terms` for one-hop reference discovery. Use only public information in these fields. The Researcher can also use bibliographies, registries and public datasets directly to pursue leads outside graph coverage.

## Discover and build

Enable `allow_external_public_text` only after the user agrees to share the public target and evidence with the selected services. Discovery sends public search terms to Europe PMC. It uses no model calls or model API credentials.

```text
python -m graphrag.build --input .graphrag/brief.json --output .graphrag/runs/review --discover --discover-only
python -m graphrag.graph --graph .graphrag/runs/review/graph.json sources
```

The catalogue is readable before `graph.json` exists. `--discover` adds a broad target search alongside explicit source IDs. A run with no explicit source IDs also searches broadly by default. Configured `research_questions` run independently. For an explicit-source run, provide `pmcids`, leave `research_questions` empty and omit `--discover`. `--max-sources` limits the selected candidates. Keep discovery and build source options the same when using `--resume`.

You can edit the local `task` and approve `allow_external_supplied_text` after discovery without repeating the search. Once a live run begins, use a new output directory if you change supplied-text permission. Changes to the target or discovery inputs also need a new directory. If brief validation fails before a fresh run, correct the field named in the terminal and rerun the same command.

For a live graph, set `OPENROUTER_API_KEY` in the current shell, choose a JSON-capable OpenRouter model from your account, and authorize metered usage. Replace `provider/model` in the command with its ID. The default Decisions route requires zero-cost responses. Generation and hosted embeddings can incur charges. `--allow-paid` is required for live builds. The optional `--generation-route luna` uses a compatible OpenCode CLI with an OpenAI OAuth connection for generation. Hosted embeddings still use the OpenRouter key. A provider refusal remains a failed step in the run.

```text
python -m graphrag.build --input .graphrag/brief.json --output .graphrag/runs/review --discover --resume --watch-paper-inbox --allow-paid --generation-model provider/model
```

Run a short trial in a separate output directory with `--max-sources 1 --smoke` if you want to verify the provider setup. Skip `--resume` for a new directory. Keep the generation and decision routes fixed for an existing live run. `--help` lists concurrency settings and scoring limits. The graph runner stores intermediate snapshots, resumable checkpoints, source coverage and events in the run directory. `--watch-paper-inbox` waits for new PDFs even when the first pass has no citable claims. It runs another pass when a PDF arrives or changes. Press Ctrl+C when finished.

## Inspect evidence

```text
python -m graphrag view --graph .graphrag/runs/review/graph.json
python -m graphrag.graph --graph .graphrag/runs/review/graph.json search --text "heat stress"
python -m graphrag.graph --graph .graphrag/runs/review/graph.json section --id SOURCE_ID --location LOCATION
```

Use `sources` for catalogue and paper-request status, `idea --id` for a claim and its supporting records, and `section` with the returned source ID and location to recover the local text. Pass `--groups` and `--scores` to query the corresponding files from the same snapshot. Passage matching checks traceability. Scientific conclusions still require review of the original source. Edge scores are uncalibrated and shared authorship and citations can make evidence dependent.

The Researcher should request the highest-value unavailable papers with stable links. Put full-article PDFs you can access into the run’s `paper-inbox/`, including papers found independently. Give supplements to the Researcher separately. PDF parsing needs the optional `pypdf` dependency listed in `requirements-pdf.txt`. Ask before installing it. `allow_external_supplied_text` is required to send PDF text or local `--cached-xml` files to providers, including caches carried forward from discovery. Without it, supplied documents can be catalogued locally. Use `paper-requests.json` to see files that need attention.

The permission flags record your processing choices. Source publishers and other rights holders set the terms for their material. Live graph JSON can contain verbatim passages. Review those terms before sharing graph outputs.

## Researcher in silico loop

The Researcher uses the brief and the available evidence to propose a bounded test. For example, compare two published structures of a well-characterized protein to check whether an apparent difference is present in both records. If a suitable approved analysis tool is available in the agent client, run the analysis there. Compare the output with published evidence and use the result to pick the next test or summarize what was learned.

For each analysis, record the question, tool and version if available, input identifiers, result and limitations. Keep computational results distinct from reported experimental measurements. The graph supplies citations and passages for checking the result.

The launcher opens the interactive Researcher session. The agent client handles external analysis calls. The graph CLI provides evidence for reviewing the results.

## Optional agent tools

The OpenAlex MCP is declared in [`.mcp.json`](../.mcp.json) for Claude Code and [`.codex/config.toml`](../.codex/config.toml) for trusted Codex workspaces. Approve and connect it through `/mcp` in Claude Code or `codex mcp login openalex` in Codex. Use it for public bibliographic lookups and keep credentials in the client. The built-in Europe PMC path works independently. [OpenAlex connector guide](https://help.openalex.org/access/connector/)

For in silico analysis with **ProteinMCP** or **Tamarind Bio MCP**, configure the chosen MCP separately in the agent client. Keep its credentials in the client. The project MCP declarations cover OpenAlex.

In Orca, run `python -m graphrag.launch_agent researcher --check` to verify existing subscription sign-ins. Remove `--check` to start an interactive role. The launcher checks sign-in method. Remaining allowance and account-level credits depend on the subscription. For launcher-started roles with fresh local Orca usage data, verified quota exhaustion can open one idle alternate subscription tab. The open conversation stays with its original agent. For operational alerts during a graph run, `--orca-alerts` marks the corresponding workspace unread. Without Orca, use the terminal and `events.jsonl`.
