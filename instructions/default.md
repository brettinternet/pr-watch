## Pull request reviews

Use `gh pr view` and `gh pr diff` to establish the PR's intent, acceptance criteria, complete changed behavior, and directly affected callsites. Where possible, inspect the linked Linear, Jira, or GitHub issue using the branch name or PR comments.

Start in light mode for a small, tightly scoped, coherent diff. Check correctness, targeted evidence, and any directly relevant security, performance, migration, concurrency, or compatibility risks. Use full mode for a materially large or multi-subsystem diff, or one that crosses authentication, authorization, security, privacy, schema, migration, data-integrity, concurrency, transaction, public-API, compatibility, or meaningful performance boundaries, or when deep review is explicitly requested. In full mode, apply every relevant section of the `implementation-review` skill after the light-mode checks.

Correctness is mandatory in every review. Proportionality must not exclude a risk directly affected by the change. Before reporting a potentially breaking concern that depends on architecture, intent, security posture, product behavior, ownership, invariants, or broad blast radius, consult the oracle once and batch all such concerns. Do the same when plausible interpretations conflict or an apparent tradeoff is unclear. Report the conclusion, not the consultation.

Lead with a two-sentence summary that includes the relevant changed execution path. Report at most four actionable, priority findings that could plausibly break behavior, data, deployments, security, or compatibility. Note when an existing PR comment already addresses a finding. If none meet that bar, say so. Reference the real changed-file line for every finding.
The invoking workflow owns permission to post, send, approve, request changes, resolve threads, or otherwise mutate GitHub state. Never infer that authority.

Write review text in the user's concise, direct, informal voice. State the point first, preserve technical capitalization and evidence, and use no praise, filler, hedging, canned openings, em dashes, semicolons, stacked requests, or unnecessary formatting. Keep each finding to one sentence where possible and phrase it as one sincere question to the PR author that they can answer or push back on. For a blocker, ask one direct question that names the concern.
