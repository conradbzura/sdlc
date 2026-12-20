# Spike: a graphical semantic overview of review findings

This spike asks whether the iterate ledger and the finding facets can show, at a glance, what a chain of review rounds is about and how its findings moved: which subsystems generate churn, what kinds of problem recur, and which remediations caused regressions. It builds the candidates the issue names from real archived rounds, measures the one facet that rests on judgement, and recommends where the overview should live.

The overview and the overlay have since been promoted into the package: `src/sdlc/overview.py` and `src/sdlc/overlay.py`, behind the `sdlc_review_overview` tool, with the ledger additions below recorded at schema 8 and the residue relation recorded as a `**Residue of:**` line. What follows is the spike's record as it ran. Everything here is prototype code. It is not packaged (`pyproject.toml` builds `src/sdlc` only) and no tool calls it. The spike changes the shipped package in four places. The main one is the nature taxonomy (see **Facet reliability**), which reaches the legend's copies in the review template, AGENTS.md and the root README, and the `review.md` and `iterate.py` wording about a retired value. The other three are `pr_state` accessors the spike would otherwise reach into or copy, and that the overview tool now uses: `pr_state.iterations`, formerly the private `_iterations`, lists the reviews in a directory; `pr_state.rounds`, formerly the private `_rounds`, lists the rounds of a review on disk; and `pr_state.nature_values` parses the values any taxonomy file defines, so the spike can grade a candidate taxonomy with the parser `NATURES` is built from.

## What was built

| Module | What it does |
|--------|--------------|
| `chains.py` | Finds every review chain under `.sdlc/reviews/` and feeds each one to the real `sdlc.ledger.build` through a minimal finished run state, so the ledger rendered is the one an iterate run writes. Then it adds what the overview needs and the ledger lacks (see **What the ledger is missing**). |
| `natures.py` | The double-blind agreement check on `nature`: grading prompts, answer parsing, per-category agreement, Cohen's kappa, and the categories to drop; and for the cross-model re-measure, the consolidator-assigned natures, the isolated grader and the displaced-problem match count. |
| `graph.py` | A deterministic stand-in knowledge graph in Understand-Anything's format, built at any commit: `file:`, `class:`, `function:` and Markdown `section:` nodes with `lineRange`, `contains` / `imports` / `calls` edges, and one layer per subsystem. Also the nodes a diff changed, and one-hop neighbourhoods. |
| `overlay.py` | The `findings-overlay.json` prototype and the suspected-regression hint, with an evaluation against the residues consolidators stated. |
| `overview.py` | The self-contained HTML overview: inline SVG, no external script, opens from disk. |
| `__main__.py` | `grade` runs the agreement check; `build` writes the ledgers, overlays, hint evaluation and overview; `remeasure` runs the cross-model `nature` re-measure. |

Run it from the repository root. Every output goes under `--out`; nothing is written to the repository.

```bash
uv run python -m spikes.findings_overview grade --reviews .sdlc/reviews --out <dir>/natures
uv run python -m spikes.findings_overview build --reviews .sdlc/reviews --repo . --natures <dir>/natures/run.json --out <dir>/out
```

`remeasure` is the cross-model re-measure **Remaining work** asks for: the consolidator-assigned natures of the chains that carry them are one grader, and one grader of another model (`--model`, default `sonnet`) runs with `--bare` and `--strict-mcp-config`, so it needs `ANTHROPIC_API_KEY` or an `apiKeyHelper`. It writes `remeasure.json` with the agreement per category, the categories to drop, the `correctness` ↔ `docs-drift` disagreements and the displaced-problem nature test's match rate (`uv run python -m spikes.findings_overview remeasure --reviews .sdlc/reviews --out <dir>`).

`grade` runs two headless `claude -p --model opus --tools ""` consolidators per issue from a scratch directory. That isolates what the graders can reach, not everything they receive: with no built-in tools they cannot read the repository or the rounds, and running from a scratch directory keeps project instructions out, but user-level instructions, auto-memory, hooks and user-scope MCP servers still load, the same for both graders.

### The data

