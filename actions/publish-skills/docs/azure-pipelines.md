# Publish skills from Azure Repos with Azure Pipelines

Run the same Python publisher used by the GitHub Action in your Azure DevOps
pipeline. Your skills stay in Azure Repos. Downloading the public publisher does
not require a GitHub account, token, mirror, or GitHub service connection.
Databricks authentication and Unity Catalog permissions are required separately.

## 1. Prepare Databricks access

Follow [Prepare Databricks access](authentication.md#1-prepare-databricks-access)
for an existing catalog/schema with managed storage and a publishing service
principal assigned to the workspace. Grant `USE CATALOG`, `USE SCHEMA`, and
`CREATE VOLUME`, plus `READ VOLUME` and `WRITE VOLUME` on existing skills it updates.
Confirm skills are enabled and workspace compliance/network policies allow this use.

This example uses Databricks OAuth machine-to-machine authentication. Generate a
**Databricks-managed OAuth secret** for the publishing principal, as described in
[OAuth M2M](authentication.md#2b-databricks-oauth-m2m). An Entra application secret
is a different credential and cannot be substituted here. GitHub OIDC configuration
and `github-oidc` authentication do not apply to Azure Pipelines. An Azure federation
variant requires its own configuration and validation and is not provided here.

## 2. Protect publication in Azure DevOps

1. In **Pipelines > Library**, create the variable group `uc-skills-production`:

   | Name | Value | Secret |
   | --- | --- | --- |
   | `DATABRICKS_HOST` | Workspace base URL | No |
   | `DATABRICKS_CLIENT_ID` | Publishing principal application ID | No |
   | `DATABRICKS_CLIENT_SECRET` | Databricks OAuth secret | Yes |

1. Authorize only the publishing pipeline to use the group. Do not enable access
   for all pipelines. Protect the variable group with a **Branch control** check
   allowing only `refs/heads/main` and require branch protection. A YAML condition
   alone cannot protect credentials from a PR that changes the YAML.
1. Under **Pipelines > Environments**, create `uc-skills-production`. Configure a
   **Branch control** check for protected `refs/heads/main`, an **Exclusive lock**
   check, and any required approval. The template uses sequential locking so
   publications to this destination do not overlap. Every pipeline writing the
   same skills must use the same protected environment/lock.
1. Protect `main` with PR review and build validation. Restrict who can edit the
   variable group, checks, environment, and publishing pipeline. Rotate the OAuth
   secret before expiry. Use a dedicated principal with access only to the intended
   destinations. Grant a sharing group `MANAGE` and the required parent usage
   privileges if people other than the principal need to share published skills.

See Microsoft's [resource checks](https://learn.microsoft.com/en-us/azure/devops/pipelines/process/approvals?view=azure-devops)
and [variable groups](https://learn.microsoft.com/en-us/azure/devops/pipelines/library/variable-groups?view=azure-devops).

## 3. Add mappings and pipeline files

Add `skills.yaml` at the root of your Azure Repos repository:

```yaml
version: 1
skills:
  - path: skills/sql-guide
    target: acme.team_skills.sql-guide
  - path: .claude/skills/review
    target: acme.team_skills.code-review
```

Each mapped folder contains a valid `SKILL.md` and supporting files. Replace the
paths and targets with your own. Use separate targets for internal and external
skills and grant consumer groups access to the appropriate skills.

Copy [azure-pipelines.yml](../examples/azure-pipelines/azure-pipelines.yml),
[steps.yml](../examples/azure-pipelines/steps.yml), and
[publisher-requirements.lock](../examples/azure-pipelines/publisher-requirements.lock)
into `pipelines/` in your skills repository. Keep them beside each other. The reusable steps download the publisher
at a reviewed full commit SHA, install its pinned runtime dependencies into a
virtual environment, and invoke its existing CLI. The publisher revision is a read-only YAML variable, not a queue-time parameter.
Change it through a reviewed PR together with the dependency lock. The lock
contains a `# Publisher commit: <SHA>` header, and installation fails if that
header does not match the selected revision. This prevents silently retaining
a dependency lock for a different publisher revision.
The installer checks that the pinned commit is an ancestor of upstream `main`
before checking it out. Commits outside that history fail before installation.
Do not enable queue-time overrides for the publisher revision.

Dependencies, including transitives, are pinned with SHA-256 hashes in
`publisher-requirements.lock`. Installation requires matching wheel hashes.
To refresh the lock, run `uv pip compile actions/publish-skills/requirements.txt
--python-version 3.12 --generate-hashes --no-header --no-annotate
-o actions/publish-skills/examples/azure-pipelines/publisher-requirements.lock`
in a trusted Unity Gateway checkout, using your approved package index. Review
the dependency diff, prepend `# Publisher commit: <reviewed-publisher-SHA>`
to the lock, rerun the publisher tests and audit, and copy the new lock
to the skills repository. Do not resolve dependencies dynamically in production.

Update the trigger paths to include every mapped source folder. For the mapping
above, add `.claude/skills/*` alongside `skills/*`, `skills.yaml`, and `pipelines/*`.
Changes outside those filters do not automatically publish.

Create a pipeline from **Existing Azure Pipelines YAML file**, selecting
`pipelines/azure-pipelines.yml`. Microsoft-hosted Ubuntu runners need outbound
access to GitHub, the configured Python package index, and your workspace. Use an
approved self-hosted Linux pool for private workspace networking, and adjust
`pool` accordingly. The pipeline does not need a Databricks notebook or job.

For Azure Repos, YAML `pr` triggers are not supported. Under **Repos > Branches >
main > Branch policies > Build validation**, select this pipeline and make it
required. PR runs validate skill folders without passing Databricks credentials
to the publisher; the publishing stage runs only for `main`. Do not authorize
untrusted branches to bypass the variable-group or environment checks.

## 4. Publish and verify

1. Open a PR containing a sample skill and its mapping. The `Validate` stage must
   pass. Confirm that `Publish` is skipped and the validation report says
   `dry_run: true`. Dry runs do not check authentication, network access, or UC grants.
1. Merge to `main`. The validation stage runs first, followed by the protected
   deployment. Complete any configured approval. The report artifact contains
   per-skill status and the source commit. Confirm the skill exists in Catalog Explorer.
1. Run the pipeline again from `main` without changing source files. Expect
   `unchanged` with zero uploads/removals. Update a skill, merge, and verify the
   existing UC skill changes while its owner and grants remain intact.
1. Grant consumer groups `READ VOLUME`, plus parent `USE CATALOG`/`USE SCHEMA`,
   to share the published skills. Publication does not grant consumer access.

The default does not prune remote files or delete skills. Removing a mapping does
not delete its destination; renaming a target creates another skill. If a mapped
folder has stale remote files, publication fails before writing that skill. To
opt into pruning, add `--prune-files` to the publisher arguments only after
reviewing the deletion behavior in the [action README](../README.md). Updates are
not atomic. Inspect failed reports before retrying.

## Troubleshooting and validation scope

- Missing catalog/schema or permission errors: check the publishing principal's
  assignment and privileges on every mapped destination.
- OAuth errors: check the Databricks OAuth secret, application ID, expiry, and
  workspace URL. Do not print credentials or enable shell tracing.
- Blocked PR validation: check the Azure Repos build-validation policy. Publishing
  resource checks should allow only `main`; validation needs neither protected resource.
- Failed install: check the pinned publisher SHA and runner network/package-index access.
- Reports are uploaded even when publication fails after creating a report. If
  installation or configuration fails before report creation, artifact upload is
  skipped so it cannot add a misleading missing-path error.

The shared publisher has local SDK-over-HTTP tests and a manual live-workspace
roundtrip. These do not establish an Azure-hosted OAuth run. Validate this template
in your Azure DevOps project with the sequence above before production use.
