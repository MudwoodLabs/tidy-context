# tidy-context: rules for agents

This repo is public. Every tracked file, commit message and PR description is public too, and the required `scan` check refuses private details in them.

## Proof before "ready"

- Tests are evidence, not proof. Before calling a change to a prompt, hook, skill or tool ready, run it from the branch in a real Claude Code session, save the output, and report each step PASS / FAIL / not measured. Anything not exercised that way is "not measured", whatever the tests say.
- Never call a PR ready, or merge it, while its running-app proof or (when it changes what a model reads or how one is called) its real-model proof is "not measured", unless the maintainer waives that item by name. A plain "merge" is not a waiver: say what is missing and ask. Canned or stand-in model answers don't count as real-model proof.
- Every PR body carries two lines: `Running-app proof:` and `Real-model proof:`, each `PASS (<where the evidence is>)`, `not applicable (<reason>)` or `waived by the maintainer`. The `proof lines` check (`.github/workflows/proof-lines.yml`, `scripts/check_proof_lines.py`) fails a PR without them and re-runs when the body is edited; it reads text and cannot tell whether the evidence is real. Write "waived by the maintainer" only when the maintainer waived that proof by name.
- A PR with nothing to run, or that no model reads, says "not applicable" with the reason. The prompts and skills are Markdown but they are the product, so they are not "docs only".
