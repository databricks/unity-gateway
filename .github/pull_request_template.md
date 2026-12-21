## Checklist before requesting review

- [ ] Comment `/ug-review` and address the comments.
- [ ] Comment `/integration-test <sha>` with the full 40-character reviewed head SHA and address any failures.

## Babysit PR to get merged

Optional, for maintainers' same-repo branches only (fork PRs, non-member authors, drafts and PRs not based on `main` are ignored without any comment, because `/integration-test <sha>` runs PR code with CI secrets): add the `babysit` label and the PR babysitter works the PR toward merge-ready. Removing the label stops further babysitter actions but does not cancel auto-merge or remove a PR from the merge queue; cancel those separately in GitHub.

- Resolves merge conflicts with `main`.
- Addresses `/ug-review` comments and resolves the threads.
- Retries flaky CI and attempts fixes for real failures.
- Re-posts `/ug-review` and `/integration-test <sha>` on the latest commit.
- Requests squash auto-merge when merge-ready; GitHub may merge immediately or enqueue it. Approval is left to reviewers and the Approval Factory.
- Escalates with `babysit:needs-human` when stuck; remove that label to let it try again with fresh attempt counters. Cancel any pending auto-merge or queue entry separately if the PR must not merge.

> **Note:** If this is your first time contributing to unity-gateway, please request a maintainer to comment for you. Only Databricks org members can comment `/integration-test <sha>`, because it runs your changes with CI secrets; ask a maintainer to run it with the full 40-character head SHA after they review your changes.
