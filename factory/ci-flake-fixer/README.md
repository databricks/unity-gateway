# CI flake fixer

An opt-in factory skill that takes a CI job or PR URL, fixes established root causes,
and follows review and CI until the parent PR's current head is green and approved.
Independent flakes receive separate PRs. Unknown causes receive useful, privacy-safe
diagnostics while their cause and repair remain unresolved.

From a Unity Gateway checkout, ask your agent:

```text
Read and follow factory/ci-flake-fixer/SKILL.md for <CI-job-or-PR-URL>.
```

Executing the workflow publishes fix PRs and requests review. A diagnosis-only question
stays read-only; merging requires separate explicit authorization. Every primary,
follow-up and diagnostics-only PR receives `ci-flake-fix`, preserving existing labels.
The skill reports tracked open PRs immediately and keeps a journal for resumption;
monitoring lasts only for the active session.

Like `factory/pr-babysitter`, this directory is not packaged in the CLI wheel.
There is no marketplace plugin installation or recurring schedule.

[Offline behavior checks](evals.md) preserve the six scenarios from the
[original Universe plugin PR](https://2.gitspoke.cloud.databricks.com/databricks-eng-ghes/universe/pull/20039945).
The skill's workflow is preserved; its name and heading match its new factory location.
The plugin's Claude-specific model pin is omitted so either agent uses its selected model.
