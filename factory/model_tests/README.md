# Model tests

Tests `ug claude` and `ug codex` against `system.ai` models on a clean GitHub runner. Each agent has
its own workflow, started by hand:

    gh workflow run claude-model-compatibility.yml -f models=families -f run_id=my-run-1
    gh workflow run codex-model-compatibility.yml -f models=families -f run_id=my-run-1

- `models`: `families` (the first model of each family, the default), `all`, or a comma-separated
  list of names from `models.txt`.
- `run_id`: any ID you choose. It appears in the run's name, so you can find the run again.

Then download the results:

    gh run download <run> -n claude-model-compatibility

## Checks

Each model runs in a fresh home and folder, and a failed check is retried once.

- `prompt`: a short question gets the right answer.
- `tool_call`: the agent reads `input.txt`, fixes `calc.py` and runs its test. The runner judges the
  fix with its own copy of the test.
- `right_model` stays `NOT RUN`. The job can't read the gateway's usage records, and the model name
  in a response may only repeat the requested one. Claude Code's saved response names are recorded in
  `reported_models` as a hint. A pair that works is therefore `PARTIAL`, never `PASS`.
- `multi_turn` and `streaming` aren't covered yet.

A failing model is a result, so it doesn't fail the job. The job fails when the login or its budget
stops working, or when nothing could be tested.

## Results

The `<harness>-model-compatibility` artifact holds `<harness>-<date>.json`, one row per model. Every request
carries the tag `ug_factory_case`, equal to the row's `case_id`. `workspace` is always
`CI workspace`: don't merge these results with another workspace's without saying so.

## Everything here is public

Anyone signed in to GitHub can read the logs and artifacts.

- List a model in `models.txt` only if its name is already public, for example in the Databricks
  model docs. The runner refuses other names without printing them.
- Raw agent output is never printed or uploaded. Error excerpts have tokens, addresses, paths, IDs
  and unlisted model names removed.

## Files

- `run.py`: the runner. Tests: `tests/test_model_tests_runner.py`.
- `claude.json`, `codex.json`: how to launch each agent.
- `models.txt`: the models the job may test.
- `.github/workflows/model-compatibility.yml`: the job every harness shares.

To add an agent, add its `<harness>.json`, its name in `HARNESSES` in `run.py`, and a small
`<harness>-model-compatibility.yml`.