The input was every archived chain with more than one round: four issues, two reviews each, 20 round documents and 285 distinct findings. Those rounds live under `.sdlc/reviews/`, which this repository does not track, so the commands, the outputs and the figures below reproduce only in a checkout where those archives exist; elsewhere `build` and `grade` stop with a message that `--reviews` holds no multi-round chain. `build` skips, with a line on stderr naming it, any chain with a round whose `.meta.json` records no head, since the stand-in graph is built at each round's head; it builds the chains that can be anchored. The generated outputs are deliberately not committed either, because they quote the findings' text. None of these rounds came from an iterate run. So they carry no `**Origin:**` lines, no facets, and no `Remediates:` trailers on remediation commits. The spike fills each gap in a way that keeps the real field separate from the fill:

- **Subsystem**: resolved with `facets.resolve_subsystem` against a prototype `subsystems` map for this repository (`chains.SPIKE_SUBSYSTEMS`). With no map, nearly every finding falls back to `src` or `tests` and the axis says nothing.
- **Nature**: the reconciled answer of the agreement check's second run. A finding the two graders split on is left `unassigned`.
- **Origin**: round-1 findings are `baseline`. A later finding is `stated` when a consolidator wrote that it is the residue of an earlier finding's remediation ("raised anew as A4 and A5" in a closed-ledger bullet or a dispositions row; 15 such pairs across the chains). Every other later finding is `unrecorded`. A recorded `**Origin:**` line would take precedence.

## The overview

`overview.html` holds one section per chain, with a selector, and these views:

1. **Alluvial chart.** Columns per round, open findings stacked by tier. Outflows go to closed, rejected, reverted and `vanished` (a finding a round dropped without recording why; none did). Inflows come from regression, stated, latent, undetermined and unrecorded.
2. **Open findings by origin.** A stacked bar per round.
3. **Subsystem × nature heatmap.** Over the chain's distinct findings, on a one-hue ramp.
4. **Causal graph.** Remediation → regression edges. Solid edges are stated or established; dashed edges are suspected by the graph hint, in its exact variant (see **The suspected-regression hint**), so the page shows the narrower set of suspicions.
5. **Architectural view.** Open findings per knowledge-graph layer, per round, taken from the overlays. Optional: it renders only when overlays are passed in.
6. **Findings timeline.** One row per finding and one column per round, showing tier or outcome. This is the table view behind the charts.

What it shows on these chains:

