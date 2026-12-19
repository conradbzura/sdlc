"""Run the spike: ``python -m spikes.findings_overview {grade,build} …``.

``grade`` runs the double-blind nature check over the archived multi-round
chains and writes both graders' answers and the agreement statistics.
``remeasure`` grades the consolidator-assigned natures of the chains that
carry them against one isolated grader of another model.
``build`` derives each chain's ledger, the stand-in graph per round, the
overlays and the suspected-regression hints, and renders the overview.
Every output goes under ``--out``; nothing is written to the repository.
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from sdlc import ledger as ledger_module
from sdlc import pr_state

from . import chains, graph, natures, overlay, overview


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="python -m spikes.findings_overview")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("grade", "build", "remeasure"):
        command = sub.add_parser(name)
        command.add_argument("--reviews", type=Path, default=Path(".sdlc/reviews"))
        command.add_argument("--out", type=Path, required=True)
    sub.choices["grade"].add_argument("--taxonomy", type=Path, default=pr_state.NATURE_TAXONOMY_PATH)
    sub.choices["grade"].add_argument("--model", default="opus")
    sub.choices["remeasure"].add_argument("--model", default="sonnet", help="the second grader's model")
    sub.choices["build"].add_argument("--repo", type=Path, default=Path("."))
    sub.choices["build"].add_argument("--natures", type=Path, help="a run.json written by `grade`")
    args = parser.parse_args(argv)
    found = [c for c in chains.discover(args.reviews) if len(c.documents) > 1]
    if not found:
        parser.exit(2, f"no review chain of more than one round under --reviews {args.reviews}\n")
    args.out.mkdir(parents=True, exist_ok=True)
    if args.command == "grade":
        grade(found, args.out, args.taxonomy, args.model)
    elif args.command == "remeasure":
        remeasure(found, args.out, args.model)
    else:
        build(found, args.out, args.repo, args.natures)


def grade(found: list[chains.Chain], out: Path, taxonomy: Path, model: str) -> None:
    """Run two blind graders per issue and write ``run.json``.

    ``run.json`` holds both graders' answers, the agreement statistics, the
    categories to drop and the commonest disagreement pairs.
    """
    batches = {}
    for issue in sorted({c.issue for c in found}):
        batches[issue] = natures.items([c for c in found if c.issue == issue])
        (out / f"items-{issue}.json").write_text(json.dumps(batches[issue], indent=1))
    jobs = [(issue, grader, seed) for issue in batches for grader, seed in (("a", 1000 + issue), ("b", 2000 + issue))]
    with tempfile.TemporaryDirectory() as cwd:

        def run(job: tuple[int, str, int]) -> str:
            issue, grader, seed = job
            text = natures.grade(batches[issue], seed, model=model, cwd=Path(cwd), taxonomy=taxonomy)
            (out / f"answer-{issue}-{grader}.txt").write_text(text)
            return text

        # Each paid answer is on disk as soon as its grader returns, so one
        # grader failing loses no other's; the pool finishes every job before
        # the failure surfaces, and nothing is parsed until all are written.
        with ThreadPoolExecutor(len(jobs)) as pool:
            futures = [pool.submit(run, job) for job in jobs]
        answers = [future.result() for future in futures]
    allowed = natures.values(taxonomy)
    graders: dict[str, dict[str, str]] = {"a": {}, "b": {}}
    for (issue, grader, _), text in zip(jobs, answers):
        keys = [item["key"] for item in batches[issue]]
        graders[grader].update(natures.parse_answer(text, keys, allowed))
    stats = natures.agreement(graders["a"], graders["b"], allowed)
    run = {
        "a": graders["a"],
        "b": graders["b"],
        "stats": stats,
        "dropped": natures.dropped(stats),
        "confusions": natures.confusions(graders["a"], graders["b"]),
    }
    (out / "run.json").write_text(json.dumps(run, indent=1))


def remeasure(found: list[chains.Chain], out: Path, model: str) -> None:
    """Grade the consolidators' natures against one isolated grader of ``model`` and write ``remeasure.json``.

    The consolidators' assignments are grader ``a``; grader ``b`` runs with
    ``--bare`` and ``--strict-mcp-config``, so no user-level instructions,
    auto-memory, hooks or user-scope MCP servers reach it. ``remeasure.json``
    holds the agreement per category (``security`` and ``performance``
    included), the categories to drop, the disagreement pairs with the
    ``correctness`` ↔ ``docs-drift`` count apart, and the displaced-problem
    nature test's match rate.
    """
    consolidator = natures.assigned(found)
    issues = sorted({c.issue for c in found if any(k.startswith(f"{c.key}.") for k in consolidator)})
    if not issues:
        sys.exit("no chain under --reviews carries consolidator-assigned natures")
    graded: dict[str, str] = {}
    with tempfile.TemporaryDirectory() as cwd:
        for issue in issues:
            batch = [i for i in natures.items([c for c in found if c.issue == issue]) if i["key"] in consolidator]
            text = natures.grade(batch, 3000 + issue, model=model, cwd=Path(cwd), isolated=True)
            (out / f"remeasure-{issue}.txt").write_text(text)
            graded.update(natures.parse_answer(text, [i["key"] for i in batch]))
    a = {k: v for k, v in consolidator.items() if k in graded}
    stats = natures.agreement(a, graded)
    pairs = natures.confusions(a, graded, top=50)
    run = {
        "model": model,
        "a": a,
        "b": graded,
        "stats": stats,
        "dropped": natures.dropped(stats),
        "confusions": pairs,
        "correctness_docs_drift": sum(n for x, y, n in pairs if {x, y} == {"correctness", "docs-drift"}),
        "displaced": natures.displaced_matches(found),
    }
    (out / "remeasure.json").write_text(json.dumps(run, indent=1))


def build(found: list[chains.Chain], out: Path, repo: Path, natures_run: Path | None) -> None:
    """Write each chain's ledger, overlay and hint evaluation, and the overview page."""
    agreed = {}
    if natures_run is not None:
        run = json.loads(natures_run.read_text())
        agreed = natures.reconciled(run["a"], run["b"])
    ledgers, overlays, hints, evaluation = [], {}, {}, {}
    with tempfile.TemporaryDirectory() as scratch:
        for chain in found:
            ledger = chains.build_ledger(chain, repo, agreed)
            heads = [record["head"] for record in ledger["rounds"]]
            # A round written before the metadata record existed has no head
            # to build its graph at, so its chain cannot be anchored: skip it,
            # visibly, and build the chains that can be.
            headless = [record["round"] for record in ledger["rounds"] if not record["head"]]
            if headless:
                print(f"skipping chain {chain.key}: round {headless[0]} records no head", file=sys.stderr)
                continue
            raw = [graph.build(repo, head) for head in heads]
            loaded = [graph.load(g, Path(scratch) / f"{chain.key}-{i}", h) for i, (g, h) in enumerate(zip(raw, heads))]
            changed = [set()] + [graph.changed_nodes(repo, raw[i], heads[i - 1], heads[i]) for i in range(1, len(heads))]
            anchor = overlay.anchors(ledger, loaded)
            one_hop = overlay.suspected(ledger, raw, changed, anchor)
            exact = overlay.suspected(ledger, raw, changed, anchor, exact=True)
            evaluation[chain.key] = {
                "one_hop": overlay.evaluate(ledger, one_hop),
                "exact": overlay.evaluate(ledger, exact),
            }
            rounds = [overlay.build(ledger, raw[i], i, anchor, one_hop) for i in range(len(heads))]
            # Mirror the review's own layout: `review-<#>/iterate.json` and
            # `review-<#>/findings-overlay.json` under `issue-#<N>/`.
            target = out / f"issue-#{chain.issue}"
            pr_state.review_dir(target, chain.review).mkdir(parents=True, exist_ok=True)
            ledger_module.ledger_file(target, chain.review).write_text(json.dumps(ledger, indent=1))
            (pr_state.review_dir(target, chain.review) / "findings-overlay.json").write_text(json.dumps(rounds[-1], indent=1))
            ledgers.append(ledger)
            overlays[chain.key] = rounds
            hints[chain.key] = exact
    (out / "hint-evaluation.json").write_text(json.dumps(evaluation, indent=1))
    (out / "overview.html").write_text(overview.render(ledgers, overlays, hints))


if __name__ == "__main__":
    main()
