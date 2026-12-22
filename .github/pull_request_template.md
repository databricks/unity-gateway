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

> **Note:** Only Databricks organization members and owners can trigger these commands. If you need a maintainer, ask them to post `/ug-review` and, after reviewing your changes, `/integration-test <sha>` with the full 40-character head SHA. Fork PRs get Open Code Review only. Polly runs on in-repository branches.
