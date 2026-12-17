<!-- nature-taxonomy:begin -->
**Nature legend** — what kind of problem a finding is, assigned by the consolidator, never by a reviewer. Exactly one value, settled by what the repair changes:

- `correctness` — the code computes the wrong result, misbehaves at runtime, or breaks what its callers or readers rely on.
- `error-handling` — a failure path is missing, swallowed, or reported wrongly.
- `test-gap` — behaviour that should be pinned by a test is not, or a test cannot fail.
- `docs-drift` — documentation, a skill or a docstring disagrees with the behaviour, and the repair changes only the prose.
- `security` — the change exposes data, trusts unchecked input, or widens access.
- `performance` — the change costs time, memory or tokens it does not need to.
- `maintainability` — structure, duplication or naming that makes the next change harder.
- `style` — a convention of a supplied guide is not followed.
- `none` — no category fits; say why after the value. A finding with no `**Nature:**` line is unassigned, which is a different thing.
<!-- nature-taxonomy:end -->
