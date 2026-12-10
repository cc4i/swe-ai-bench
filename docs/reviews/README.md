# Stage 5: PR Review Reports (`docs/reviews/`)

This directory houses version-controlled, evidence-based **Stage 5 PR review reports** produced by the `pr-review` skill, the `verifier` subagent, and human code owners.

## Schema & File Naming
- Follow [`../templates/review.template.md`](../templates/review.template.md) with YAML front matter (`slug`, `kind: report`, `status: final`).
- Name files `YYYY-MM-DD-<slug>-review.md`.
- `.sdlc/scripts/check_docs_chain.py` validates review artifacts and `.sdlc/scripts/generate_docs_index.py` indexes them in `docs/INDEX.md`.
