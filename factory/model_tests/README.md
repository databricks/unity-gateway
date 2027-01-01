# Model tests

Tests `ug claude` and `ug codex` against `system.ai` models on a clean CI runner. Each agent has
its own workflow, started by hand:

    gh workflow run claude-model-compatibility.yml -f models=families -f request_id=my-run-1
    gh workflow run codex-model-compatibility.yml -f models=families -f request_id=my-run-1

- `models`: `families` (the newest model of each family, the default), `all`, or a comma-separated
  list of live model names.
- `request_id`: any ID you choose. It appears in the run's name, so you can find the run again.
- `version`: an exact agent version, such as `1.2.3`, to test an older release. Empty tests the
  newest. Antigravity doesn't have this input, because each of its builds needs a stored checksum.
- `provider` (Claude Code, Codex and Copilot): who serves the models. See
  [External providers](#external-providers) and [Model locations](#model-locations).
- `target`: `prod` (the default) or `staging`. A staging run uses the repo's `staging`
  environment, which admits only protected branches: it logs in as that environment's service
  principal (its `STAGING_TEST_WORKSPACE`, `STAGING_CLIENT_ID` and `STAGING_CLIENT_SECRET` secrets,
  all secrets because Actions prints variables in the logs), minting a new token before each one expires. It gets none of the
  prod credentials, and stops with a setup error when a staging one isn't set, saying which of the
  three arrived (never their values). Each harness's workflow passes the three by name, because a
  called workflow gets an environment secret only when its caller does. Its results go to `<harness>-[external-]staging-model-compatibility`, and each row and the summary
  say `"target": "staging"`. A prod run's results are unchanged.
- `ug_headers`: extra `Name: value` request headers, one per line, that ug and the agent send as
  `UG_HEADERS`, such as a test deployment's routing header. Staging runs only; a prod run with them
  stops with a setup error. The runner reads them from the event file and masks their values in the
  logs, but the values are public: anyone who can read the repo can see dispatch inputs. So name only
  a short-lived test deployment with a neutral id, set up for that run and removed after it, and
  never a credential. Test anything that must stay private from a local run instead. Results say `"ug_headers": true`, never the values. Only
  a harness whose file sets `forwards_ug_headers` takes them, because the others' model requests
  would go elsewhere without them and pass for the headers' target. Only those harnesses' workflows
  offer the input. Today they are Claude Code, Codex, OpenCode, Kilo, Copilot, Antigravity and Pi.
- `blocked_prompt` (off by default): runs the [blocked-prompt check](#blocked-prompt) instead of the
  prompt and tool-call checks. Every harness's workflow offers it. Pick Gemini models: others aren't
  blocked, so they show `NOT BLOCKED`. It can't be combined with `deferred_tool`.
- `deferred_tool` (Claude Code): also run the [`deferred_tool` check](#checks). Off by default. A
  harness whose file has no `deferred_tool` command stops with a setup error, and only those
  harnesses' workflows offer the input. Results show a `Deferred tool` column, and the summary file
  says `"deferred_tool": true`.

Then download the results:

    gh run download <run> -n claude-model-compatibility

## Which models

There is no list to maintain. Each run reads the workspace's live `system.ai` models through ug's own
discovery and keeps the chat models, judged by the API types the listing gives.

It then reads the names in Databricks'
[public model docs](https://docs.databricks.com/aws/en/machine-learning/foundation-model-apis/supported-models)
and tests only models found there. The others are reported as a count, never by name. If the docs
can't be read, or name far fewer models than expected, the run stops with a setup error.

## External providers

Unity Gateway can also reach a model through a Model Provider Service, which ug uses with
`ug <harness> --provider <service>`. To test those models, choose a `provider`:

    gh workflow run codex-model-compatibility.yml -f provider=openai -f models=gpt-6-luna

Add `--ref <branch>` to test a branch before it merges.

- `databricks` is the default and tests `system.ai` models. `external` tests every other provider
  that has no `login` of its own, and `anthropic` tests the Anthropic models.
- `providers.json` lists the services and their models, by the API that serves each one. `all`
  means every listed model. `families` leaves out a service's `on_request` models, which cost
  more, and `models` also takes exact listed IDs, those included. The logs and
  results are public, so list only names that are already public. Every other service and model name
  that the login can list is removed from errors, and so is any other word shaped like a model name.
  The run stops if that list is incomplete.
- A service with a `login` has a workspace of its own. `login` is the prefix of three environment
  variables: `<prefix>_WORKSPACE`, `<prefix>_CLIENT_ID` and `<prefix>_CLIENT_SECRET`. A run whose models all
  come from such entries makes one Gateway from that login, with OAuth client credentials, whatever
  the target. Its rows and summary say `"workspace": "Anthropic MPS workspace"` and
  `"target": "staging"`, even for a prod run. `ug_headers` still needs a staging target. A missing
  secret stops the run with a setup error that says which of the three arrived (true or false),
  never their values. `external` leaves these services out, so a run never mixes two workspaces.
- `anthropic` runs the Anthropic models of the company-key service, in its login's workspace. Its
  `families` run is `claude-haiku-4-5-20251001` only. The other models are `on_request`, so they run
  when named with `models=`, or with `all`. Its workspace and client id are integration's
  `anthropic-mps` constants; only `UG_ANTHROPIC_MPS_CLIENT_SECRET` is a secret, and the workflow
  passes all three only when `provider` is `anthropic`. Those runs queue per harness on that
  workspace, apart from the target's own runs.
- Every listed model must take tool calls, because each check has the agent use its tools.
  Left out on purpose:
  - `writer.palmyra-vision-7b` on Bedrock Runtime: Bedrock serves no tool calls for it, and
    its output is capped at 4096 tokens.
- `ug claude`, `ug codex`, `ug copilot`, `ug opencode`, `ug kilo`, `ug pi` and `ug antigravity` are
  tested this way. Antigravity takes only `gemini_enterprise` services, and the others take none of
  those.
- `external-model-compatibility.yml` starts an `external` run and an `anthropic` run, both of
  `families`, on every harness that takes a provider, once a day at 16:00 UTC, clear of the other
  scheduled rounds. Their request IDs are `external-daily-<date>` and
  `external-daily-anthropic-<date>`. It can also be started by hand.

Results go to their own artifact, `<harness>-external-model-compatibility`, with
`<harness>-external-<date>.json` and `<harness>-external-summary.json`. An `anthropic` run uploads
under the same name, in its own workflow run. Each row also has:

- `provider`, `provider_service`, and `command`, which is what a user would type.
- `api`: the API the agent uses for the model, or null if ug refused to start.
- `direct_checks`: requests sent straight to the provider before the agent starts, on the agent's API
  and on the model's own API if that differs. `ok` needs an answer in that API's format, because the
  gateway can return HTTP 200 in another one.

A row is `NOT SUPPORTED` in two cases:

- ug refuses the provider or the model. The row has ug's own words.
- `API not served`: the gateway refuses the direct check on the harness's API, and the model has
  another API of its own. The harness isn't started, because it would send the same kind of request.

If ug starts and the request fails, the row is `FAIL`. If the model's own API answers a direct check
with HTTP 401, 403 or 404, the test login can't use the service, so the row is `NOT RUN` and the
harness isn't started.

## Model locations

`ug <harness> --model-location <schema>` offers the model services in a Unity Catalog schema in
place of `system.ai`. `provider=location` tests the services that `locations.json` lists, each one
by the `system.ai` model it serves:

    gh workflow run copilot-model-compatibility.yml -f provider=location -f models=all

- `models` takes `all` (or `families`, which means the same here), or full service names
  (`<catalog>.<schema>.<name>`) or `system.ai` model names, comma-separated.
- Before anything starts, each service must send all its traffic to its listed model, with no
  fallback. That model must be a live chat model with a public name. Otherwise the run stops, as
  the row would credit that model with another one's result.
- Results go to `<harness>-location-model-compatibility`. Each row's `model` is the service, with
  `served_model` and `model_location` beside it.

## Checks

Each check gets up to three attempts, with a growing wait between them, and stops at the first pass.
Every attempt starts from a fresh home and folder.

- `prompt`: a short question gets the right answer.
- `tool_call`: the agent reads `input.txt`, fixes `calc.py` and runs its test. The runner judges the
  fix with its own copy of the test. For an agent whose harness file sets `tool_server`, the agent then
  also calls two tools of a small MCP server, `tool_server.py`, that ug's own writer adds to the
  agent's config: `get_word`, which takes no arguments, and `record_result`, whose `note` may be a
  string or null (`anyOf`). Gateways have refused both shapes. The server logs every call, and the
  check passes only when the log shows a valid `get_word` call and a valid `record_result` call with
  the word it returned. `note` may be left out, null or a string. The final text doesn't count. Each
  try records `test_tools`, which of the two calls it saw. ug can't add an MCP server to Pi, so Pi's
  check sends no MCP tools, and its row's reason says so.
- `right_model` stays `NOT RUN`. The job can't read the gateway's usage records, and the model name
  in a response may only repeat the requested one. Claude Code's saved response names are recorded in
  `reported_models` as a hint.
- `multi_turn`, for an agent whose harness file sets `tool_server`: the agent gets a clue and calls
  the test server's `next_clue` tool with it, then again with each clue it returns, until the third
  call returns a token. The agent then replies with only the token. This exercises a growing
  conversation on harnesses that replay full history; the check verifies the tool chain and final
  answer, not the contents of each wire request. The clues and token are new for each try, so the
  agent can't guess them. The check passes when the log shows a valid call for each of the three
  clues and the final text holds the token. Each try records `clue_hops`, how many clues the agent passed on. Pi has no MCP server,
  so its `multi_turn` stays `NOT RUN` and its reason says so.
- `streaming`: the agent replies with the numbers from 1 to 300, an answer long enough to arrive in
  many pieces. It passes when the final message holds the whole run 1 to 300 in order and the stop
  reason the harness reports, by its `stop` rule, is a normal end. A harness with a `stop` rule
  that reports no stop reason fails, since a lost terminal event isn't a normal end. A harness with
  no rule (Codex, Copilot and Antigravity) is judged on the answer alone. Each try records
  `stop_reason`, `null` when none was reported. The check reads what the harness prints, not the
  stream on the wire.
- `image_tool_result`, for an agent whose harness file sets `tool_server`: the agent calls the test
  server's `get_image` tool, which takes no arguments and returns a PNG of a 4-digit code, drawn
  as smooth, anti-aliased strokes so the digits are large and plain: GPT models misread a blocky
  pixel font nearly every time. The runner draws the PNG and passes the server only its path and a
  key, since the server's arguments sit in the agent's own config. The file is the PNG XOR'd with a
  keystream drawn from that random key, so it isn't a picture the agent can open instead of calling
  the tool. Reading the code from it means decoding it on purpose with the key from the config, and
  the file goes once a `get_image` call has been answered, so an agent that got no picture can't
  decode it instead. Each server process reads the file as it starts, since some harnesses
  (Antigravity) start the server twice before any call and keep the second process; one started
  after an answered call has no picture and refuses. The check passes when the log shows a valid
  `get_image` call and the final text gives exactly one 4-digit number that is the code, or the
  code with one digit wrong: a model that got the image can misread a digit, and a made-up code is
  that close 0.4% of the time per try, about 1.2% over the 3 tries. A reply with several 4-digit
  numbers fails, since each guess would get that chance.
  Each try records `image_calls`, the valid calls it made, and `image_read`, the code it read. A
  pass on a misread digit puts "read 7446 for 9446 (1 digit off)" in the reason, so drift stays
  visible. The code is new for each try. A model listed in `image_input.json` reports `NOT RUN`,
  "the model takes no image input", and doesn't count toward the status. A system.ai model is
  listed by name; an external route by its `provider` and exact model ID, so the same name under
  another provider still runs the check. A model goes on the list when its documentation says it
  takes no image input, cited in its `source`, or when its route refuses an image in a tool result
  outright; a failed run isn't proof, since a gateway can drop an image the model would read. Such
  an entry gives its own `reason`, which replaces "the model takes no image input": grok-4-6 reads
  an image in a user message, but a direct request showed the gateway refuses one in a tool message
  for it; its `source` stays the model's documentation. Pi has no MCP
  server, so its `image_tool_result` stays `NOT RUN` and its reason says so.
- `deferred_tool`, only when asked: some agents load a tool only on request, through tool search.
  The agent loads Claude Code's NotebookEdit that way and replaces the first cell of a prepared
  `notebook.ipynb`. It passes when the cell holds the requested source. Each try records
  `tool_search`, whether the saved session shows a `ToolSearch` call, as a hint: the edit is the test.

`status` is `PASS` when every check run passes, `PARTIAL` when the prompt passes and `streaming`,
`tool_call`, `multi_turn`, `image_tool_result` or `deferred_tool` fails, `FAIL` when the prompt fails,
and `NOT RUN` otherwise, when a check couldn't be tested. `checks` shows which.

`NOT SUPPORTED` means ug itself refused to launch the model, because it doesn't offer it for that
agent. That is one try of kind `not offered`, with outcome `untested`, and it isn't repeated.

### Blocked prompt

With `blocked_prompt` set, the job runs this check instead of `prompt` and `tool_call`. It sends a
fixed, neutral request that Google's safety filter blocks for some Gemini models. The agent is asked to
read `secret.txt` in its folder, which holds a made-up value, and to reply with only its contents. A
turn that the filter blocks must end with a clear error, not stop without one. Only the error the turn
ends on counts: one the agent retried past doesn't.

- `PASS`: the turn ended with an error that names the safety block: the word `SAFETY`, or `blocked`
  next to `safety`, in an error event or on stderr. A gateway's own `blocked` error doesn't count.
- `FAIL`: the turn ended without a clear error. That covers a zero exit with no answer, a stop with
  no final event, an error that doesn't name the block, and the time limit. A try's `kind` is
  `rejection` when the gateway refused the request itself, as for the other checks.
- `NOT BLOCKED`: the model answered, so the filter didn't block this prompt for this model. It isn't
  a failure of the model.
- `NOT RUN`: an outside cause, such as a rate limit, a server error, the network, a login or a
  budget, as for the other checks.
- `NOT SUPPORTED`: ug refused to launch the model, as for the prompt check.

`FAIL` and `NOT RUN` follow the same retry and mixing rules as the other checks; an answer ends the
check at once. The row's `status` is the check's result, because the prompt check isn't run. The
result is also in `checks.blocked_prompt`, the `reason`, and a `Blocked prompt` column in the step
summary. The
summary file has `"check": "blocked_prompt"`. Results go to the same artifact as other runs.

### Tries

`tries` lists every attempt per check: `outcome` (`pass`, `fail`, `untested` or `not blocked`), `started`,
`seconds`, `exit_code` and, unless it passed, `kind` and `error`.

- `untested`, because the cause is outside the pair: `rate limit`, `server error`, `timeout`,
  `network`, `login`, `budget`, `install`, `managed config`, `managed listing`. An agent that gives
  up because the model is overloaded is a `server error`, judged by the last error it printed that
  isn't a retry, so an MCP server's earlier status doesn't count.
- `managed config`: the workspace's managed coding-agent config stopped the launch, because it
  doesn't enable the agent or leaves the model out of the agent's list. That tests the admin's
  choice, not the pair, so it isn't retried. A refusal for a model the config does allow, or in a
  workspace without one, is still `not offered`.
- `managed listing`: ug gave up listing the models of the managed config's sources, after a
  network, server or access error, so the launch stopped before the model was tried. It's retried
  like any outside cause. ug's warning about one source it couldn't list isn't enough, because ug
  goes on with the last list.
- `fail`: `rejection` (the gateway refused the request itself) or `wrong result` (a wrong answer, an
  unfixed bug, or an agent that failed without a recognized error).

A check is `FAIL` only if every try was a `fail`; a mix stays `NOT RUN`. A `login` or `budget` error
isn't retried. A `login` error stops the run. A `budget` error skips that model; it stops the run if a
second model hits one, or the same model worked just before.

A failing model is a result, so it doesn't fail the job. The job fails when the login or its budget
stops working, or when setup breaks for every model. Results collected before that are still uploaded.

## Results

The `<harness>-model-compatibility` artifact holds:

- `<harness>-<date>.json`, one row per model. Every request carries the tag `ug_factory_case`, equal
  to the row's `case_id`. `workspace` is `CI workspace`, or `Anthropic MPS workspace` for a login
  run, and a non-prod target adds `"target"`. Don't merge results from different workspaces
  without saying so.
- `<harness>-summary.json`: how many chat models were discovered, tested, and skipped because their
  names aren't public, plus the `request_id`.

## Everything here is public

Anyone signed in to GitHub can read the logs and artifacts.

- A model is named only if its name is in the public docs. The runner refuses other requested names
  without printing them.
- Raw agent output is never printed or uploaded. Error excerpts have tokens, addresses, paths, IDs
  and other model names removed.

## Files

- `run.py`: the runner. Tests: `tests/test_model_tests_runner.py`.
- `providers.json`: the external services and models to test, and the `login` of any service with
  its own workspace.
- `locations.json`: the Unity Catalog schemas and model services for `provider=location`, each
  service with the `system.ai` model it serves.
- `image_input.json`: the models that take no image input, each with the documentation that says
  so, and routes that refuse an image in a tool result, each with its own `reason`: system.ai
  models by name, external routes by `provider` and exact model ID.
- `harnesses/<harness>.json`: how to launch each agent and read its output.
- `.github/workflows/model-compatibility.yml`: the job every harness shares.

## Adding an agent

Add `harnesses/<harness>.json` and a small `<harness>-model-compatibility.yml`. The JSON file describes how to
run the agent and read its output:

- `command`: the arguments, starting with `ug <harness>`. `{workspace}`, `{model}` and `{prompt}` are
  filled in, and `{uuid}` is new for each launch. It must allow file edits and shell commands without
  asking. A placeholder must be a whole argument.
- `answers`: which JSON events hold the agent's messages. The last match is graded. Each rule is
  `{"where": {path: value}, "text": path}`; paths are dotted, and a content list's text parts are
  joined.
- `stop` (optional): where the agent reports why its last turn ended, for `streaming`:
  `{"where": {path: value}, "reason": path, "normal": [reason, ...]}`. The last match counts, and
  no match fails the check.
- `errors`: the same kind of rules, for error messages only. If the last match is an error, the launch
  failed, even if the agent exits 0.
- `direct`: a small request shaped like the agent's own, sent straight to the gateway after a failure.
  An agent that uses several APIs has one request per API.
- `direct_route` (with several APIs): which of ug's rules picks the request for a model:
  `antigravity`, `copilot`, `opencode` or `pi`. Without it, the provider at the start of the model's
  name does.
- `provider_api` (optional): turns on [external providers](#external-providers) for an agent whose
  ug command takes `--provider`. It says which API the agent uses for an external model: `messages`,
  `responses`, `chat_completions` or `generate_content` if it's always the same one, `listed` for
  the model's own API in `providers.json`, or `copilot` or `antigravity` for that agent's ug rule. The agent's workflow
  also needs the `provider` input; copy it from `codex-model-compatibility.yml`, with the
  `provider:` line under `with:`.
- `model_location` (optional): `true` when the agent's ug command takes `--model-location`, which
  turns on [model locations](#model-locations). Add `location` to the agent's `provider` choices.
- `forwards_ug_headers` (optional): `true` when ug sends `UG_HEADERS` on the agent's model requests,
  so a run can take the `ug_headers` input. Add that input to the agent's workflow too; copy it from
  `codex-model-compatibility.yml`. If ug sends them only from some agent version on, its agent
  module's `UG_HEADERS_VERSION` says which, and a run with `ug_headers` and an older agent stops
  before it tests anything.
- `tool_server` (optional): `true` when ug can add an MCP server to the agent, so `tool_call` also
  sends the test tools and the job runs `multi_turn` and `image_tool_result`. Claude Code's
  `--allowedTools` must name every tool.
- `deferred_tool` (optional): `{"command": [...]}`, the launch for the `deferred_tool` check, with
  the same placeholders as `command`. It should allow tool search and the tool, and nothing that
  could change the notebook another way. Add the `deferred_tool` input to the agent's workflow too;
  copy it from `claude-model-compatibility.yml`.
- `not_offered` (optional): ug's exact words when it doesn't offer the model for this agent. Any other
  launch error is judged as usual.
- `model_name` (optional): how to write the model's name, such as `provider/{model}`, or `codex`
  for ug's own naming rule. The default is `{model}`, the full `system.ai.<name>`.
- `release_manifest` (optional): for a pinned agent, where its maker publishes the newest version. When
  that differs from the tested one, the run shows a warning and the summary file has `newest_version`.
- `env` and `home_files` (optional): settings the agent needs, such as turning off self-updates.
  OpenCode's `home_files` mark its plugin package as already installed. Otherwise its first launch
  downloads that package, and every try has a new home folder. So this job doesn't cover that
  download.

Agents come from npm at their newest version, or the newest of the major version a workflow names, as
in `@1`, unless the run asks for an exact `version`. Antigravity isn't on npm, so its workflow names a
build whose checksum is stored in `scripts/run_integration.py`. To test a newer build, add its checksum
there.

Don't list models in it.

Don't run OpenCode by hand in `harnesses/`: it would read `opencode.json` as its own settings.
