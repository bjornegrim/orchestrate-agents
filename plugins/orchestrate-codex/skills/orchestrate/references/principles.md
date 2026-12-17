# Principles

Copy a principle into a brief only when its trigger fits the part: at most 3 per brief, one line each, under Files, Traps or Proof. None when none fits. Inline work gets them only in its review brief.

- **Premise.** Run `git log --oneline -20 -- <files>` per part. Two or more fixes of the same behaviour in those 20 commits: write their shared premise under Traps and test it directly as the first Proof step.
- **Same value elsewhere.** The part changes how a value or rule is computed or shown: list in Files every other screen, report, export and user-facing text that shows or describes it, as may only read unless the Goal covers them.
- **New state.** The task itself adds a state, mode or variant. Existing flags: keep that pattern and list under Traps every place that branches on them. Otherwise add a union variant with an exhaustive default (In TypeScript: `never`). Never refactor existing code for this.
- **Boundary.** The task reads new external input, or fixes a check of it: parse and normalise it once where it enters. In TypeScript: `unknown`, and no `as` before validation.
- **Reruns and writers.** Sync, background writes, import, deletion, migration or backup: say what happens if the step runs twice, stops halfway, or two writers (tabs, devices, workers) touch the same key. Prefer one writer or separate keys; imports get a dedupe key.
- **Build the lever, explain the number.**
  - A sweep or bulk edit ships with a rerunnable check script as its Proof.
  - A measured number ships with the decision it changes, what limits it, the noise floor and repeated alternating runs.