- The churn is in the fresh reviewers, not the remediations. Every chain closes almost everything it is given: 19 of 20, 12 of 13, 20 of 22. Yet each later round opens nearly as many findings as it closes, and most of them are `unrecorded`. A count reads that as slow progress. The alluvial chart shows a near-complete turnover instead.
- The heatmap separates the chains in a way a count cannot. #40's first review is `correctness` in the iterate engine. #43's second review is `docs-drift` across docs, server and engine, plus `style` and `test-gap` in tests.
- Where consolidators noted residues (#43), the causal graph is readable. A1 → A4, A5 and A6 → A14 are each a remediation finishing only half its job.

## `findings-overlay.json`

One overlay per review, written next to its ledger, for the review's latest round (`overlay.build` produces any round). `build` writes it as `findings-overlay.json` beside `iterate.json` under `--out/issue-#<N>/review-<review #>/`, mirroring the review's own directory. It follows `diff-overlay.json`: it names graph nodes and never edits the graph.

```json
{
  "version": "0.1.0",
  "kind": "findings-overlay",
  "generatedAt": "<ISO timestamp>",
  "graphCommit": "<sha the graph was built at>",
  "ledger": ".sdlc/reviews/issue-#<N>/review-<#>/iterate.json",
  "round": 2,
  "document": ".sdlc/reviews/issue-#<N>/review-<#>/round-2.md",
  "nodes": { "function:src/sdlc/attribution.py:subsystems_of": [{ "id": "B8", "tier": "blocking", "nature": "docs-drift" }] },
  "layers": { "layer:docs": { "findings": ["A17", "A21", "A27"], "tiers": { "advisory": 3 } } },
  "unanchored": [],
  "remediates": [{ "finding": "A1", "node": "section:src/sdlc/AGENTS.md:the-sdlc-reviews-convention", "round": 2 }],
  "regressionOf": [{ "id": "B8", "of": ["B7"], "basis": "stated" }, { "id": "A17", "of": ["A1"], "basis": "suspected", "distance": 0 }],
  "changedNodeIds": ["<every node holding an open finding>"],
  "affectedNodeIds": ["<their one-hop neighbours>"]
}
```

- **`nodes` and `layers`.** The finding ids and tiers anchored at each node, and rolled up to each layer. Each finding is anchored with `facets.anchor_for` against the graph of the round it was first written in. A recorded `**Anchor:**` line would take precedence. Every one of the 285 findings anchored on the stand-in graph.
- **`regressionOf`.** Each entry carries a `basis`: `established` (an `**Origin:**` regression from #42's counterfactual check), `stated` (a consolidator's residue note) or `suspected` (the graph hint). This keeps the three evidence levels apart; the overview draws them differently.
- **`remediates`.** Pairs each closed finding with the node it was anchored to. With `Remediates:` trailers it would pair each remediation commit with the nodes that commit changed. The archived chains have none.
- **`changedNodeIds` / `affectedNodeIds`.** The diff overlay's own two keys, so the graph tool's dashboard can load the file renamed to `diff-overlay.json` with no change on its side. The dashboard's guard accepts any object whose `changedNodeIds` is a non-empty array and whose `affectedNodeIds` is an array. It would then highlight nodes holding open findings as "changed", and their neighbours as "affected". It cannot show tier, nature, round or flow.

### The stand-in graph

The repository's own `.understand-anything/knowledge-graph.json` predates the `src/sdlc/` layout. `facets.load_graph` reads it as `stale` for every archived round, so it anchors nothing. Regenerating the real graph at each round's HEAD means one LLM run per round. So `graph.py` builds a deterministic stand-in that `facets.load_graph` accepts as `current`, which is the only contract the review pipeline holds with a graph. A `section:` id is the file and the heading's slug, with an ordinal for a slug repeated within the file and no line number, so a heading that moves between rounds keeps its id and a finding anchored on it in an earlier round is still found in a later round's graph. Its layers are the subsystems, so here the architectural view mirrors the subsystem axis. A real graph's layers would differ, and that difference is why layers stay a render-time view and are never a facet.

### The suspected-regression hint

As the issue states it: a finding new in round `k` whose anchor is within one hop of a node the remediation before round `k` changed, and whose origin no counterfactual check established. The finding is flagged with the earlier findings closed near the same change; a rejected or vanished finding had no code changed for it, so it is never a candidate cause. The hint was measured against the 15 residue pairs the consolidators stated. Those pairs are the only cause → effect record the archived chains hold, and an incomplete one, so precision against them is a lower bound.

| Variant | New findings flagged | Stated residues flagged | Candidate pairs | Stated pairs among them |
|---------|----------------------|-------------------------|-----------------|-------------------------|
| One hop (as specified) | 108 of 128 (84%) | 14 of 15 | 468 | 11 of 15 |
| Exact: anchor changed, cause anchored on a changed neighbour | 82 of 128 (64%) | 11 of 15 | 160 | 7 of 15 |

The hint catches nearly every real residue, but it flags almost everything, so it does not discriminate. The reason is structural: a later round's fresh reviewers read the code the remediation just changed, so nearly every new finding sits next to a change. Narrowing it to exact changed nodes still flags two in three findings and loses residues. Graph proximity cannot separate a regression from a fresh look at changed code. Only the counterfactual check (#42) can.

The two artifacts carry different variants. The overlay's `regressionOf` carries the one-hop suspicions, because the overlay is the record and the one-hop form is the hint as the issue specifies it. The overview's causal graph draws the exact variant, because one-hop suspicions on these chains would bury the stated edges under hundreds of dashed ones. A reader comparing the page with the overlay therefore sees fewer suspected edges on the page.

## Facet reliability

Before `nature` is used for anything, the issue asks for the consolidator's assignment to be run twice, blind, over archived rounds, dropping any category with agreement below about 80%. Agreement per category is positive specific agreement, `2·both / (a + b)`. That is the symmetric form of "the second grader reproduced it N of M times", the measure understand-wool used to withdraw its unreliable verdict. A category assigned fewer than six times across both graders is reported as unmeasured, since one disagreement there moves it by tens of points.

**Run 1, the shipped taxonomy (285 findings):** raw agreement 90.4%, Cohen's kappa 0.883, over the 282 findings both graders answered. Three findings were left unanswered by one grader, and count toward neither figure.

| Category | Grader A | Grader B | Both | Agreement |
|----------|----------|----------|------|-----------|
| `correctness` | 72 | 75 | 64 | 87% |
| `contract` | 5 | 6 | 4 | **73%** |
| `error-handling` | 25 | 25 | 23 | 92% |
| `test-gap` | 22 | 25 | 21 | 89% |
| `intent-mismatch` | 7 | 5 | 4 | **67%** |
| `docs-drift` | 70 | 67 | 64 | 93% |
| `security` | 1 | 0 | 0 | unmeasured |
| `performance` | 1 | 1 | 1 | unmeasured |
| `maintainability` | 46 | 46 | 43 | 93% |
| `style` | 34 | 33 | 31 | 93% |

The commonest disagreements (`grade` writes them to `run.json` as `confusions`) were `correctness` ↔ `docs-drift` (7), `correctness` ↔ `intent-mismatch` (3), `correctness` ↔ `error-handling` (3) and `style` ↔ `test-gap` (3).

**The adjustment** (`src/sdlc/nature-taxonomy.md`, copied byte for byte into the review template and AGENTS.md):

- `contract` and `intent-mismatch` are dropped. Both fell below 80%, and their disagreements were mostly with `correctness`.
- `correctness` absorbs `contract`: it now reads "the code computes the wrong result, misbehaves at runtime, or breaks what its callers or readers rely on".
- The wider `correctness` has a cost. Nature's only mechanical use is the iterate loop's displaced-problem check (`attribution.displaced_problem`), which escalates when a new regression at a different reference shares the remediated finding's nature. It now matches any two `correctness` findings, the largest category in run 2 (97 and 92 of 285), so it will fire more often than under the old split. That is accepted for now, and the cross-model re-measure under **Remaining work** checks the check's firing rate as well as agreement.
- `intent-mismatch` needs no new home. An implementation that does something other than what the issue asked for is already recorded twice: by the blocking tier's definition, and by a `criterion` basis.
- `docs-drift` gains the tie-breaker its largest confusion lacked: "and the repair changes only the prose". In this project skills are agent-facing behaviour, so "a skill disagrees with the behaviour" was readable either way.
- `security` and `performance` stay unmeasured. They were assigned one or two times in 285 findings; rare does not mean unreliable. They are kept and flagged for re-measurement once chains supply them.

**Run 2, the adjusted taxonomy (fresh graders, new shuffles):** raw agreement 92.3%, Cohen's kappa 0.902, over the 284 findings both graders answered. One finding was left unanswered.

| Category | Grader A | Grader B | Both | Agreement |
|----------|----------|----------|------|-----------|
| `correctness` | 97 | 92 | 90 | 95% |
| `error-handling` | 22 | 21 | 20 | 93% |
| `test-gap` | 24 | 22 | 20 | 87% |
| `docs-drift` | 61 | 62 | 57 | 93% |
| `security` | 0 | 1 | 0 | unmeasured |
| `performance` | 1 | 1 | 1 | unmeasured |
| `maintainability` | 45 | 48 | 44 | 95% |
| `style` | 34 | 38 | 30 | 83% |

Every measured category now clears 80%. `style` ↔ `test-gap` (5) is the remaining soft boundary: a test-guide rule broken in a test is both. It is worth watching, but it does not fall below the bar.

Caveat: both graders are the same model with the same brief, and the epic itself notes such graders are not independent. This measures reproducibility, not validity, and is an upper bound on agreement. The two graders also shared the user-level context `grade` does not isolate (user instructions, auto-memory, hooks and user-scope MCP servers), an unstated common input that can only raise agreement. A cross-model or human second grader is the stronger check. Run 2 is also in-sample: it grades the same 285 findings run 1 measured, and the adjustment (the `docs-drift` tie-breaker above all) was written from run 1's own disagreements. So run 2 shows the adjusted wording is reproducible on those findings, not that it generalises to new ones. The re-measure the recommendation asks for, on chains this adjustment never saw, is what would show that.

## What the ledger is missing

To draw these views from the ledger alone, the spike had to add four things the ledger does not record:

- **Per finding, `title` and `reference`.** Without them every view needs the round documents beside the ledger.
- **Per round, the ids `rejected` this round.** The ledger records dispositions, which are empty for documents whose dispositions table predates the parsed form.
- **The per-round `outcome` of every finding open in the round before.** Carried, closed, rejected, reverted or vanished. The alluvial chart is drawn from this.
- **The consolidator's stated residues.** In these chains they are the only cause → effect record, and they live in free prose.

## Recommendation

**Where the overview lives: an `sdlc_review_overview` tool, not an appendix to the review document.**

- The overview spans rounds, but a review document is one round and is never modified once written. An appendix would either be stale in every earlier round or re-rendered into each new one.
- The review document is the largest artifact in the pipeline. Its outline is injected into `--verify` and `implement --review`, and this page is 270 KB for eight chains. An appendix would cost every consumer and serve none of them, since no consumer acts on a chart.
- The overview is deterministic from the ledger, so it belongs with the deterministic tools. The tool would be `sdlc_review_overview(<target>, review=<#>)`: no LLM step, no gate. It would write `overview.html` and `findings-overlay.json` beside `iterate.json` in the review's `review-<#>/` directory, and return their paths and a one-line summary per round. The iterate run's final report would print that summary and link the page. For chains with no ledger (manual `--verify` chains, like these), the tool would derive one from the round documents exactly as `chains.build_ledger` does.

**Dashboard integration: not justified now.**

- The dashboard understands only changed and affected nodes. The overlay already reaches it with no change on either side, by repeating those two keys, so a reader can see which parts of the architecture hold open findings.
- Showing tier, nature, rounds or flows would mean changes to a third-party plugin's dashboard, for views the self-contained page already draws. Those views do not need the graph at all.
- The graph's real cost is freshness. It was stale for every archived round, and keeping it current is an LLM run per round. The overview should never depend on it: the overlay is an optional extra when a current graph exists.

**The suspected-regression hint: do not ship it.** It flags 84% of new findings. It is not wrong, just uninformative, and a hint that is always on teaches readers to ignore it. Attribution should rest on the counterfactual check where iterate runs it. Outside iterate, the residue relation consolidators already write in prose should become a recorded field.

**Nature: keep the adjusted taxonomy, and re-measure** when the first iterate chains carry consolidator-assigned natures, with a second grader from another model. Those chains are out of sample, so the re-measure also tests whether the adjustment generalises.

### Remaining work

Filed as #50: the tool, the ledger additions, the residue line and the overlay shipped there; the re-measure is supported by `remeasure` but has not been run.

The work the spike handed on, as listed for the follow-up (all but the re-measure shipped in #50):

- **The `sdlc_review_overview` tool and its views.** A deterministic tool that writes `review-<#>/overview.html` beside the ledger, with the alluvial chart, open findings by origin, the subsystem × nature heatmap, the causal graph, the findings timeline and the optional layer view, deriving a ledger from the round documents when no iterate run wrote one.
- **The ledger additions.** Per finding `title` and `reference`; per round `rejected` and `outcomes`; and a schema bump.
- **The recorded residue relation.** A field for the "raised anew as" relation consolidators now write in prose, kept distinct from an `established` regression.
- **The overlay, written only beside a current graph.** `review-<#>/findings-overlay.json` as specified above, with `remediates` paired from `Remediates:` trailers.
- **The cross-model `nature` re-measure.** Once iterate chains carry consolidator-assigned natures, with a second grader from another model, dropping any category below 80%, running the graders with `--bare` and `--strict-mcp-config` so no user-level context reaches them, measuring `security` and `performance`, measuring how often the displaced-problem check fires now that `correctness` absorbs `contract`, and testing the `correctness` ↔ `docs-drift` boundary: `correctness`'s "breaks what its callers or readers rely on" literally overlaps a docstring or skill that states something false, which `docs-drift`'s tie-breaker settles by a prose-only repair.
