# Agent Notes

- Keep local agent skills and private tool config out of Git. `.agents/`, `.codex/`, and `skills-lock.json` are intentionally ignored.
- Work from the current spec, handoff notes, and open GitHub issues before starting new implementation.
- After completing a set of issues, commit and push the branch, then review the branch against `main` for scope, tests, private files, and merge conflicts.
- When a batch of PRs is ready and its tests and CI pass, have ONE reviewer agent (`pr-reviewer`, if it is installed) look over the whole batch before merging. Do not start one per PR. Fix anything real it finds and let the same agent re-check only the fixes.
- If the branch is clean, tests pass, the review finds no issues, and GitHub reports no conflicts, merge the PR before starting the next issue batch.
- Prefer small, focused branches and PRs tied to issue numbers. Close completed issues only after the relevant branch is verified or merged.
- Before a new conversation continues the work, check branch status, open PRs, open issues, and the latest handoff/spec files.
