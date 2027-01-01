# Test suites and user journeys

`test_codex_desktop_controls_recovery.py` covers observer and owned-tool failures
over real pipes, affected-thread isolation, clean shutdown with slow native exit,
provisional-file cleanup, actionable capability/startup errors, and native preference
writes. Provider, hook, catalog, metadata and project-override guards remain asserted.
These are controlled component checks, without native UI or live inference.

`test_codex_desktop_controls.py` covers per-thread Desktop on/off/on and status,
unchanged controls, validation failures, exact off authorization, native parent
binding for descendants, same-launch resume and fork isolation, caller-owned
dynamic tools, model/permission preservation, static attribution conflicts, and
macOS/Windows public launcher environment scoping. A real-pipe component test
drives the stdio adapter and its native control responses through controlled
app-server messages, including shutdown while GUI input remains open.
Its logs dispatch case checks per-root overview/detail isolation, retained history after
off, unchanged controls and log files, and no authentication or route validation during reads.
`test_codex_desktop_routing.py` also checks explicit-model child stamps and off
arriving during selection: the current child keeps its snapshot and the next
spawn is off. These checks use controlled gateway responses and do not establish
native Desktop UI, real outbound request fields, or live usage attribution.
Protected-message cases stamp only a verified bound child's public task name,
preserve the message and explicit model, and make no routing or authentication
request. Invalid bindings, transcripts, tool namespaces and blank payloads still
return no update. This does not establish task-aware routing for protected messages.

`test_codex_desktop_evidence.py` checks that macOS runtime discovery stays within
the pinned bundle, selects one executable native Codex file, and refuses missing,
ambiguous, text or external candidates. These filesystem checks do not prove the
bundle contains a compatible runtime or that its UI command journey passes.
`test_codex_windows_commands.py` covers installed-MSIX runtime discovery, native PE
validation, missing/ambiguous/link/incomplete/bounded inventories, owned visible GUI
selection, direct-launch compatibility, launch-failure cleanup and owned adapter
selection. Iterative MSIX traversal charges every file and directory to the unchanged
20,000-entry budget, which also bounds depth without a shallow dependency-tree cutoff
or recursive walk. Real nested-package cases retain whole-tree ambiguity checks;
depth/width budget and unreadable-subtree cases still refuse incomplete discovery.
Candidate inventory is recorded before the exact-one guard: only eligible package-relative
paths, counts and completeness/omission flags, capped at 16 complete paths of 4096
characters each. Diagnostic omissions never remove candidates from that guard.
Windows public bundle-code capture uses `app/resources`; the shared reader keeps
macOS's `Contents/Resources` default and existing source/reference/context caps.
Windows-only semantic anchors cover `CODEX_WINDOWS_REGISTERED_CORE` and
`codexWindowsAppContainedCore`, with at most 16 KiB before and after each anchor.
Existing CLI/runtime references keep priority under the combined 16-reference cap;
omissions, bounded context and unresolved definitions are explicit. The build flag
remains `getter_mapping_not_established`; no package JSON location/value is guessed.
Pinned public import bindings now target only numeric factory definitions for modules
29805 and 8892. Each gets zero preceding context and at most 32 KiB after its short
signature, explicitly labeled `public_module_observation` and unresolved. CLI/runtime
references stay first, then these definitions, then broader semantic context under the
same combined cap; imports, calls and other IDs do not satisfy the definition pattern.
Absent, omitted and truncated definitions stay explicit. Existing Mac/semantic context
windows are unchanged, and this capture never selects a native binary.
Public manifest observation projects at most 16 validated Windows-relative executable
declarations from a contained regular file of at most 256 KiB. It rejects drive/UNC,
rooted/parent paths, invalid XML/DTDs and oversized values using fixed error labels.
Manifest declarations never select a native binary. Real-file cases cover these
boundaries, preservation of existing runtime context, caps and diagnostic privacy.
Real-file cases cover inventory before refusal, caps, external resource rejection
and unchanged macOS default selection. Generic discovery still requires exactly one
eligible native file. The Windows command journey explicitly supplies the pinned
package's `app/resources`, whose `codex.exe` origin is established by public module
29805's WD/P/v path chain. Complete inventory and the 20,000-entry scan remain intact;
the unrelated `app/Codex.exe` stays inventoried without a GUI/CLI role claim.
The resource origin must be one unlinked canonical file and PE-qualified; missing,
invalid, external, linked or case-ambiguous origins fail without falling back to another
native. New real-file cases retain generic ambiguity, full-scan refusal and old guards.
The native app may copy/relocate that source at runtime. Local selection checks do not
establish native CLI compatibility, GUI acceptance or the runtime branch taken.
Public-launch GUI discovery enumerates owned job IDs and visible window owners before
querying images, and queries only their intersection. A visible owned candidate with
an indeterminate image still fails; exact installed-image matching and uniqueness
remain required. OS-boundary regressions exercise the real waiter with a nonvisible
query-denied child, visible denial, foreign windows, duplicate images and exited processes.
The bounded GUI-discovery artifact retains fixed counts/booleans/stage/error enums
and numeric WinError, without IDs, paths, image values or exception text. Failed-image
ownership/visibility refer to the same observed snapshot. Launch metadata uses booleans
instead of persisted PIDs. These checks do not establish the live denied process's
identity/visibility or prove Windows GUI acceptance.
Filesystem checks use real temporary files; native Windows API boundaries
use component replacements. The prepared Windows session-command journey reuses the
same receipt/report/model/settings readers and strict on/off/on and chat-isolation
checks as macOS. It launches installed `ug chatgpt-desktop --native-cli ... --app ...`
and targets the owned GUI, not the launcher PID. Local collection and components do
not establish native CLI compatibility, accessibility, navigation or a Windows pass.
Publication and live Windows diagnosis remain parent-owned after review and retention
of the current macOS run evidence. Final acceptance requires both platforms to pass;
no live Windows command run was performed for this preparation.
Native command failures retain focused turn/UI diagnostics while preserving the
original receipt assertion. Evidence-reader tests exclude reasoning, developer
context and uncorrelated tool output from the diagnostic projection.
The macOS command journey reports routing, history-ID and settings checks as
pytest subtests after native task completion, so later independent controls and
chat isolation can still run. Exact saved settings are checked before and after
chat isolation. Every failed check fails the run. Incomplete tasks
and command receipts still stop immediately; missing history IDs fail their check
and cannot count as a completed detail lookup.
Chat isolation uses Desktop's visible Back/Forward buttons and requires fresh
status receipts from the original thread and the independent chat.
Task UI/completion failures reread the native rollouts at failure time. Bounded
public parent/child results and delegation status metadata exclude prompts,
reasoning, developer context, tool arguments and raw tool outputs. Inherited
parent completions cannot count as completed child turns in that projection.
Thread lookup uses the rollout's own first session metadata; copied parent
metadata inside a child fork cannot replace the parent's live transcript.
Command-journey task waits click the app's visible `Scroll to bottom` control
before requiring the same exact result text. Scrolling does not satisfy the wait,
replay a prompt or extend its deadline; other UI waiters retain their behavior.
Settings-preservation failures retain only fixed file/root-key labels and equality
flags; byte-for-byte preservation remains required and contents are not exported.
Labels use 103 roots from the bundled CLI's exact `rust-v0.167.0-alpha.3.2`
schema plus three published current-schema labels; unknown user keys stay `other`.
Diagnostic vocabulary does not establish a pinned runtime capability.
Before taking the command-journey settings baseline, the harness waits for native
config/plugin write RPCs already in flight to finish. It requires complete bounded
activity records from the observed adapter processes, and refuses missing, invalid
or incomplete tracking. Later settings still require exact byte preservation;
startup observations neither exempt roots nor replay commands.
Usage-schema access and actual usage correlation require a separate read-only
check with an explicitly selected readable profile in the same workspace as native
CI traffic. The metadata-only query returns no rows; actual request attribution
still requires both completed native journeys and their matching usage records.
Native report transport retains literal Unicode and the exact decoded report;
the UI journey still requires an unchanged fenced reply, including box spacing.
The detail journey selects an ID from the actual native logs table, independently
of routing-audit IDs. Component checks reject IDs outside the table's ID column.
MacApp retains validated adapter startup metadata from the complete app log before
truncating ordinary log text. Schema checks reject arbitrary strings, nested values
and unknown fields; counts remain bounded across multiple adapter invocations.
It also captures validated normal adapter log files, bounded by process count and
bytes, without exporting raw contents or following external symlinks. File capture
still works when Desktop does not forward child stderr; storage errors preserve
the original UI failure.
Preflight failures retain only approved reason codes and known root-setting
labels, without exception text or configuration values. Baseline failures also
capture the visible UI while the app remains open.
Spawn-hook diagnostics accept only fixed stages and reasons, including stale-file
categories; arbitrary values and exception text are rejected by the reader.
Binding diagnostics preserve only fixed guard and file-role labels; reader tests
reject private, nested, null and mistyped labels without exporting their contents.
Binding regressions cover native notification, MCP and unrelated settings writes,
while provider, hook, catalog, attribution, permission and policy changes still
refuse before routing state or pending thread ownership changes.
Integrated hook regressions verify a private root binding before accepting benign
post-start user-config writes. They retain legacy stale-config rejection, other
stale-file guards, exact child mapping, critical settings/catalog/policy checks
and frozen off/explicit-child attribution without new authentication.
State bindings compare the full saved workspace state before process-specific
helper commands are derived. PATH and launcher differences preserve the binding;
saved state changes still fail validation.
Pinned executable-selection diagnostics read only app-bundle plaintext references.
Runtime-override context includes a bounded following code section so selection
helpers beyond the variable definition remain observable. Process capture runs
before baseline and after baseline success or failure.
A separate `bundled-plugin-lifecycle.json` report observes only exact single- or
double-quoted `plugin/install` and `plugin/installed` literals in packaged public
source. Real-file component tests cover prefix collisions, UTF-8 byte offsets,
link/containment refusal, missing/unreadable sources, balanced reference limits,
and source/context/shared-byte caps. Capture remains unresolved even when both
literals are present; it establishes no UI control, callsite binding or readiness.
It leaves executable-selection diagnostics and all native journey assertions unchanged.
The same report additionally observes only exact compiled factory definitions for
`P27Z` (public onboarding content) and `fGFs` (announcement state). RPC
captures keep priority within a combined limit of 16 observations per source;
modules get at most one slot each from the remainder. Real-file cases cover
factory/import/call distinctions, duplicate definitions, full RPC-budget refusal,
UTF-8 offsets and following-context/source/byte limits. Duplicate definitions are
counted without selecting a binding. Missing, incomplete and omitted evidence
stays explicit; both module summaries and observations remain unresolved.
An additional chunk `525659` property-shaped candidate can use only a slot left
after RPC/module observations, with at most one excerpt globally when unique in
scanned eligible ranges. It never resolves a loader binding or chooses a filename.
Canonical ASAR metadata follows the immutable official
[disk reader/writer](https://github.com/electron/asar/blob/41df55fdda06f4b9241e5486b9ebbea173908c2f/src/disk.ts#L324-L447)
and [Pickle framing](https://github.com/electron/asar/blob/41df55fdda06f4b9241e5486b9ebbea173908c2f/src/pickle.ts#L120-L229).
Real archive fixtures cover strict UTF-8/JSON/schema/path/range validation,
header/node/depth caps, excluded link/unpacked/non-JavaScript payloads, duplicate
candidates and unchanged observation priority. New archive context is clipped to
validated packed JavaScript entries containing an existing public context and the
existing mapped prefix. No members are opened/extracted; malformed or unsupported
archives remain unresolved. Pinned archive compatibility is not proved locally.
Separate eight-field `asar_preflight` metadata retains the raw declared UInt32
header length, current limit, mapped length and raw archive/prefix fit flags
even when parsing refuses. Fit flags imply no validity. Size/canonical Pickle
validation flags follow their existing checks; JSON-attempt becomes true only
after strict UTF-8 decoding and immediately before `json.loads`. Unopened or
non-ASAR sources retain null. The reviewed serialized-header input limit is now
8 MiB, based on measured declarations up to 5,366,112 bytes. This explicit eightfold
increase permits 1–8 MiB headers to reach validation; other gates and limits remain.
It is not a hard heap/RSS bound: `json.loads` allocates the tree before the
node/frontier and depth checks. Separate `asar_validation` reports fixed stages,
visited nodes, the current frontier lower bound, depth seen, a census-complete flag,
entries seen and fixed check/kind enums with unexpected-field counts only. Budget
failures still stop normal admission immediately; incomplete counts never claim totals.
No header text, entry names or values are added. Real-file regressions cover both
measured input sizes, the 8 MiB boundary, unchanged refusals and honest failure progress.
After `node_limit` only, a separate numeric `asar_diagnostic_census` may restart at
the decoded root. This explicitly permits additional diagnostic work after rejection,
with at most 8,388,608 logical-node visits shared across the report and each pass
limited to the smaller of remaining visits and validated JSON UTF-8 byte length.
It uses lazy built-in iterators with O(depth) extra state and stops at depth 65
or work exhaustion. Exact-budget completion uses known remaining-child counts,
without advancing past the budget. Only a complete pass reports a total; partial
passes retain null totals and the maximum depth actually seen. Source census stays
null when not needed or unparsed. The root budget records authorized/actual visits;
no names, keys, values or text are emitted. For a header refused by the current
node cap, its `node_limit`, partial `asar_validation`, null loader count and zero
loader observations remain unchanged even after a complete diagnostic census. No reparse or extra I/O occurs. The already
allocated tree is held longer; neither heap/RSS nor wall time is guaranteed. Real
JSON/archive cases cover exact/wide/nested counts, fresh-root accounting, zero/exact/
exhausted budgets, depth refusal, the actual shared 8 MiB visit limit and privacy.
Run 52896307475 completed the separate fresh census: Windows 178,845 JSON values
with maximum depth 31; Mac 179,958 with maximum depth 41. The reviewed normal
JSON-value/frontier cap is now fixed at 262,144, replacing 20,000: an explicit
13.1072-fold traversal/frontier allowance with 82,186 values of headroom over the
measured maximum. These are JSON values, not archive entries, and the cap does not
bound prior JSON allocation. No limit adapts automatically. All other limits and
guard ordering stay fixed, including depth 64 and the separate global diagnostic
budget. Newly admitted trees must pass the entire normal walk and every existing
root/entry/schema/path/offset/range/overlap check; diagnostic results never grant
admission. Successful normal admission may intentionally replace a node refusal
with validated index/loader evidence and a null diagnostic census. Real canonical
fixtures cover both measured counts, 262,143/262,144/262,145 boundaries and remaining
index refusals. Only policy-specific old refusal inputs/counts migrate; unrelated
assertions remain. Actual pinned index validity, loader mapping and readiness are
still unproved; synthetic compatibility checks establish none of those.
Separate `asar_overlap_diagnostic` is null except at the first existing packed-range
overlap refusal. It records exactly four endpoint integers (`previous_start/end`,
`current_start/end`) and one fixed relation: `same_range`, `current_contained`,
`previous_contained` or `crossing_overlap`. Endpoints are absolute byte offsets
from the start of the archive, with half-open intervals, using the same existing
8+header-size+entry-offset coordinates. Only the previous accepted nonempty range
is tracked, with O(1) extra state. The original comparator/raise for genuine containment or crossing, empty-range
handling and all prior fields/limits stay unchanged. Exact repeated nonempty ranges
now validate under the official shared-content contract described below; touching
and empty ranges retain acceptance. No pair identity/type/name/content is captured. Real
canonical fixtures cover every relation, sorted-order ties, empty-range tracking,
first refusal only, null states, bounds/privacy and one existing open/mapping.
This observation neither admits a range nor resolves actual archive validity.
The immutable official [filesystem writer](https://github.com/electron/asar/blob/41df55fdda06f4b9241e5486b9ebbea173908c2f/src/filesystem.ts#L215-L244)
reuses offset/size for identical contents without advancing the data offset; the
[packaging API](https://github.com/electron/asar/blob/41df55fdda06f4b9241e5486b9ebbea173908c2f/src/asar.ts#L205-L212)
propagates that duplicate flag and the [disk writer](https://github.com/electron/asar/blob/41df55fdda06f4b9241e5486b9ebbea173908c2f/src/disk.ts#L225-L230)
omits the repeated payload write. The observer therefore skips only an exactly
equal previous nonempty `(start,end)` during overlap validation, retaining every
logical entry. All earlier schema/path/type/offset/range guards still apply and
any later genuine containment/crossing still fails. `packed_js_entries` counts
logical JavaScript entries, not unique physical windows. The diagnostic remains
for the first actually refused pair; legacy `same_range` remains a recognized
relation but no longer marks supported exact sharing as a refusal.
Before any loader regex matching, repeated exact ranges among eligible JavaScript
entries stop that source with local reason `ambiguous_entry_range`, scan=false,
candidate_count=null, captured0 and coverage=false. A set of numeric ranges uses
O(eligible entries) space within the existing node bound. No path representative,
range coalescing or candidate-count clamp is used; no extra I/O or cap is added.
Non-JavaScript or ineligible aliases do not enter that set. Once it passes,
remaining eligible windows are unique and disjoint under the existing overlap
guard, so loader matching does not repeatedly scan an aliased physical window.
Unique eligible ranges keep the original matcher/results/priorities. Root aggregation stays unchanged:
if no source scans, its reason remains `not_scanned`; results from other scanned
sources still describe only observed work, with incomplete overall coverage.
Real canonical tests cover two/three eligible aliases without matching, mixed JS/
non-JS and ineligible aliases, unique-range behavior, later genuine overlap and
earlier malformed entries. No primary matcher mock or wall-clock assertion is used.
This fixes ordinary format compatibility, not pinned index validity or readiness.
A separate additive `entry_prefix_observations`/`entry_prefix_capture` observation
uses only the exact source-grounded `n.e(525659).then(n.bind(n, same-quoted P27Z))`
ASCII selector in the original exported RPC byte windows. No module context or
other mapped region is searched for it. Absolute byte offsets deduplicate
overlapping windows; decoded/reencoded prefixes never determine offsets. Exactly
one observed selector and one logical validated packed JS entry containing an
entire supporting context are required. Aliases stay distinct; no path is chosen
when association is missing, ambiguous or unvalidated.
Only after all original RPC/module/loader observations may one entry prefix use
a remaining slot under the same combined16/source cap. It begins at the validated
entry start and is clipped to the entry, existing map and32KiB. A single provisional
window is permitted reportwide; later global ambiguity discards only the additive
context, with no later prefix reads. Source-relative support indices and validated
relative identity/range accompany the offset/length/truncation/limit metadata.
Strict UTF-8 failure, including a cut code point at the cap, leaves no excerpt and
a fixed reason. `support_windows_complete` covers only exported RPC windows;
`coverage_complete=false` and unresolved/binding-false flags never imply a full
package search, bootstrap/runtime identity, loader mapping or readiness.
The validated private entry list is reused from the same parse; no new parse,
open/map/member/outside-prefix read, filename parser or loader execution occurs.
All old fields/contexts/counts/coverage/truncation/priorities remain identical after
removing only additive fields. Real canonical fixtures cover before/after capture,
quoted/near selectors, overlap-window byte dedup/mid-UTF8 starts, logical aliases,
whole-context containment, global ambiguity,16-slot priority, entry/map/32KiB
bounds, unavailable states and excluded payloads with one real open/mapping.
Only at the existing zero-full-context containment failure, separate
`source.entry_prefix_anchor_relation` metadata diagnoses the known34-byte anchor
against the already validated logical JS entries. One bounded numeric pass counts
full-anchor containers and POSITIVE intersections; empty entries do not intersect,
and aliases remain distinct. Only exactly one full-anchor container permits its
numeric bounds and at most16 original support-window rows with before/after
overhangs. Otherwise unique bounds and rows are null. No path/type/name/text is
recorded, and no first/nearest entry is chosen. Coordinates remain absolute
half-open archive bytes. This explicit extra work after failure is O(entries+
supports), O(1)counts/one entry reference plus the bounded rows, with no new
candidate array, copied JS list, parse, search, context/prefix read or I/O.
The original full-context count0/reason/return/read0 and all prior fields remain
exact. A positive anchor container grants no eligibility or new prefix capture.
Other states keep this field null. Real canonical tests cover each boundary,
split/no-JS anchors, logical/zero/non-JS aliases, genuine-overlap rejection, null
rows/states,16supports, existing-map bounds and privacy/no-extra-I/O.

An additive public runtime-symbol candidate stage now searches the exact
ASCII-identifier-bounded `__rspack_esm_ids` symbol in all already validated packed
JavaScript ranges inside the existing map. This is a separate, explicitly broader
search scope; old loader eligibility and its scoped zero result stay unchanged.
The source-grounded producer shape is only the exact entry-start prefix
`export const __rspack_esm_ids`. Every other bounded symbol occurrence is a lexical
candidate, including appearances in comments or strings; no parser, consumer or
runtime binding is claimed. Counts use physical byte positions. Exact physical
ranges are searched once through a bounded range/owner map while logical aliases
remain separate. A shared JS range can contribute one physical match but cannot
provide an arbitrary entry identity or excerpt. Non-JS, linked and unpacked payloads
are excluded, and no archive parse, file open, mapping or outside-prefix read is added.

Only one observed OTHER occurrence reportwide, owned by exactly one logical
validated JS entry, may use a remaining combined16/source slot after every old
RPC/module/loader/entry-prefix observation. The new stage has its own explicit
32KiB reportwide window allowance, separate from the existing entry-prefix32KiB
allowance. Each side is at most16KiB, total at most32KiB, clipped to the validated
entry and existing map. At most one provisional new window is read; a later
physical candidate discards only that new context and permits no later context
read. Strict UTF-8 failure produces a fixed reason without replacement or retry.
Source `runtime_symbol_observations`/`runtime_symbol_capture` and root capture
record physical/logical counts, bytes/ranges searched, partial coverage, uncertain
identifier boundaries at the map edge, ambiguity, omitted slots and read budgets.
All observations remain unresolved with lexical/runtime-binding/mapping/definition
flags false. A uniquely observed candidate in incomplete mapped coverage is not a
claim of global uniqueness, a loader mapping, setup readiness or native acceptance.
All previous report fields remain identical after removing only these additive
fields. Real canonical fixtures cover aliases, entry boundaries, UTF-8, partial and
shared byte caps, source count, strict index refusals, all16-slot priorities and
single real open/map/parse behavior. No native journey, baseline, first command,
settings assertion, deadline, production code or pin changes.


A further additive `runtime_symbol_member_capture` (root/source) and source
`runtime_symbol_member_observations` refinement reuses ONLY the already accepted
ASCII-bounded symbol matches in that same physical-range loop. It requires an
immediate dot INSIDE the validated entry, without fixing the receiver identifier.
No whitespace/bracket grammar, filename parser, source parse or additional scan
is introduced. The immutable official Rspack
[consumer template](https://github.com/web-infra-dev/rspack/blob/9e2b13c9bbd4242fd6cfcff5a67543c2f89ebca8/crates/rspack_plugin_runtime/src/runtime_module/runtime/module_chunk_loading.ejs#L1-L25)
reads this member once normally and twice with optional HMR. Its bare local uses
are different lexical shapes. The
[ESM generator](https://github.com/web-infra-dev/rspack/blob/9e2b13c9bbd4242fd6cfcff5a67543c2f89ebca8/crates/rspack_plugin_runtime/src/module_chunk_format.rs#L162-L180)
is consistent with the previously observed ESM output. Exact pinned compiler
version/options and runtime binding remain UNKNOWN; comments/strings can match,
and the existing OTHER occurrences are not classified by these references.

O(1) counters/span per existing physical range retain all dot-member positions.
Globally exactly one physical candidate ENTRY and one logical JS owner are required;
multiple member reads within that entry, including optional HMR, form one candidate.
Aliases never supply a representative identity. The full span includes every dot
through the final symbol end; a span above32KiB yields no excerpt. With remaining
budget R=32768-span, before=min(16384,R//2) and after=min(16384,R-before), the single
window is clipped to entry/map while keeping the whole span. Strict UTF-8 is tried
once without shifting, replacement or retry. Unavailable earlier maps are not reopened.

This refinement runs LAST, using a free combined16/source slot. It can read only
when the unchanged broad global candidate count is already>1 AND broad bytes
read are0 AND refined bytes read are0. The broad total is monotonic: once>1, its
existing ambiguity return prevents every later broad read. Any previous broad
read, even discarded or UTF-8-failed, blocks refinement. Broad+refined therefore
share ONE32KiB reportwide runtime window allowance; new shared-total metadata
records actual broad+refined bytes without reusing old counters. The old entry-prefix
32KiB allowance remains separate. Later entry/global ambiguity clears ONLY the new
provisional context and never reads another window. Counts, span/nulls, fixed
refusal reasons, coverage, slot omission and unresolved/false binding flags stay
explicit. All old26 broad fields and every prior array/context/count/coverage/
truncation value remain identical after removing only the new member fields.
Real canonical fixtures cover normal/HMR spans, lexical forms, physical/logical
ambiguity, whole-span limits, UTF-8/map/source/discovery boundaries, shared budget,
all16-slot priorities, excluded payloads and one real open/map/parse. All prior277
cases/assertions remain a byte-identical prefix. No mapping, readiness or native
settings fix is established; baseline, first commands and strict native assertions
stay unchanged.


A separate additive `runtime_symbol_key_capture` (root/source) and source
`runtime_symbol_key_observations` query now checks the UNCHANGED525659 property
regex only after each existing deduplicated physical JS range's symbol loop,
and only when that range had an accepted dot-member occurrence. This explicitly
adds one bounded matching pass per such range, not per member/HMR use or alias.
Searched bytes are recorded and remain a subset of the existing shared256MiB
mapped prefix. O(1) key/member count and min/max state per range reuses the same
validated owner/index/map. No candidate array, wider JS eligibility, parse, open,
mapping, outside-prefix read, value parser or filename rule is added.

The immutable Rspack
[loading template](https://github.com/web-infra-dev/rspack/blob/9e2b13c9bbd4242fd6cfcff5a67543c2f89ebca8/crates/rspack_plugin_runtime/src/runtime_module/runtime/module_chunk_loading_with_loading.ejs#L10)
passes chunkId to the reference filename resolver before importing/installing;
its [generator helpers](https://github.com/web-infra-dev/rspack/blob/9e2b13c9bbd4242fd6cfcff5a67543c2f89ebca8/crates/rspack_plugin_runtime/src/runtime_module/utils.rs#L167-L268)
can emit JSON-ID-keyed maps. The
[filename generator](https://github.com/web-infra-dev/rspack/blob/9e2b13c9bbd4242fd6cfcff5a67543c2f89ebca8/crates/rspack_plugin_runtime/src/runtime_module/get_chunk_filename.rs#L371-L484)
also supports literal/ternary/static/direct-ID forms and hoisted/separately
exported mappings. Exact pinned compiler/options/render mode remain UNKNOWN.
A scoped missing property is not disproof, and entry-local co-occurrence establishes
no actual resolver binding, filename, mapping or readiness; strings/comments can match.

Capture requires ONE observed physical co-occurrence entry globally and ONE logical
JS owner. ALL matching key tokens, including quotes, form the key span; over32768B
refuses instead of selecting a subset. The balanced key-centered32KiB window uses
at most16KiB per side and entry/map clipping, retaining every key. Strict UTF-8 is
attempted once without shifting/retry. ALL member uses/count/span describe ONLY
that selected entry, not unrelated member entries. Member span stays numeric and
may be outside context; `member_span_in_context` is literal bounds containment,
not binding. Ambiguous candidates expose no selected identity or unique spans.

This LAST-priority stage uses only a remaining combined16/source slot. It reads
only when broad globalcount>1 AND old member physical-entrycount>1 AND BOTH old
actual read counters0 AND newread0. Those monotonic old ambiguity counts prevent
future original runtime reads. Any prior discarded/UTF-8-failed old window blocks
capture. Broad+member+key actual reads share ONE32768B runtime budget. Old member
`shared_runtime_context_bytes_read` retains its original TWO-stage meaning;
NEW `total_runtime_context_bytes_read` reports all THREE actual stages. Old separate
entry-prefix32KiB stays untouched. Later co-occurrence ambiguity discards ONLY new
context/identity/spans and never reads another; earlier maps are never reopened.
Every old23 member field,26 broad fields and old array/context/count/coverage/
truncation value remains EXACT after removing only the new key-query fields.
Current320 component cases/assertions remain a byte-identical prefix. New canonical
cases cover four member entries/one key entry, selected HMR counts, distant members,
all-key spans, aliases, hoisted/nonmember scoped zero, strict UTF-8/partial map,
shared prior-read/slot gates, source/discovery/byte caps and one real open/map/parse.
No native/UI/baseline/first-command/settings assertion/deadline or product change.


`bundled_plugin_lifecycle` now accepts the explicit Python harness keyword
`runtime_context_policy`, with fixed values `key-v1` (default), `member-v1`, `getter-v1`, `tail-v1`, `span-v1` and `pair-v1`.
An omitted or explicit `key-v1` preserves the ENTIRE legacy report exactly:
no policy marker, alternate empty fields, changed counters or replacement window.
Unknown policies fail before I/O without echoing arbitrary input. This is not an
app setting/environment/workflow option and is never inferred from a pin, hash,
path or platform.

`member-v1` is an ALTERNATIVE final co-occurrence window, chosen BEFORE its only
read. Root `runtime_context_selection` labels policy/member-v1 and
key_context/not_requested. Instead of the legacy key-focused field family, this
mode emits `runtime_symbol_key_member_capture` (root/source) and source
`runtime_symbol_key_member_observations`, with context_focus/member-v1 and a distinct
reference kind. No key window is read then deleted or relabeled. One report still
uses at most one final window/slot under the SAME32KiB total runtime budget and16
observations/source. Capture read counts are actual selected-window bytes; the
THREE-stage total and old TWO-stage shared counter retain their meanings.
Original RPC/module/loader/prefix/broad/member fields/priorities are unchanged.
Artifact readers must honor the explicit mode marker: absent legacy key fields
mean not_requested in member-v1, not missing source or a failed key read.

Selection reuses the same unique physical/logical key/member co-occurrence entry,
all numeric counts/spans and matching passes. Every old eligibility guard remains,
including the key-span limit. Member mode additionally requires ALL selected-entry
member uses to fit32KiB; its balanced member-centered window keeps<=16KiB padding
per side, clips to entry/map and decodes strict UTF-8 once, without rebalancing,
retry, mode fallback or second read. `member_span_in_context` must be true;
`key_span_in_context` is a literal containment bool and may be false. Neither
establishes binding. Both old ambiguity thresholds/read0 gates, remaining-slot
priority, alias/global/provisional/unavailable-map refusal and separate old
entry-prefix32KiB allowance stay unchanged. Unused bytes never fund another read.
No extra scan, parse, open, map, member access or filename/value parser occurs.

The prior member-focus increment added ONLY a static member-v1 keyword at their existing
prebaseline observation call, leaving call/artifact count and every native prompt,
send, single baseline, first command, settings assertion, guard and deadline exact.
macOS also has the approved whitespace/trailing-comma reflow of that existing
outer record statement. Entire old journey ASTs recover after removing only the
keyword; source outside the approved call/record spans and all assertion bodies
remain byte-identical. Whole-file hashes intentionally change for these two files.
That member-focus increment kept375 component cases/assertions as a byte-identical prefix. New real
canonical cases verify default equality, single-window member mode, HMR/spans,
clipping/UTF-8/no fallback, aliases/global/prior-read/slot/privacy/resource caps and
one open/map/parse; no native acceptance or resolver/readiness claim follows.


Getter-head focus adds explicit `getter-v1` as another final-window alternative.
Omitted/explicit `key-v1` and explicit `member-v1` retain their entire reports and
serialized bytes, without getter fields or an added getter query pass. Getter mode
selects `runtime_symbol_key_getter_capture` (root/source) and source
`runtime_symbol_key_getter_observations`; the root selection marker declares both
key/member contexts `not_requested`. No earlier final-focus window is read first.
The getter-focus increment changed only the existing static policy literal from
`member-v1` to `getter-v1`; restoring that value recovers the entire prior journey
AST and all bytes outside the two quoted literals. All47 native assertion bodies,
baseline, commands, settings assertions, guards and deadlines remain unchanged.

The accepted bounded public source showed `import("../"+p.u(e)).then(i,...)` and a
local namespace installer. It did not show `p.u` initialization/origin, target
predicate membership, JS filename assembly or association to the earlier target
map. Immutable public Rspack commit
`9e2b13c9bbd4242fd6cfcff5a67543c2f89ebca8`,
[`get_chunk_filename.rs` lines456-484](https://github.com/web-infra-dev/rspack/blob/9e2b13c9bbd4242fd6cfcff5a67543c2f89ebca8/crates/rspack_plugin_runtime/src/runtime_module/get_chunk_filename.rs#L456)
and [`utils.rs` lines167-218](https://github.com/web-infra-dev/rspack/blob/9e2b13c9bbd4242fd6cfcff5a67543c2f89ebca8/crates/rspack_plugin_runtime/src/runtime_module/utils.rs#L167),
supports runtime-global/export/hoisted variations; actual pinned compiler/options
remain unknown. The proposed direct-assignment spelling is a lexical subset,
not an observed definition or a claim about the pinned generator.

Only getter mode adds one exact `p.u` matching pass within the same globally
unique validated physical/logical key/member co-occurrence entry/current map,
AFTER unchanged key/member-span eligibility, old ambiguity/prior-read and last
free-slot gates. ASCII identifier boundaries exclude near names and an immediate
preceding dot. At most64 following ASCII whitespace bytes are skipped; single
`=` excluding `==`/`=>` is an assignment-HEAD shape, `(` an invocation shape, and
other forms remain other. Full selected-entry coverage/classification and exactly
one assignment head are required before a window. Missing/multiple/incomplete
shapes refuse without selecting first/nearest, expanding scope or falling back.
Comments/strings/shadowing/Unicode can mimic the shape. Bracket/optional-chain,
spaced/escaped identifiers, intervening comments, compound/alias/defineProperty,
exported/hoisted/outside-entry definitions can be omitted. Scoped zero does not
prove resolver absence or that target525659 takes the import branch.

Getter-only metrics distinguish matcher span (`probe_bytes_searched`) from actual
manual byte inspections (`classification_byte_checks`): raw exact-token matches,
including rejected ASCII boundaries, cost work. `raw_token_match_count` equals
`rejected_boundary_count + token_count`; accepted `token_count` sums the five
assignment/invocation/other/boundary-unclassified/spacing-limit categories.
Checks are bounded by68 times RAW matches, never accepted tokens. Span is bounded
by the selected mapped range/shared256MiB; scalar classification uses O(1) state,
no source copy, alias rescan, candidate bag, extra parse/open/map or member I/O.
No hard walltime/heap/RSS promise follows from these work counters.

The single balanced getter-head window uses the SAME total runtime32KiB and
combined16-slot budget, <=16KiB padding/side, entry/map clipping and one strict
UTF-8 decode. Old TWO-stage counters and separate entry-prefix32KiB stay exact.
Unused bytes do not fund a second read; no retry/shift/fallback/reopen occurs.
Later ambiguity discards only this provisional context/identity/span, retaining
spent bytes. Numeric key/member spans may lie outside; containment booleans are
literal bounds only. Status remains unresolved; lexical verification, binding,
mapping and definitions flags remain false. No getter origin/filename/native
readiness or settings-preservation acceptance is established.

The only existing component-test migration is the native caller-contract function
rename from `test_runtime_focus_both_native_callers_explicitly_select_one_member_report`
to `test_runtime_focus_both_native_callers_explicitly_select_one_getter_report` and
its expected policy literal. Every other assertion/body remains unchanged;415
other existing executed cases retain their source. New canonical fixtures cover
lexical/work boundaries, unique-or-refuse selection, old-mode byte equality,
shared-read/slot/alias/global/UTF-8/privacy/resource guards and real I/O forwarding.

Process-handoff diagnostics keep descendant identities, executable kinds and
argument shape; they never export argument values, environment or unrelated
processes. These observations do not replace native control receipts.
Adapter dispatch uses the shared Codex option parser for global options before
app-server, while preserving utility and non-stdio passthrough. Regression cases
cover the observed config-prefixed shape and configuration values that look like
commands or utility flags.

Unit CI requests thread stacks after sixty seconds. Pytest runs in a job-scoped
background worker with private file-backed output and status. After completion or
sixty seconds, a distinct `unit-diagnostic-checkpoint-*` artifact retains validated
lifecycle records and projected counts; it never substitutes for coverage. The
foreground gate returns pytest's actual status or 124 at the existing eight-minute
absolute deadline, charging setup time. The final `unit-shard-*` artifact preserves
the original full shard report and JUnit before separate owned-process cleanup;
console bytes replay afterwards. The nine-minute step fallback and ten-minute job
ceiling remain unchanged. Snapshots expose invalid/partial/capped data explicitly,
including both active and reported lifecycle phases. No raw logs or private PID
state are uploaded. Constructor/host failures can still prevent a checkpoint;
retained Windows artifacts do not establish the original stall's cause.
Existing cleanup failures emit bounded GitHub Actions error annotations with the
fixed `unit_cleanup` marker, child/worker target when known and a fixed refusal,
query or termination reason. The existing public exception catch labels only the
OS/value/key exception class. No PID, creation identity, path, arguments, environment
or error text is emitted. One bounded, unbuffered annotation write keeps a broken
stdout or interpreter shutdown flush from replacing cleanup status.
Success stays silent, and ownership, process-group, termination deadlines and
exception behavior remain unchanged. Run 52845225230 Windows shard 30 passed
all 175 tests and its status gate before cleanup returned 1; its actual cleanup
cause remains unknown until the new annotation is observed.
Status readers allow Windows delete sharing, so an open reader does not block
atomic worker updates. A failed atomic update records a failed worker status
when the failure state can be saved, rather than leaving the gate waiting for
the deadline. Real-file replacement and wrapped writer-error regressions cover
these paths; Windows sharing behavior still requires the native runner.
Selection, assertions and coverage gates remain enforced; diagnostics do not
establish the cause of that timeout.
The existing lifecycle artifact also records planned test module/class/function
names with parameters removed and fixed setup/call/teardown phases. It caps test
transitions at 4,096, concurrent active entries at 64 and planned names at 8,192;
hitting a cap marks tracking unavailable. It exports no raw node parameters,
locals or report text and adds no polling thread. Windows overhead remains unmeasured.

`test_integration_contract.py` evaluates manual Codex Desktop platform selection and
checks that ordinary PR, reusable, push and scheduled runs retain their full job set.
The manual staging option preserves existing CI credentials. Only the two routing
jobs receive OIDC permission for the approved JFrog Python/npm proxies; reusable callers
forward that permission ceiling while other jobs retain read-only defaults.
`test_integration_package_auth.py` checks destination restrictions, installation-only
credential scope, ambient credential rejection, and cleanup on success/failure.
These checks do not establish runner
access to staging, a native UI pass, or live usage attribution.

`test_compact_codex_hook.py` exercises the opt-in compact Codex prompt hook, its byte
budget, owner contract, routing instructions, v3 capabilities and unchanged other revisions.
It runs the registered hook command and checks Codex's byte-to-token spill threshold, including
long and non-ASCII paths. It uses a controlled routing decision and does not run native Codex.

`test_codex_desktop_routing.py` covers bare and user configure, published global
setup with a fresh employee home, workspace opt-in, hook identity and approval,
policy withdrawal, opt-out, revert, subagent model selection, and recovery from a missing legacy Desktop catalog with valid user or system fallback. It uses isolated settings
and simulated Codex approval, authentication and gateway responses. Explicit catalogs route the
visible model ID, wildcard policy filtering, cached and discovered uncatalogued wildcard sources,
and uncatalogued gateway model IDs. Interpreter migration
checks both platform commands and preserves modified hooks. Legacy hook migration and
the old hook command's fail-open behavior also have component and subprocess coverage. The macOS and Windows
Desktop integration jobs also complete a routed subagent task and correlate the native child model
with the real router decision and unchanged parent model.

`test_codex_hook_approval_process.py` runs native hook approval against a stand-in app-server
subprocess (`fixtures/codex_app_server_fake.py`) over real pipes: JSON-RPC framing with
interleaved notifications, malformed, non-object, oversized (over 1 MiB) and error responses, a
different Codex home, exit before ug writes (broken pipe), before answering or after `initialize`, the 10-second response wait (asserted,
then shortened), and termination, kill after an ignored SIGTERM (POSIX only) and closed pipes on
every path. The stand-in is not Codex: protocol drift is caught only by the live trust journey
below.

Personal opt-in (`ug chatgpt-desktop-smart-routing on`/`off`) on a workspace without managed
routing has live coverage in `integration/test_ug_codex_desktop_personal_hook_trust.py` (Linux
managed-smart lane, pinned Codex app-server queried directly: only ug's hook becomes trusted,
the user's trusted and unreviewed hooks and trust record survive `off`) and in the macOS and
Windows Desktop routing jobs, which also route a child in Desktop launched after `on`. Not
covered: a user hook added after ug's group, whose trust Codex keys by hook position, so removing
ug's group on `off` re-keys it. Also not covered: reloading the hook in an already-running Desktop.

Published Codex smart-routing component tests in `test_codex_managed_routing.py` and
`test_published_agent_config.py` cover managed policy composition and refresh, fixed protected
runtime checks, opt-in and ordinary configure scopes, launch scoping, session toggles and hook
dispatch. Managed wait-hook tests cover the ten-minute cap with missing or corrupt session
controls and verify that an unrelated Codex process keeps its own timeout. Launch tests also
cover hook selection when an external command supplies the routing token.
CLI launch-policy tests check that Isaac-style presets retain their settings and select managed
hooks only with workspace opt-in and a routed preset. Existing app-server handoff coverage checks
one hook source; policy/runtime failure cases also cover explicit presets.
`test_codex_owner_contract.py` covers a slow CLI probe consuming part of the managed prompt hook's routing budget.
CLI tests cover the ordinary Codex launch after a hook policy disables routing or its
runtime check times out. The ordinary configure tests check that an invalid hook list leaves the
previous policy intact. These tests do not exercise a live workspace or native macOS/Windows
policy admission.

Copilot catalog component coverage in `test_cli.py` checks configure and live status with
synthetic scoped-token gateway listings and full-scope UC listings in both credential orders,
including open models. It does not exercise a live gateway or Copilot inference.

`native_claude/mod_tests/smart-router-debug.test.ts` checks the opt-in debug pane,
feedback capture and follow-ups, cancellation before capture dispatch and during active
capture or inference, resume, failed saves, session isolation,
malformed saved state, long answers, retained follow-up input, target-inspection
failures, unsupported-client state after resume, visible overlong-follow-up errors
and concurrent button presses. The native launch-options case checks debug enabled
in one session and disabled in another. `test_claude_mod.py` checks the packaged
guide, per-session launch options and matching capture environment capabilities.
These component tests control the model and Isaac CLI; they do not prove live delivery.
Storage-error cases keep the pending question without capture or inference, retain
unread saved state, and recover through an explicit load retry. Command hints and
usage include debug only when its preview and Isaac executable are available.

`native_claude/test_cowork_display.py` runs the generated Cowork plugin in the native Claude
host against a controlled Messages upstream. Parent requests carry the hooks' active Smart Router
Orchestrator context, the disabled context as the newest after `off`, the active context again
after `on`, and the active context from `SessionStart` after `/compact`; child requests carry
none. This is not Desktop UI or live gateway coverage.

Smart Router demo and doctor component tests (`test_smart_router_demo*.py`) cover
workspace selection, recipe validation, paid-probe consent, paired agent execution,
verification, usage accounting and reports. Gateway responses and agents are
synthetic. CI also runs all unsolved and solved sample tasks through the offline
validator. See [integration coverage](integration/README.md) for live gaps.

Managed Claude relay overlap has real subprocess/loopback component coverage in
`tests/test_managed_claude_relay.py` (relative to repository root). Two launcher
contexts join one helper; A/B tagged streaming requests preserve their own synthetic
subscription auth before and after A exits or is killed. Final release (including
last-wrapper kill), simultaneous joins, repeated shutdown/join handoffs, identity
mismatch, unrelated-port refusal, bounded credential-free ownership probes and
failed-bind recovery are covered. Subscription login is bypassed only in these
component wrapper processes; upstream responses and Databricks credentials are
synthetic. This does not establish live interactive Claude or native macOS/Windows
validation. Ordinary dynamic relay coverage remains in `test_agent_claude.py`.

Component tests in `test_agent_claude.py` cover changing a UG-written provider on
`--global` reconfigure, preserving admin headers, rejecting credential headers and
selecting subscription auth for static models under matching machine policy.
`test_background_service.py` checks that new automatic allocations skip port 24863,
existing and explicit assignments work without a Claude policy pin, and enabling
the pin preserves registered clients' URLs on conflict.
`test_published_agent_config.py` checks offline Codex-only provider draft previews,
cached-credential Claude provider previews and validation during provisioning.
`test_gateway_proxy_integration.py` checks that the shared helper refreshes its
Databricks token after a 401 while preserving Claude's subscription credentials on retry.

`test_genie_launch.py` and `test_agent_genie.py` cover native argument forwarding,
independent workspace selection, configuration scopes, MCP and skill preservation, and
revert. `test_e2e.py::TestGenieConfigureLaunch` exercises the CLI configure and
launch journey with isolated configuration and simulated external dependencies.
Genie component coverage also checks that managed Genie One is omitted only for Genie,
other MCP services and clients are retained, reconfigure removes an old UG-owned copy,
and global configure leaves user entries untouched. Native Genie One support depends on
the Genie version and is not exercised by these component checks.

The macOS Cowork harness submits a setup-only warm-up task to request VM startup,
then requires current-launch readiness before every actual test prompt. MCP tasks also
wait for a current-launch `web_search` connection before preparing or opening the test task.
The warm-up reply must finish before the first test starts; it does not count as test coverage.
Recognized native startup failures permit five launch attempts within a 1,500-second budget;
functional failures are never retried. Component coverage checks recovery, exhaustion,
cleanup failures, stale readiness, MCP gate ordering and onboarding appearing after a
transient task screen.
Each macOS source keeps one Desktop/VM alive across its separately reported checks,
with a readiness check before each task and at handoff. Component cases cover failed-probe
shutdown, dead/unhealthy sessions, MCP checkpoint handoff and final shutdown/policy
restoration. A successful task stays successful after a failed readiness/session handoff
only when shutdown and saved-state clearing are confirmed; the next independent check starts
a replacement without replaying the task. This includes setup-only routing bootstrap.
Completed assertion failures retain a healthy session for later checks;
incomplete, missing, corrupt or unknown saved state is replaced before the current independent check
starts, and unfinished routing follow-ups cannot reuse stale task completion. A real subprocess
check verifies process identity with launch arguments. Native repeated-run validation is pending.

Host test workflows use `.github/actions/setup-test-tools` to select Node, uv, and the
Databricks CLI with explicit inputs. Integration jobs load it from the workflow revision;
container images install tools separately. Workflow contracts check pins, setup order,
Windows PATH and cache gates. Recovery workflow contracts also check planner outputs,
matrices, and empty Cowork lanes; native runner behavior still requires CI.

The root pytest plugin `home_isolation.py` keeps the unit tests away from the developer's own settings:

- **Temporary home folder:** it is set before `ucode` is imported, so paths ug works out at import, and programs a test starts, use it too. It is emptied after every test. A test fails if something it left there can't be deleted.
- **Real home folder:** a test that still writes to, renames in or deletes from the agent folders (such as `~/.codex` or `~/.ucode`) or the Databricks CLI's profiles fails before that write happens. This covers the test process, not the programs it starts. It goes by the path the test used, so it misses a write through a link or relative to an open folder.
- **Machine-wide settings:** a test fails if it runs `sudo`, or writes under `/etc` or to ug's folders in `/Library/Application Support` on macOS, or Program Files or ProgramData on Windows. Programs a test starts find a `sudo` on `PATH` that always fails. That doesn't stop a program that runs `/usr/bin/sudo`, as ug does. **Don't start `ug configure` from a unit test without `UG_SKIP_OS_SETTINGS=1`.**
- **Live runs:** a run with `UCODE_TEST_WORKSPACE`, or of `connector_behavior/`, signs in with the real home folder, so none of this applies. `connector_behavior/` can't run together with other tests.
- **`UG_TEST_KEEP_HOME`** turns all of it off. The connector suite sets it for its pytest-xdist workers. **Don't export it in your shell.**

`test_home_isolation.py` checks each point in a pytest-xdist worker, as CI runs them.

The root pytest plugin `fixture_isolation.py` checks every environment key and newly leaked Mock attributes on `ucode` modules at fixture-scope boundaries, reporting names without values. It does not repair state. Higher-scoped fixtures remain active across their tests; lazy outer-fixture changes update only the affected lower-scope baselines. Parameterized instances share their declared scope checkpoint, so a leak can be reported at that scope's final teardown. Only pytest's `PYTEST_CURRENT_TEST` key is excluded. Subprocess tests cover arbitrary-key/Mock leaks, report-only behavior, nested scopes, late/parameterized fixtures, setup failure/skip and inherited bearer baselines. The shared product-selector fixture isolates the prompt-route flag, including direct preset writes during Codex launch tests. Standalone live suites using `--confcutdir` do not load the root plugin.

CLI and agents-command `no_state_writes` fixtures import and patch the Desktop
`save_state` alias before mocking its source, on the same pytest monkeypatch stack.
Both write paths remain mocked during each test and restore real functions at
teardown. Fresh-process regressions run actual workspace-configuration tests with
the fixture guard and check that the lazy Desktop import retains no Mock. A leak
reported on a skipped final native test can belong to session teardown; it does
not establish that the native test executed.

`native_claude/mod_tests/background-wait.test.ts` covers the headless wait, native-limit precedence, authenticated inspection bounds, nested work, lookup failures, cleanup, and interactive child-completion notification forwarding without an inspection or wait override.
`native_claude/mod_tests/register.test.ts` checks that the hint row shows only tool names while helpers work and clears each activity after completion or failure, including parallel calls and helpers stopped before or after a render, on the one-second refresh without per-tool redraws.
`native_claude/mod_tests/subagent-routing.test.ts` checks that slow router replies and failures keep the routing spinner visible and release the original tool call, and that the spawn input is kept and the routed model is applied at agent.spawn. `fixtures/claude_nested_spawn_incident.json` is incident-shaped, redacted from the pr_review_30000281 transcript (agent and tool_use IDs kept). `test_claude_smart_routing_v2.py` reads it directly; `spawn-incident.test.ts` and `routing-failure.test.ts` receive it via fixtures generated by `test_mod.py`. These tests also use `fixtures/fork_resume_cases.json` to check predicate behavior.
The savings tests cover complete accounting when an inspection step is stopped before inference.
Component tests cover the `SMART_ROUTER_USAGE_BASE_URL` session link in Claude Code, Cowork and Codex. CUJ4 checks it in live Claude Code and Codex usage reports; Cowork remains component-only.
`native_claude/mod_tests/turn-timing.test.ts` checks debug-only completion and incomplete records; savings tests cover stalled completion clocks.
These use controlled native events and provider responses; they do not measure live model quality or latency.

Pi launch CI uploads `pi-launch-diagnostics-<runner OS>` on failure or success. Its bounded
process events include the case tag, run metadata, timestamps, byte counts and whether the
immediate process was alive at timeout; they contain no output, prompt or credential text.
A running process does not prove network dispatch, and request/response IDs remain unavailable.
`test_pi_timeout_diagnostics.py` exercises process and failure-artifact capture locally;
native Windows timeout behavior still needs CI verification.

Cowork inherits Claude's saved managed Smart Routing default without a separate enable
command. The component journey in `test_cowork_routing.py` checks real plugin generation,
child routing, status, policy refresh, agent/workspace isolation and explicit on/off
precedence. Configure-switch round trips preserve each workspace's override or absence,
including separate workspace IDs on one host. They exercise real state persistence and
effective routing status; they do not establish a new live Desktop or workspace run.
Bare `ug cowork-smart-routing` and `--help` show action examples without reading state.
The configure journey also generates the real routing plugin from a saved managed policy.
Retained-hook cases cover changed hosts, workspace IDs, selected profiles and missing profiles,
plus failed MCP/skill refreshes, requiring no authentication for stale bindings. Startup
auth/cache failures suppress orchestration until successful validation and still permit retries.
Profile-edit component coverage replaces generated candidates, labels and source headers
from the active Desktop profile, validates changes before child selection, and preserves
explicit off. Prompt/compaction hooks suppress stale orchestration without network calls.
Empty, rejected and timed-out inventories stay off after profile restoration; explicit on
or a new session can validate again. Automatic recovery is outside this change.
Explicit on authentication failures leave persisted controls off for OAuth and PAT;
child routing stays disabled until a later explicit on succeeds.
These are controlled component/native-host checks; live Desktop/gateway verification is pending.
The slow-classifier case reuses the request recorder to confirm the prompt and offered
models reach the router; the response arrives after the budget, so no decision is recorded.
A companion recorder case delivers a real HTTP 200 inside the budget and records the decision.
Their upstream is controlled, not a live gateway.

Cowork logs reuse the local history reader with Markdown tables and detail fields
returned through native command output. CLI terminal tables keep their existing format.
Reader component checks exercise UTF-8 output with a legacy-encoded stdout and the Cowork
detail heading; they do not verify rendering in the native Desktop UI.
Component checks cover history after off, session isolation, decision prefixes, and
invalid arguments, plus literal Markdown/HTML/math characters in recorded text and validation
details without internal diagnostics. Generated-reader arguments and authentication
guards are checked in the existing component journeys. Native-host checks retain
lookup errors and show retry guidance for failed, truncated or timed-out reads.
A native-process check routes real child calls against controlled upstream responses
and reads their populated list/detail output without inference across toggle phases.
Live list/detail rendering passed while routing was off and after
re-enabling it on Intel macOS / Desktop 7.37095.0 in
[run 46897491577](https://github.com/databricks/unity-gateway/actions/runs/46897491577),
with no inference for either logs command.
That live run used the earlier boxed-text presentation; current Markdown rendering
has component/native-host coverage and awaits a fresh Desktop UI run. macOS command checks
decode HTML entities before comparing transcript output with visible model names. Component
regressions cover context hints, underscores and ampersands in both native transcript formats,
while still rejecting wrong model output and inference during local commands.
The macOS toggle journey checks recorded readable model labels in detail output, with
decoded model IDs for older records without labels. Component regressions cover both
native transcript formats and reject missing or incorrect labels; live Desktop verification
of this assertion change remains pending.
The after-off reader journey checks that long multiline assignments use the same
bounded preview in list and detail views. JSON detail coverage across Claude Code,
Codex and Cowork verifies that history stores only the preview, digest and length,
without the full assignment.

Cowork session controls have on/off/on component journeys checking routing decisions,
prompt/compaction context, workspace/session isolation and no authentication for off.
Request-budget coverage freezes the monotonic clock at a rounding boundary and
keeps outgoing timeouts within the configured limit without relaxing strict checks.
Cache-eviction coverage uses a two-verdict limit and preserves explicit on/off controls
after an open task's validation result is evicted, including subsequent child routing.
Concurrent status initialization cannot undo `ug cowork-smart-routing off`. Invalid
task controls disable routing and orchestration until explicitly enabled again; native
recipe tests cover the same malformed/unreadable inputs and disabled attribution.
Native extension tests exercise local commands, immutable main-turn/child attribution and
resumed children. A real native process with controlled upstream responses checks actual
Messages request bodies across on/off/on and correlates usage with priced reports and restored
snapshots. Native-host tests cover snapshot concurrency; the Cowork usage workspace guard and
cold-fetch deadline have no unit coverage. The macOS routing-on journey exercises same-task
off/on commands with checkpointed delegated inference and requires a complete priced report,
but does not check a Desktop restart.

Prepared macOS and Windows file/skill/MCP/routing prompts carry a fresh task nonce.
The shared Cowork evidence reader matches the full native user prompt, with transcript mtime
only filtering candidates; it does not depend on native timestamp formats. Component checks
reject recently rewritten sessions with the same base prompt but a different nonce and accept
fresh pending or completed tasks without prompt timestamps. Preparation checks cover distinct
nonces for every macOS capability; the Windows preparation check exercises its nonce prefix.
Native retesting is separate from these component checks.

The macOS Cowork harness binds follow-up prompts and commands to the completed task's
page before typing. All initial macOS Cowork input requires the new-task AXWebArea;
follow-ups focus the original task, type or paste the input, then submit once with Return.
Shared routing jobs install the plugin after native onboarding, then reopen Desktop
before warming the VM so its command catalog includes the plugin. Component checks
cover setup before VM work, cleanup on setup failure, and reuse across later checks.
Same-task recovery refuses duplicate Recents titles. Component checks cover returning through
Recents and failure before input if the original task is unavailable or ambiguous. An exact
window/process matcher distinguishes kinds, covers bare and AX-annotated errors, and rejects
unrelated errors. This does not establish fresh macOS UI coverage. Follow-up timing component
checks distinguish navigation,
composer readiness/focus and keyboard input without recording prompts; command checks retain
snapshot/Send boundaries. The already-open-page fast path still requires composer/page readiness.

Claude Desktop's shared macOS and Windows CI installers disable automatic updates through
the documented managed policy before any launch, preserving other policy values and
requiring successful readback. This covers every existing baseline/file/skill/MCP/routing
lane, including staging and cache hits. Component checks exercise policy writes and failure
handling; workflow contracts check setup before launch. In [run 47450786025](https://github.com/databricks/unity-gateway/actions/runs/47450786025),
native macOS and Windows logs confirmed `Auto-updates disabled by enterprise policy`.
The run used cached archives/MSIX; the macOS verified installed-app cache-hit path
has ordering coverage but still needs native verification.

Cowork native stream display has component coverage for independent child labels,
parent-context fallback after a confirmed child launch, local display traces,
permission-review guards, denied calls, failed selections and unchanged assignments.
The server-review header expectation requires task and model only, with no routing reason.
Native alias coverage preserves the routed ID while showing its profile label. The macOS
oracle matches each decision to its recorded description and requires enough distinct button
rows, rejecting one card reused for two children or model text outside a card.
The oracle waits up to 30 seconds for native cards to render and saves fresh snapshots.
Configure component fixtures resolve their MCP executable independently of the caller's PATH.
The macOS probe requires each selected model in a routed activity label, accepting
the shortened model name without `system.ai.` and requiring no reason. This is additional to
child-model, completion and disabled-control assertions. Native display
validation passed on Intel macOS 15.7.9 / Desktop 4.23118.0:
[run 46646653513](https://github.com/databricks/unity-gateway/actions/runs/46646653513).
Desktop 7.37095.0 / agent 2.1.331 on Intel macOS 15.7.9 passed model-only labels
and same-task on/off/on with completed hidden-file work in [run 46897491577](https://github.com/databricks/unity-gateway/actions/runs/46897491577).
Windows and Apple Silicon validation of this session-control path remain pending.

`test_cowork_routing.py` covers the real Cowork hook/generator with controlled external
auth and HTTP transport: Agent/Task × Haiku/Sonnet selection, preserved assignments, immediate off,
specialized/resumed/encrypted-task exclusions, UTF-8 assignments through Windows stdin,
validation failures, source/workspace headers, plugin installation and cleanup.
Generated static/schema profiles keep every model in the profile as a routing candidate,
including numeric custom Claude and GPT aliases, and keep encoded IDs in router requests and
hook results.
Configure saves the resolved revision and the exported attachment opt-out into the config;
a saved revision that is missing or malformed sends no attachment context, and the captured
opt-out keeps every hook silent.
Public on/repeated-on/status/off controls cover custom-only and mixed custom/hosted profiles.
These are component checks; native Desktop routing through custom services remains unverified.
One CLI journey covers on/repeated-on/status/off without downloaded skills, connectors,
routing authentication or validation, for single and multiple candidates whose eligibility
is left to Desktop. Session checks cover
unsupported models and validation timeouts disabling both routing and subsequent prompt/
compaction orchestration, while another valid session stays active. Compaction context restores the
startup routing note within Claude's hook-context limit; prompts do not repeat it. A validation the spawn budget cut short persists nothing. Shared validator tests
retain HTTP errors, malformed responses and the CLI-compatible HTTP 404 behavior.
A real loopback HTTP classifier slower than a shortened spawn budget falls back without a model; a fake-clock test pins the ten-second budget. The 60 s hook timeout is unchanged.
Failure diagnostics omit backend contents; Desktop preserves delegation silently when no model
is selected. Routing hooks remain silent after off. `test_cowork_session_evidence.py`
rejects native false passes from silent model fallback, recorded parent or completed-child API errors,
missing or empty completed replies, mismatched assignments and absent decisions. Any reply
text passes; reply wording and file reads are not asserted. With routing on, a completed child
must match a routing decision. An explicitly failed or incomplete extra delegation, including
one whose transcript records an API error, does not invalidate a completed routed child.
Missing outcomes, invalid decisions, mismatched UG requested/selected models and native receipt
mismatches still fail. All model responses, including the routing parent, use the same
expected-model keyword and catalog-variant checks.
Pending-session checks retain child transcripts and history for timeout capture. macOS
component checks cover partial/BOM transcripts and preservation of the original task error.
The Windows PowerShell preparation check covers model-label ambiguity and verifies that both
routing modes use the shared prompt without a file or expected value. These component tests do not
establish native execution. Windows Desktop and the macOS hosted-model leg run one routing-on
then routing-off journey with delegated inference, correlated classifier decisions and child model
identity; no reply value or file Read is required. Desktop restarts between phases; each keeps its
own evidence.
Desktop PAT component checks cover DNS-only creation retries, bounded exhaustion without
credential-file writes, and fail-fast HTTP, timeout, TLS and dropped-response failures.
The same shared helper (`scripts/ci_http_retry.py::retry_on_dns_failure`) backs the
quarantine fetcher, CUJ 5 spend seed and ug-review bot mints; the helper's own
component checks cover the retry itself. These use a controlled workspace boundary, not a live resolver outage.
The macOS task harness uses installed CLI controls and retains parent/child transcripts
and decision logs; component checks cover preparation failures and evidence isolation.
The macOS probe logs wait conditions and elapsed time to CI, retains the last observation
in `wait-state.json`, and captures recent Desktop logs for routing as well as MCP failures.
Timeout diagnostics preserve pending session identity and failed same-session toggle phases;
window lookup failure artifacts retain a bounded operation, timestamp and AX status without
control text. Component checks cover capture failures and privacy, deadline preservation,
structured UI redaction, Terminal log forwarding, and unreadable optional Desktop logs. A native
empty-window capture passed in [CI](https://github.com/databricks/unity-gateway/actions/runs/47527098577);
native AX-error capture remains unverified.
Sidebar component checks cover AX invalid-element after expansion for onboarding and
new-task navigation, requiring the enabled Hide sidebar button without replaying the
press. Wrong-role/disabled postconditions and unrelated AX errors remain fatal;
these controlled AX-boundary tests do not establish a native macOS recovery.

`test_agent_claude.py` and `test_databricks.py` cover Claude gateway cache refresh scope, client-identity header exclusion, a bounded stalled request, invalid UTF-8 recovery, and refresh-specific telemetry. Routed launch tests verify the refreshed catalog is reused. These component checks do not measure a live launch.

`test_claude_prompt_budget.py` checks fallback when authentication or model selection stalls, propagation of the hook deadline through attachment resolution to the selection timeout, and discarding picks inside the reply margin. It also checks that expired commands and blank prompts leave the routing attempt available, and that fast credential refresh works within the shorter budget.

`test_claude_smart_routing_v2.py` covers relayed Claude first-prompt, print-mode,
and subagent routing with provider catalogs and managed static lists. Component checks
verify subscription credential and provider isolation, default user-scope and MCP arguments,
provider-scoped selection, proxy lifetime, and cleanup/fallback after routing errors.
`test_revision_off_hook_503_keeps_original_model` and `test_revision_off_empty_catalog_matches_main` check that non-fail-closed revisions keep main's fallback.
`fixtures/spawn_routing_parity.json` maps routing states and outcomes to decisions (apply, keep or deny; all but keep write a session-log row, except a deny for an empty reply).
`test_spawn_routing_parity_table` runs it against the hook and
`routing-failure.test.ts` against the mod, via `test_mod.py`'s `_routing_failure_fixture`. Unreadable per-session controls defer to the hook; missing controls fall back to launch defaults on both mod paths. Other
`test_revision_*` cases cover reviewer refusals, empty catalogs (keep unless lookup times out), forks, resumes, and nested-fork/resume denial.
The three launch modes share provider-catalog coverage; one subagent case also checks the
managed static catalog.
An installed skill loaded mid-turn gets the orchestrator's installed-skill context once per
conversation since the last compaction, and nothing while the orchestrator is off.
These use controlled transport and process boundaries; they do not establish live inference.
Executable lookup is stubbed in these launcher cases so Windows unit runs need no installed
Claude binary; native Windows executable resolution is covered in `test_agent_claude.py`.
The setup-fallback regression retains real loopback listeners while injecting a routing setup
error. It verifies one login/proxy, a stable fallback URL, preserved server-side search and
unrelated permission denies, and port release on exit; native
process creation is stubbed and no upstream inference is sent.

`integration/test_ug_claude_relayed.py::test_ug_claude_relayed_picker_and_smart_routing`
adds the live mixed-catalog journey with the existing subscription-relay MPS and
`system.ai.glm-5-3-flash`. Its checked-in managed input uses relay Haiku 5.5, which the current
router recipe supports. Startup validation must accept the mixed catalog; its request and
response are recorded before the task. The real `/model`
picker must show both entries, every router request/response must preserve that catalog,
and native parent and routed child must return a hidden file value. Recorded inference
responses must be nonempty HTTP 200s, with proxy evidence of subscription-relay auth.
The fixture owns the expected relay target. Routing assertions correlate every matching
request with the task's filename so unrelated native work can proceed independently.
The `claude_relay` marker keeps this case in the live workspace's required Full journeys
jobs on Linux and Windows, alongside the existing relay/hybrid headless case.
Relay-auth component checks cover provider-qualified targets (including dotted model versions),
API-key and OpenAI providers retaining their existing auth, failed metadata lookup, and preserved
OAuth/swap headers. Three-part model services retain their existing primary-destination checks.
Provider metadata and failure backoff are shared across that provider's targets within one
workspace; regression checks cover recovery, workspace isolation, and separate model-service
cache entries.

Component tests in `test_smart_routing_config.py`, `test_codex_smart_routing_v2.py`,
and `test_codex_savings.py` cover `subagent_auto_v0`: both agents receive Auto routing,
Codex gets its launch-only picker, and routed terminal launches prepare savings prices.
Live TUI inference with this preset has not been run locally.
The pricing and Codex component tests also keep dotted provider-source keys distinct from
hosted lookalikes and verify a version-3 price cache is refetched. They do not establish
live endpoint-rate coverage.

CUJ4 covers Codex's native Auto row appearing first, main-model and reasoning-effort
choices, and completed gateway inference on the selected model and effort. This live
journey has not been run locally.
`test_codex_metadata.py` enables Auto in the existing interposer wire harness to cover
the Auto row's non-advanced placeholder effort, rewriting the placeholder to the real
effort before it reaches Codex on reselection, interrupt/reopen and effort cancellation,
Shift+Tab collaboration updates, synthetic-ID
sanitization, model/effort saves, rejected-update rollback, validation-denied activation,
Auto picks that reuse the session's saved verdict (rechecked in the background after a failed
check), Auto hidden from `model/list` only after an unsupported verdict, stale Auto picks
rejected with an error and never forwarded, same-model re-picks that clear the error and resync,
effort-only and collaboration-mode updates that are not model picks, late startup results that
resync from the `thread/start` settings (and log the absent key when the snapshot is incomplete),
a background recheck that still turns routing off after a TUI disconnect, and manual-model
feedback cancellation and delivery monitoring. These component checks
do not exercise a real TUI or contact the gateway.

`integration/test_ug_codex_routing_metadata.py` checks empty-tree routing toggles,
the repeated-on no-op, and the final answer in one native session. It reads the
controls contents before exiting, since launch cleanup removes temporary session
files. Native history and attribution checks use the retained session evidence.

CI runs on PR events and merge groups, hourly on `main`, and on manual dispatch. Merges
to `main` do not start another CI run. Scheduled runs retain full live coverage and
fresh timing artifacts. Trusted scheduled `main` runs also populate shared dependency caches;
PRs and explicitly selected integration refs cannot publish those caches.

`test_ci_live_contract.py` checks these triggers, draft and ready scheduling, conversion cancellation,
unchanged fork and merge-group conditions, security-gate dependencies, and the required
`e2e` rollup's response to passing, failed, skipped, and cancelled results. It also verifies
that Windows Codex setup requires the installed wrapper's matching native payload
and propagates installation failures before launching tests. These are
workflow-contract tests; they do not verify GitHub event delivery or live suites.

`test_ci_time_budgets.py` checks that PR CI jobs retain their setup, run and total limits,
that test-work overruns fail blocking jobs, and that dependency changes produce a notice.
Setup overruns are reported separately as notices. Pytest jobs use existing JUnit suite
durations, excluding package installation and interpreter/plugin bootstrap. Other test
and assertion steps sum monotonic shell-step durations. Integration post-suite version
assertions are timed separately in `versions.json` and added to pytest work. Checkout, setup, artifact uploads
and between-step runner stalls are outside the work budget; shell failures still propagate. The budgets remain
in `.github/ci-time-budgets.json`; contracts validate their recorded calibration.
`tests.retry_budget` records an `ug_retried=true` JUnit testcase property only after a
test actually starts another attempt. All pytest roots load it, including isolated suites
and the publisher action. The checker doubles run and total limits once per job only when
that marker is present; no retry means the original limits. Both attempts and retry delays
remain timed. Setup limits and job timeouts are unchanged. Publisher jobs use JUnit only
as retry evidence (`--retry-junit`), retaining their existing wall clock without adding
the pytest duration a second time. Regressions replay six recovered CI durations with
and without retry evidence and exercise real retries under serial pytest and xdist.
The Security Gate's budget is inline because the gate never checks out PR code.
Live shard coverage reports checkout and each artifact-download interval in the job summary,
separately from budgeted test work.
Budget checks do not run in the merge queue. Jobs without JUnit or a completed native clock
fail with an explicit missing-evidence error. The shell-clock regressions require Bash and
PowerShell 7 on `PATH`, as do the existing Windows UIA helper contracts; missing prerequisites
fail rather than silently dropping cross-platform coverage.

`test_integration_contract.py::test_claude_launch_smoke_does_not_inherit_repo_instructions`
checks the smoke probe's working-directory isolation with a real child process.
`test_claude_launch_diagnostics.py` checks that the Claude smoke probe adds a fresh case tag,
retains valid inherited tags, and ignores malformed values. `test_gemini_auth_diagnostics.py`
checks that Gemini auth-recovery attempts send fresh case tags on the direct gateway probe
and include the same tag in timeout and HTTP-failure reports. `TestGeminiLaunch` configures
LOW thinking by default in its isolated home, with MINIMAL overrides for `system.ai` 3.5 Flash
and 3.1 Flash-Lite. The gateway rejects MINIMAL for 3.6 Flash, so that model uses LOW. Unknown
models also use LOW and fail the launch test if they reject it. These component checks do not exercise
live agent or gateway inference.

`TestOpencodeLaunch` sets the lowest thinking level on every managed Gemini model before it
runs the agent: `thinkingLevel` LOW/MINIMAL for Gemini (MINIMAL only where the gateway accepts
it). The `databricks-anthropic` provider (Claude), the `databricks-oss` provider (the
OpenAI-compatible Responses provider, used for GPT and open-weight models), and image-only
Gemini endpoints get no thinking field: captured default requests show OpenCode sends no
thinking for Claude and OSS models, which is already the lowest level, and some models reject
budget thinking outright. Both launch suites use the private helpers in `test_e2e.py`
(`_configure_gemini_minimal_thinking` and `_configure_opencode_minimal_thinking`, sharing
`_GEMINI_MINIMAL_MODELS`), which cover both OpenCode launch paths. `test_gemini_minimum_thinking.py`
checks the Gemini CLI settings and preservation of unrelated values; `test_opencode_minimal_thinking.py`
checks the OpenCode cap offline (low vs minimal, image-only skip, other providers untouched).

`test_codex_statusline.py` covers live control-file reads, Claude-style green ON/gray
OFF badges, ON/OFF/UNKNOWN recovery, nullable snapshots, MCP advertisement and
protocol errors, two real stdio providers using Python's `-P` flag, and selected Git
branches with bounded, silent lookup failures. `test_codex_smart_routing_v2.py` also
checks the footer's POSIX/Windows app-server registration, terminal selection, and
preservation of unrelated MCP entries.
Native UI and credentialed gateway validation are separate, as described in the
[validation guide](../docs/codex-smart-router-statusline.md).

The remote TUI and app-server receive matching feature overrides so the footer's
forwarded feature table preserves plaintext subagent routing and collaboration guidance.
`test_codex_statusline.py` and `test_codex_smart_routing_v2.py` cover this configuration
boundary; they do not establish a live routed-child pass.

An app-server launch whose launcher sets `UG_CODEX_FIRST_PROMPT_ROUTING_FILE` gets the first
prompt's route command at that path. `test_codex_smart_routing_v2.py` checks that a first-prompt
preset writes the command and the launch env it needs, a subagent-only preset writes nothing, and
Codex never inherits the variable. `test_codex_first_prompt_util.py` runs
`smart-router-first-prompt-route` through the CLI with mocked HTTP: the router's pick prints as
Codex's model slug, while a router failure, a missing token, or a session whose routing was turned
off or whose controls can't be read prints nothing. It also runs the command a launch signed in
through the Databricks CLI writes, in an environment without the launch's variables, and checks it
signs in the same way without forcing a token refresh. It also checks that an unwritable routing
file path only warns, and runs the written command in its own process through `ug`'s entry point,
from a checkout that holds another `ucode` package. That run sends an empty prompt, so it stops
before the token lookup and router request.
`test_workspace_selection.py::TestHelperArgv` checks that on a host serving several workspaces the
written command carries `--workspace-id` and its `routes:select` request carries that workspace.
None of these cover a live client applying the model.

The Codex smart-routing floor is stable 0.171.0. `test_agent_codex.py` covers the
stable boundary, prerelease rejection at the minimum, and slow-probe recovery.
`test_codex_smart_routing_v2.py` and `test_cli.py` cover explicit/managed upgrade
offers, refusal/failure, and explicit routing disable. Managed defaults warn and
continue unrouted after refusal, updater failure, EOF with updater failure, or an
update that leaves the client too old; explicit routing remains gated. Routing CI pins 0.171.0.
These are component checks; the installed-version journeys are documented in the
[integration guide](integration/README.md).

Codex routing uses the full plaintext assignment and records its digest. Smart-routed
launches expose native collaboration tools through code mode in a session-owned catalog,
without changing the model's protocol or user catalog. The native v2 assignment journey
starts with code-mode tools disabled in the user's catalog and selects the orchestration-enabled
`subagent_orch_v0` preset. It checks the requested assignment begins the native message,
optionally enclosed by BEGIN and END lines, then verifies the full message reaches the router
and child, and that same child completes on the routed model.
Encrypted or missing assignments must never
route on a task name: the hook leaves the caller's model unchanged and writes no decision.
The remote TUI receives the launch's feature overrides together with the footer selection:
its thread-start features table must preserve plaintext child tools and routing hooks.
Native Codex 0.171.0 request capture covers a catalog without a code-mode override:
the footer-only table exposes encrypted child messages, while the complete feature table
preserves plaintext assignments. This offline protocol check does not prove live routing.
Component checks also cover catalog precedence, authenticated model-service metadata,
and a warning with continued launch if the optional session catalog cannot be built or written.
Catalog construction preserves native collaboration settings for ordinary launches. Without
a scoped catalog, smart routing keeps the native menu and adds only missing router models.
Existing UG-managed catalogs refresh current native metadata through `ug configure --agents codex`.
For a published agent configuration, an administrator must instead run
`sudo ug configure --global`; ordinary configure leaves its machine-wide files unchanged.
`UG_SKIP_CODEX_CATALOG_BUILD` under
`ug configure --global` has component coverage in `test_agent_codex.py` and
`test_published_agent_config.py`: no build runs, a machine-wide catalog an earlier run wrote and
its reference stay unchanged, and a first run or a catalog ug did not write names no catalog.
Launches never rewrite managed catalogs; an old catalog that disables code mode produces
a refresh warning. If current bundled metadata still disables code mode, configure preserves
that capability: use a Codex version with code-mode support and refresh again. Until then,
launch preserves the managed catalog and skips routing encrypted assignments.
Component checks cover both refresh instructions and preserve the source
catalog when a TUI session-copy write fails. Claude checks cover blank-prompt fallback and label-only input.

Custom Codex model-service metadata has component coverage in `test_codex_catalog.py`,
`test_databricks.py`, `test_agent_codex.py`, and `test_published_agent_config.py`.
Fallback metadata without native or known hosted-model metadata uses a 200,000-token window,
offers `low`/`medium`/`high` reasoning with `medium` as the default (pre-reasoning GPT-3/4
models keep `none` only), and clears the baseline's `comp_hash`, which is intended to keep
switches between native GPT and fallback models from triggering `CompHashChanged`
auto-compaction (component checks cover the cleared hash, not a live model switch). Fallback
and known hosted models, including mixed-destination services, cap an inherited baseline
`auto_compact_token_limit` at their final window; smaller limits are kept. The 200K window and
`medium` default are assumptions: custom services with smaller real windows, or backends that
reject `reasoning.effort`, can fail at the provider; those provider-error cases are not
live-tested.
Checks resolve external and pay-per-token destinations using selected credentials;
preserve service request IDs; inherit native metadata or known-model fallback capabilities;
intersect mixed-model capabilities; reject incompatible reasoning/input combinations;
and warn on unreadable or incomplete destinations. Error and budget fallbacks
participate in compatibility checks; idle/deleted destinations and fallbacks with an
explicit zero traffic share do not. Workspace-selector headers
are covered in `test_workspace_selection.py`. Provisioned endpoint identities remain unresolved.
Recovery checks cover failed metadata authentication, the shared lookup-time budget, and
credential-free custom-service draft previews. Relay and metadata parsing share the single-primary
traffic default.
Region- and provider-prefixed GPT targets reuse native metadata and deduplicate with unprefixed destinations;
component checks cover fallbacks, missing GPT metadata, and preserved incompatibility errors.
Dotted Bedrock GPT IDs and provider-qualified targets retain their request IDs while reusing
native context/reasoning metadata, with or without dotted model versions. OpenAI provider
prefixes (unprefixed or `us`/`eu`/`apac`/`au`/`jp`/`global`) match case-insensitively;
other three-part custom services, including GPT-named services
with dotted versions, still require destination lookup.
Unscoped routing retains distinct provider routes in the native menu even when they share
underlying metadata with a bundled GPT model.
Selected-credential lookup uses controlled time; the separate deadline case advances it
to verify that exhausted lookups do not run. Every explicit `system.ai.*` destination
gets hidden catalog aliases, including its native GPT ID when translated. The first-listed
destination copies the service's metadata; additional destinations use their own bundled
metadata when available, otherwise the service's metadata. Component cases mirror a
GPT-6 Luna service with a GPT-5.6 Luna fallback, with and without native fallback metadata.
Checks cover primary/error/budget order, inactive-destination exclusions, mixed non-system
identities, visible/first-service precedence, independent metadata copies, and duplicate-free
retention of bundled menu entries in unscoped catalogs. This catalog-content behavior is
scope-independent; configure-scope write behavior is unchanged. Alias-based
tool-search behavior has not been validated through live Codex inference.
Manual live validation on 2026-11-18 used a separate arclet, the `eng-ml-inference` profile,
Codex 0.169.0, and an opaque pay-per-token service targeting GPT-6 Luna. Public `ug configure`
generated native metadata with a `medium` default; `ug codex exec` completed a shell file read
and returned its hidden value without an effort override. Only the admin CodingAgentConfig
input used the existing fixture hook; destination lookup and inference were live.
A forwarding recorder confirmed the full service ID, `medium` effort, and HTTP 200 responses.
The same arclet also validated two 50/50 pay-per-token destinations (GPT-6 Luna and GPT-6.1 Sol):
the shared catalog passed native validation and completed the hidden-file task with `medium`
on the wire. The mixed primary/error/budget-fallback regression failed against the previous
implementation (`none` instead of shared `high`).

Known hosted profiles in `test_codex_catalog.py` cover Gemini 4 Argon and Carbon (`low`/`medium`/`high`,
default `medium`), Hydrogen (`low`/`medium`/`high`/`xhigh`, default `high`), Neon (`low`/`medium`/`high`/`xhigh`,
default `medium`, including the suffixed `gemini-4-neon-fast`), and Gemini 3.5 Flash
(`minimal`/`low`/`medium`/`high`, default `low`), all with 1,048,576 tokens and text and image inputs.
Native metadata takes precedence. Provider acceptance is not established by these component checks.

`mdm/windows-provision.Tests.ps1` checks Windows provisioning helpers without running the installer.
On Windows it also repairs a temporary package file with a protected ACL, requiring Users read/execute
but no write access, preserved owner access, and failure on an invalid target. These checks do not
provision a machine or establish an Intune end-to-end pass.

`test_macos_provision.py` runs the Jamf script with sandboxed paths and stubbed installers.
It covers shared Node/npm reuse and installation, checksum rejection, configure's MDM flag and
npm prefix, credential cleanup before alias setup, single-agent workspaces, configure failures,
and idempotent aliases.
It does not install real packages, contact Databricks, or establish a macOS/Jamf integration pass.
`test_linux_provision.py` does the same for `scripts/mdm/linux-provision.sh` on Linux. It also
covers Node older than 22, http workspace URLs, non-root runs and missing arguments, unsupported CPU
architectures, an alias block with no END line, and token parsing that ignores modules in the
working directory. It does not establish a Linux MDM integration pass.

`test_mdm_uninstall.py` and `test_linux_uninstall.py` exercise standalone uninstall behavior in
sandboxes with redirected paths, stubbed privilege switching and account lookup. Linux tests stub
`runuser`, `setsid`, and `getent`, cover user discovery, policy and runtime retention, and skip off
Linux. The shared path-alignment contract in `test_mdm_uninstall.py` runs on all platforms. These
checks do not run real privilege switching, `ug revert`, an MDM runner, or an end-to-end uninstall
on a provisioned device.

`test_security_scan_request.py` verifies the default-branch Security Scan's request
validation, GitHub-sourced policy metadata, main policy checkout and isolated hosted scan.
The resolver uses the event's run ID to fetch current CI metadata through the authenticated
Actions API, then finds the PR by the run's head owner and branch rather than its run
name, which stays the PR title while a fork's CI awaits approval. Cases cover incomplete
event metadata, PR-title run names, runs without a resolvable head, zero/multiple/stale
head matches, invalid/mismatched run IDs, revalidation of the fetched PR detail,
API errors/timeouts, and field-specific diagnostics; lookup failure never falls
back to the event snapshot. These fixtures do not establish live GitHub behavior.
This prerequisite installs the producer and reusable consumer without making existing CI
wait. `test_security_scan.py` covers commit-scoped waivers, trusted-author exemptions,
secret-name coverage, quoted diff paths and line numbers, decoder detection, build-hook
warnings, symlink handling, and multi-batch Semgrep report parsing. These tests use inert
fixtures; they do not execute contributed code or validate live GitHub event delivery,
organization settings, Semgrep rules or advisory-service responses. Bash cases run only
on non-Windows hosts, matching the scanner's Linux runner; Python parser checks also run
on Windows. Sensitive-path rejection asserts its annotation as well as the exit status.

Profile discovery component checks in `test_databricks.py::TestGetDatabricksProfiles`
require local metadata listing without validating unrelated workspaces, preserve PAT
filtering (including implicit PATs without DEFAULT inheritance), tolerate unreadable
local classification hints, and verify that the selected workspace still gets an
authentication check. They do not establish live login or end-to-end startup latency.

The Codex ChatGPT relay check in `integration/test_ug_codex_relayed.py` logs in with an
access token and requests a short `gpt-6-luna` reply, asserting the completed answer and
HTTP 200 through the relay. Its dedicated protected Linux CI job maps `CODEX_OAUTH_TOKEN`
to `CODEX_ACCESS_TOKEN`; `test_cuj_session.py` covers credential redaction from evidence.
File tools, desktop configure/revert, desktop inference, and browser sign-in are not covered.
Model-service relay has component coverage; no live model-service journey is configured in CI.

First-run CLI component tests cover native login selection for an explicit Codex model service,
Databricks auth for a stored-credential service, and preservation of existing machine policy.

The shared integration redactor masks both original and stripped credentials, even after
removal from the session environment. Component checks cover padded bearer and Codex tokens
in stdin/stdout/stderr artifacts and leave ordinary whitespace intact for blank credentials.

Codex routing component tests in `test_codex_metadata.py` cover spawn stamping,
main-turn metadata (including a JSON-null patch), on/off/on transitions, and normal
completion of a toggle turn before the next turn receives the new state.
Controls reads retry permission denials up to ten times during main-turn
submission and hook execution. Missing or malformed controls do not prevent connection.
Handler cases verify that main input and steering
wait while approvals, child interrupts, and upstream events continue; recovery uses the
latest state. Persistent failures forward the original request without a metadata update
or user-facing error, and a later turn can recover without reconnecting. Hook cases ensure
an unreadable off state never becomes an on stamp through inherited launch flags.
Shared controls and subagent model-mismatch diagnostics use debug logs. A failed subagent
route emits a warning with the HTTP status when available, without task or response content,
and preserves the original model. Audit records remain available.
These cases control filesystem and transport boundaries, not native Windows contention.

`test_codex_interaction_evidence.py` requires native delivery receipts matching the
child path and thread ID, including code-mode calls, and successful command receipts
matching the requested toggle. `test_integration_evidence.py` checks wrapped/blank-line
approval dialogs and known POSIX/PowerShell guards (early exit or else branch), rejecting
interpolation, extra commands, non-local execution, and incomplete dialogs. Launcher cases share POSIX/Windows setup
across first-prompt and subagent-only modes, preserving provider arguments, controls,
recipe metadata, saved configuration, and process cleanup.
See the [integration guide](integration/README.md) for live continuity journeys and their
transport/backend validation limits.

The busy-child journey passes its full assignment through an ordinary input file and
uses absolute input paths so a child changing directories can still run its gate command.
The exact gate command is fenced separately from prose to keep instruction words out
of the copied shell command.
It distinguishes the follow-up receipt from the original answer. Continuity assertions
remain the same; model task omission or a stale answer still fails the journey.

Direct Anthropic MPS coverage uses
`main.ucode.dont_delete_ci_company_anthropic_mps` in staging workspace
`4168069418041172` (`dbc-1bb9e8f5-bf3a`). Integration's `anthropic-mps` job runs
Claude and its `anthropic-mps-copilot` job runs Copilot, each on Linux and Windows.
Both are required. The workflow defines the workspace URL and `ug-ci-sp`
client ID as constants and authenticates with the
`UG_ANTHROPIC_MPS_CLIENT_SECRET` GitHub secret. CI never receives the Anthropic key.
The service allows only `claude-haiku-4-5-20251001`.
These lanes use the IT-managed `databricks-protected-runner-group` on Linux and
Windows for staging ingress, with Python and npm installs through internal package proxies.
Contract tests check that staging and existing lanes partition coverage, share the
same MPS fixture, and use separate workspace credentials. They also check staging's
managed runners and package proxies. Subscription relay, Bedrock, Foundry, and
dedicated CUJ2 retain their existing fixtures.
The staging job has its own fork guard and runs independently of the shared e2e
workspace validation.
Managed Claude defaults checks read the platform's actual machine settings file
directly, including `Program Files/ClaudeCode/managed-settings.json` on Windows.

Runner component tests cover workspace OAuth token requests and HTTP-error diagnostics,
including redaction of the client secret and encoded Basic credential before truncation.
These checks do not establish live authentication or staging network access.

Direct-provider coverage is consolidated in the installed-CLI journeys. The configure
picker journey checks a completed task on the pinned Haiku model and rejects a model
outside the MPS allowlist; Cases 11 check configured and fresh provider discovery.
These replace the legacy launch, raw inference, per-fixture listing, and fresh
`--version` checks. Generic MPS listing remains in
`test_e2e.py::TestModelProviderServicesDiscovery`;
family-alias resolution remains in `test_databricks.py::TestResolveProviderLaunchModel`.
A separate live `--model haiku` inference and raw Messages response-shape assertions
are no longer covered.

Subagent calculation journeys use short native task names. Offline evidence checks
still reject mistyped markers and wrong results in either the parent or child answer.
These checks do not establish the live model's copying-error rate.

Antigravity MCP web-search evidence checks accept homepage slash variants, omit
`utm_source` attribution, and separate closing Markdown from sentence punctuation.
Offline cases retain checks for the completed MCP call, official host, scheme, page,
meaningful query and fragment. These checks do not establish live search availability.

Windows Desktop global component coverage in `test_desktop_mdm_windows.py` exercises
real temporary publication files with simulated registry/ACL boundaries: native registry
view, foreign policy, refresh/removal, failed publication and retry, linked plugin rejection,
consumer-auth helpers, and deferred workspace skills. Existing macOS tests remain applicable.
Native global OAuth, connector deduplication, and UI lifecycle remain separate validation gaps;
the Windows native-loading experiments live on their own test branch.

Smart Router preserves the parent's native streamed response, including its synthesis
of subagent results. It does not inject an animal-labeled answer or replace parent prose.
Native component checks cover original text/thinking chunks, tool calls, errors,
foreground/background completion, and selected-model pinning through child continuations.
The launch receipt supplies selected and launched model identities without changing
inputs already reviewed by auto mode. These are controlled-provider checks, not live
router or model-quality measurements. Guidance identifies the launched model without
unsolicited comparisons with the requested model; comparisons remain available when asked.
Native Claude registration component checks distinguish the Agent model enum from the
Smart Router catalog, preserve the host description in routing-only mode, append the same
receipt-based guidance after orchestrator instructions and Usage notes, and leave the
description unchanged when routing is off.
Python component tests gate the routed level against the selected model's levels
and cover both router opt-in states. Native component tests cover the routed level
the mod applies: the proven levels only, inherited-effort replacement including an
omitted subagent_type and GPT targets, an explicit call effort winning, a record
without effort leaving the spawn untouched, and any parent model — a different one,
a missing one or an invalid one — still carrying the level, which the card shows
after a successful spawn.
These tests use controlled router responses, not live model requests.
Native routing components check the streamed parent reply on both sides of the fallback
gate: with Claude's local auto-mode fallback check on, parallel Agent calls are routed once
and only their `description` becomes `<animal> · <model> · <task>` while other arguments,
chunk order and non-Agent calls are unchanged, and `tool.call` does not route again; with
the fallback off (`CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC`, `DISABLE_TELEMETRY` or
`DO_NOT_TRACK` set, or `CLAUDE_CODE_AUTO_MODE_SERVER=1`), the reply streams untouched and
`tool.call` does the routing. Forwarded spawns carry the routed label on either side of the
gate, set after the permission decision so the reviewed call stays byte-identical; resumed
spawns keep their recorded description. Cards quote the neutral task title, a lone row shows
the label through rendering, and the completed-task notice's heading quotes the routed label
— matching either the written description or the spawn label — while its summary stays as
written. Spawn receipts are compared with the selection; cards, lone rows,
the agent list and completed-task notices show the launched model and flag a mismatch, a
missing launch model is not persisted, and saved receipts are restored per child on resume.
The agent-list assertions run only where Claude has that row (2.1.328 and later). Native
auto-mode cases retain their approval/denial and zero fallback-classification assertions
and keep the reviewed call's own description in the transcript.
The native status command checks old animal-only mappings, model labels with unchanged
live progress and counters, and identical activity labels without duplication.

Windows Desktop detection allows up to 30 seconds for the native package query.
Component coverage in `test_desktop_setup.py` verifies slow successful detection creates
UG's profile, while missing packages, timeouts, launch errors, and query failures leave
it absent. Query failures report their actual cause instead of asking users to open
an app that is already installed. Native Cowork CI still requires completed inference.

Native macOS Cowork inference is covered by `cowork-inference-macos` in
`.github/workflows/integration.yml`, alongside the Windows job. On a disposable
`macos-15-large` runner it installs signed Claude Desktop 4.23118.0, configures
installed UG through its CLI, and asserts a completed exact-answer task through macOS
Accessibility for the Claude Databricks Hosted and Anthropic relay MPS sources
(see `scripts/cowork-inference/README.md`). Both jobs block the
integration gate. Each macOS model source is one matrix leg that completes first-launch
onboarding and the folded-in file read in one owned Desktop session, then runs that
source's remaining capability checks sequentially: skill execution, the separate Smart
Routing on and off checks for Databricks Hosted, and MCP web search. The MCP policy is applied before the shared process starts
and restored after it exits; native WebSearch is disabled throughout the job. The hosted GPT and OSS sources
keep their file-read-only coverage, mirroring the Windows job's per-source legs, and
each source keeps its own blocking time budget and job ceiling. The skill task's account
directory stays on the same runner. Every check keeps its own step, result and evidence
under the leg's single artifact. An unfinished or unhealthy task stops and clears the shared
session; a later independent check starts a replacement without replaying that task. A failed
initial inference prerequisite skips dependent task submissions.
Contract coverage in
`test_integration_contract.py` checks the capability matrix and inference prerequisite;
these local contracts do not establish a live macOS pass. Apple Silicon, Code-tab, MCP
services other than `system.ai.web_search`, and file writes remain uncovered.
`test_macos_cowork_harness.py` checks sanitized evidence, private raw logs, multiline prompt
fields, exact enabled controls, bounded Accessibility retries, unambiguous model labels,
provider-service and relay-helper profile checks, model-picker switching from Desktop's
default, relay-only token forwarding, explicit expected-model forwarding through Terminal,
and rejection of wrong/partial/unfinished responses. Forwarding checks cover present and absent
model expectations and exclude unrelated secrets. Navigation coverage includes the
Cowork tab, the task screen under Claude, sidebar auto-opening, and refusal to proceed
without Scheduled, the prompt field, and Start task together. A completed task's routing-live
or response snapshot can recover once after a recorded VM reinstall without replay; pending tasks and
unrelated UI failures still fail. Failure-path component tests cover launch, cleanup, and
evidence-write errors, signal-handler restoration, temporary credential
removal, invalid UTF-8 in diagnostic transcript copies, separate UI/session capture errors,
and graceful timeout termination of a real isolated subprocess. Denied process-group signals
are tolerated only after bounded inspection finds no live members; live groups, failed
inspection and malformed output still fail cleanup without changing the probe result.
The same harness verifies the shared launch checkpoint, readiness at each handoff,
and startup before intentional shutdown with ordered cleanup evidence. It also checks startup after successful routing-on/off tasks and before
routing-on toggles. Shared-session cases cover checkpoint handoff, startup failure, missing
checkpoint and missing shutdown evidence; standalone cases cover a pre-stop race. Native
validation must cover the current consolidated sequencing.
Component tests also cover
transient OAuth and PAT-revocation retries, bounded bearer-command deadlines, and
fail-closed authentication errors. `test_integration_runner.py` covers the CI OAuth
bootstrap retry and redacted failure paths. Native app/OS
boundaries are controlled in these component tests; they do not establish live inference.

`test_integration_storage_diagnostics.py` covers evidence-write failures without retrying
or suppressing the original I/O error. Path metadata, volume space and the redacted unwritten
evidence go to stdout; on Windows a bounded PowerShell inspection adds disk/volume status and
recent storage events from the OS directory rather than the possibly unavailable temp volume.
Component checks cover unavailable paths/volumes, inspection errors/timeouts and redaction;
they do not reproduce a native Windows volume disappearing.

Windows first-launch configuration has component coverage in
`test_desktop_setup.py`: an installed MSIX creates the missing Desktop profile
store; absent installations, package-query failures, and timeouts leave it absent.
The native Windows Cowork inference job in `.github/workflows/integration.yml`
exercises real installation, UG configuration before first launch, and completed
inference through the desktop UI for Databricks Hosted and the Anthropic relay MPS; the
staging `cowork-inference-staging` job runs the same Desktop steps for the
non-relay Anthropic MPS, as three parallel legs on protected runners. Each leg completes
onboarding, and the skill leg also runs the inference check before its task. Each lane
then checks a selected local file and a user-authored native plugin skill, requiring
successful tool results and completed answers with random values absent from the prompts.
Both Windows lanes also run a `system.ai.web_search` connector search through UG's MCP proxy,
requiring an official Databricks URL shared by the tool result and the answer. Those jobs use a
minted, revoked PAT profile with `--use-pat`, since Desktop does not pass the job's bearer to
connectors. `test_desktop_setup.py` and `test_desktop_auth_cli.py` cover the PAT helper arguments
and reading a PAT profile's token.
`test_cowork_session_evidence.py` rejects wrong-session/file/value evidence, tool errors,
mismatched or malformed result IDs, malformed tool inputs and file paths, missing skill calls,
incomplete answers, and case-mismatched macOS paths. Follow-up checkpoint tests cover
trailing native metadata and reject empty transcripts or invalid UUIDs. It tolerates unrelated
non-message content and transcripts disappearing during polling without accepting invalid
tool evidence. Connector readiness tests cover delayed connection and deadline failure; PowerShell checks verify redacted proxy log contents use upload-visible names. Native PowerShell checks and macOS harness component tests cover separate stderr
diagnostics, failed plugin installation, and nested plugin listing formats. macOS component
checks reject mismatched or ambiguous native runtime skill copies. A file-read failure does not skip the skill case after successful baseline
inference; either task failure still fails the job. UC skill downloads,
external MCP calls, and file writes remain outside this native coverage. CI contract checks
verify workspace-credential event guards, installation without OIDC permissions,
and required Cowork success in the integration gate. Desktop jobs always test the checkout
with pinned dependencies; manual CLI version/dependency inputs apply to CLI jobs only.
The macOS job restores the pinned CLI and a dependencies-only runtime from trusted main caches;
it installs the current checkout after restoring, and saves caches before installing the checkout
or exposing test credentials. Explicit-ref fork runs do not use these caches. Contract tests
check the cache ordering, the trusted-writer guard, and that the runtime installs the locked
`uv.lock` dependency set.
Failure, cancellation, and skips fail the integration gate.

`TestSpinner` in `test_ui.py` covers interrupting the animation's frame wait on
normal and exceptional exit, clearing the terminal line, and leaving redirected
output free of animation threads. These component
checks use thread synchronization rather than elapsed-time thresholds; they do not
establish end-to-end agent startup latency.

`test_gateway_proxy_security.py` checks request rejection before credential lookup or
outbound HTTP across Claude and Codex relays, model-service relays, OTLP, and gateway-auth
handlers. Synthetic tokens and mocked outbound transport cover destination confinement,
path traversal (including gateway-auth cases beneath an allowed prefix), browser headers,
Host validation, query preservation, and refetch of an initially expired synthetic JWT.
Inference accepts Node fetch's lone `Sec-Fetch-Mode: cors`; OTLP and requests with additional
browser markers retain rejection. Existing
socket tests retain valid inference and OTLP forwarding coverage. These checks do not
establish live agent or Desktop behavior.

Proxy authentication regressions in `test_gateway_proxy.py` synchronize concurrent
401/403 responses and verify one refresh per rejected token generation, including
unchanged token values, delayed rejections, and recovery after refresh failure.
Non-forced lookups only supersede a rejected request when the token changes.
These component checks retain the one-retry limit; live provider latency is unmeasured.

Proxy diagnostic tests also cover concurrent file appends, disabled logging, and
stderr fallback when a log file cannot be written. `test_integration_terminal_screen.py`
uses a real Python subprocess and PTY to check that proxy diagnostics stay outside
the screen, ordinary stderr remains visible, and redacted evidence survives both
successful and failed tests. This is harness coverage, not live agent inference.
Headless diagnostic capture remains covered by `test_integration_contract.py`.

MCP/Skills browsing has component coverage in `tests/test_catalog_browsing.py`
(repository-relative path): paginated BASIC metadata, streamed rows, missing metadata,
UTC dates, keyboard selection/filtering/cancellation, loader cancellation, and rendered
80×24/40×12 table rendering and detail scrolling. Status coverage distinguishes selection
from configuration/installation, protects read-only managed MCP rows, and checks Skills
attribution against source identity, target directories, and surviving files. These checks
do not establish live workspace discovery or agent invocation coverage.

`test_skills_state.py` covers indexed attribution reconciliation, malformed directory containers and list
members, within-batch ownership changes, and orphan cleanup with persisted state. These are
component checks; live skill-download latency is unmeasured.

Integration runs a freshly installed ug wheel/release, exact real Claude/Codex
(and optionally OpenCode) versions, and the existing real e2e workspace. It has no application imports,
mocks, monkeypatching, fake binaries/services, or fabricated ug state.

Provider target component tests require explicit Messages API metadata for Claude across
Anthropic, Bedrock, Mantle, Foundry, and custom providers, and Responses API metadata for
Codex across OpenAI, Azure OpenAI, Foundry, Bedrock, Mantle, and custom providers. They
preserve multiple custom deployment names, reject missing metadata or incompatible APIs,
and cover provider-picker exclusion, the generic empty-target error, and `allow_all_targets`
bypass. Resolver, configuration, and launch tests verify custom-name Claude defaults and
explicit overrides without inventing a Claude family. Other tools keep their existing filters.
Opaque names such as `team-coding` have component coverage only; custom-provider integration
journeys use vendor model IDs.

| Category | Location | What it proves |
| --- | --- | --- |
| Unit/component | Existing `test_*.py` files | Individual behavior; dependencies may be mocked |
| Dedicated-workspace CUJ | `e2e_cuj/test_*.py` | Real user journeys against read-only, preconfigured workspaces |
| Existing e2e | `test_e2e*.py` | Real workspace behavior with some patched setup/internal calls |
| Connector skill behavior | `connector_behavior/test_*.py` | Real Claude decisions with generated guidance and synthetic connector tools |
| Integration CUJs | `integration/test_*.py` | Public configure, TUI, script, command, protocol, and lifecycle journeys |
| Installation | `integration/test_installation.py` | Fresh installed package, CLI, and local helpers without credentials on Linux and native Windows |

`test_agent_claude.py` covers relayed argv construction and settings merging: credential blanks
override caller values while preferences survive, normal launches remain unchanged, and managed
settings conflicts remain rejected. Default user scope and explicit source selection are covered;
subscription-status argv uses credential and provider blanks. Process OAuth is pinned in private
launch settings and excluded from auth-status argv. Native scope loading is not established by
these component checks.
Fixed-port subscription relay coverage checks fresh launches after managed-file touches, rewrites,
and unrelated edits; a changed enterprise base URL remains authoritative. Unmanaged `--user` and
`UG_SKIP_OS_SETTINGS` launches remain dynamic. `test_gateway_proxy_integration.py` checks the managed
URL and credential forwarding over local sockets, refresh after an upstream 401, refusal of an
occupied port, and relay shutdown on session exit. These checks use a local test upstream.

`test_budget.py` covers the workspace-authenticated spend-status client in
`src/ucode/budget.py`:
workspace URL/token reuse without account discovery or account CLI authentication,
personal/shared decimal parsing, optional percentages, pagination through empty pages,
invalid/repeated tokens, malformed responses, and discarding partial results after failures.
Budget IDs come from resource names, including when the deprecated ID field is absent or differs.
Future nonempty scope/period strings are preserved, alone or alongside known values.
Decimal checks cover negative and nonfinite values for all three numeric fields,
valid zero/fractional strings such as `"85.25"`, and explicit nulls treated like missing
optional fields. Null regressions cover each numeric field and all three together,
alongside complete and omitted-field statuses without losing valid limits. One representative
opaque API error covers client passthrough; command-specific auth/error cases and
later-page failure coverage remain separate.
Obsolete account-token tests are replaced by workspace-auth assertions. These are
unit/component checks, not live workspace or sign-in coverage; CLI wiring is separate.

Claude mod entry-point coverage lives in `test_claude_mod.py` (generated plugin contents),
`test_claude_smart_routing_v2.py` (launch wiring), and the explicitly selected
`native_claude/test_mod.py` suite. Claude 2.1.323 validates the module and runs its
TypeScript event-forwarding and launch-option tests in CI. Auto picker tests cover
selecting the last model in a large catalog, silent saves, and restoring a kept per-model alias.
`mod_tests/auto-validation.test.ts` and `native_claude/auto_validation.py` cover Auto with route validation: Auto routes while the
startup check is pending and stops on an unsupported, failed or missing result (a missing result
after 11 seconds records a timeout row). Rejection switches to Auto's underlying model at main
turn completion, or immediately while idle, with one reason-specific transcript warning before
the native model change. Session-control writes keep routing OFF after native model selection
reapplies launch environment settings. The command fixture enforces manual-disable feedback;
a failed explicit Auto retry turns routing back OFF and falls back without a feedback form or
upload, while preserving the session's feedback requirement. Manual submit/cancel cases remain
covered. Subagent completion does not trigger fallback, and a
newer manual pick wins. A saved unsupported verdict refuses Auto without changing the model or
checking again. Manual-model launches stay selected without a fallback warning. Their failed checks
stay quiet and offer Auto again, while an unsupported list shows a plain OFF band.
A later Auto pick reuses the saved result,
or routes until a pending check fails. Choosing Auto after a failed check routes while the check
reruns (or stays off with no validate command), and explicit `/model auto` entry retries before
opening its main-model chooser (`auto_validation.py`, with validation held asynchronously). Rejected validation closes
an open chooser and cancels its pending focus callbacks. A saved unsupported verdict
keeps that chooser closed even when a managed native hook bypasses the selection refusal.
HTTP 400 timing cases check that validation failure does not implicitly retry a pending Auto
selection, and that a later native picker confirmation still synchronizes routing after rejection
has closed the chooser. A failed explicit retry falls back immediately while idle, or when an
active turn completes. Unsupported and failed validation warnings survive native fallback
confirmations. Explicit manual selection clears the band warning, including native Set and Kept
confirmations for the current model. Explicit Auto reselection retries even when an earlier native
fallback was blocked. Failure cleanup preserves the main model captured by an open static picker.
A saved failed verdict keeps a narrow-terminal chooser reservation for an explicit retry without
leaving the chooser visible. Unsupported and failed checks leave optional manual-selection feedback
open with routing OFF: submitting finishes the requested manual selection, while cancelling runs
the pending fallback. Failed checks arriving before Auto restoration or before the feedback form
opens preserve that request and its fallback after cancellation. A newer direct `/auto` chooser
supersedes queued manual-selection feedback. A session restart clears an unfinished turn's
fallback deferral. A feedback form placement failure after rejection offers retry guidance
without a routing-state claim and allows the pending fallback to finish.
The native TUI submit case also issues `/smart-router off` while the Auto feedback form is
open, with the bundled Smart Router skill installed as it is at launch. It requires the Auto
command's `/model` guidance, keeps command errors in its result file, and verifies that the form
and routing remain intact before completing the manual model choice.
Confirmation-dependent Auto validation runs through real Claude 2.1.323 and 2.1.325 pickers,
feedback forms, and command receipts. Watcher errors, narrow retries, feedback timing, and newer
manual/static selections retain their behavioral assertions. Task matching excludes native title requests.
Engine/plugin fallback-warning checks remain in TypeScript; native Set receipts cover manual clearing.
Native cases reuse `messages_api.py` for HTTP responses and `AgentTerminal` for onboarding and input.
Generic failed-retry and turn-completion fallback checks remain in the TypeScript component suite.
Messages, route validation, and feedback upload use fixtures, so this is not live Gateway E2E.
A stale active selection may require Claude's normal cache-change consent after its prior manual response.
That case verifies one retry, routing OFF, the fallback request/warning, and no ug feedback before Yes;
it then requires a fresh native receipt. It does not prove unattended fallback across native cache consent.

`mod_tests/routing-logs.test.ts` checks that only a failed check's detail in Auto with a validate
command adds the retry hint. These control the validation result and
the validate command's reply; the live journeys use the real Gateway.
A fresh Claude process reads a saved custom Auto alias. Its `/context` output verifies the catalog
window and an explicit compaction preference.
`test_claude_launch_settings.py` checks the 200k fallback written to the alias, catalog bounds, and precedence with native settings on disk,
including an unreadable settings document. The existing Claude
skill-toggle integration journeys check the live recipe payload field (launch recipe at
launch and after off/on, DISABLED after off) and Agent/Task delegation descriptions.
The native mod component test also checks runtime flag capture and off/on toggling.
Native request-construction checks verify the
description switches after both native commands and CLI session toggles, including
native toggles after resuming a saved prompt-snapshot fixture. The description includes
instructions to end the current turn while awaiting a
background completion notification, and retains native follow-up guidance and the Agent
schema, including routing-only and missing-marker launches. Omni launches get the
orchestrator description like other eligible launches.
These deliberately unauthenticated requests do not establish
successful inference or delegation quality.
See [the mod guide](../docs/claude-mod.md).

Native mod component tests cover stable random animal labels, 102 distinct names before
numbered reuse, unchanged execution inputs and row controls, and pending-to-completed
name stability. They cover a lone call's decision under its Agent row and parallel calls
drawn as cards above the parent's next reply in call order (replies drawn before routing
never used, calls still routing waiting for a later reply, cards kept across a turn that
ends while a background agent runs and dropped on abort), distinct IDs for identical tasks,
nothing above the prompt, pending row and turn-spinner routing timers, and disabled/failed
routing. Brief tests cover fresh task-file reads, session changes, aborts, routing toggles,
and user text copied from an inspection. Native brief tests cover parallel brief-less
spawns with a held brief being refused, and after a refusal every later owner spawn of the
turn routed with the retry flag and forwarded as written, never refused, with explorers and
parallel batches unaffected and the next turn starting fresh. A hidden main TUI never forwards
a composed brief bare, and a held brief with no review rewrite API is refused.
Python tests cover the inspection provenance signal, the normalized Claude check that leaves a
re-spawn carrying the request as written, Codex's exact-prefix check, the retry flag skipping
composition, `test_failed_promise_write_gives_the_full_brief` (a promise that cannot be
recorded gives the full brief), and the partial-quote note that still composes. The
permission-mode attach promise is covered too: the root is told the request is attached only
in auto and plan mode, with the main TUI on. Auto models, the server-review flag, the telemetry
and nonessential-traffic opt-outs and unreadable controls all withhold it.
These checks do not establish live parallel-agent TUI or gateway coverage.

The bottom-bar regression in the native mod suite checks the spawn's returned child ID
against its transcript animal name, reverse completion order, a model-only spawn override,
denied/unrouted spawns, and nonblocking mapping-write failures. `test_claude_mod.py` exercises
the generated `subagentStatusLine` command, including paths with spaces, child-ID lookup,
session isolation, missing/partial records, progress/token updates, and terminal-control
filtering. These component checks do not establish interactive native-panel rendering.

The native auto-mode regression serves controlled server verdicts to the real Claude binary.
An approved Agent call retains its original input and starts a child on a different routed
model without invoking the fallback classifier; a flagged call remains denied and starts no
child. The fallback response is deliberately malformed, so an input rewrite fails the test.
These are component checks, not live gateway evidence. Forks and resumed agents bypass routing.

`test_agent_antigravity.py` covers the Antigravity CLI agent: Databricks-to-Antigravity model
names (dotted versions, `-preview` names and their tiers, image models dropped), the `agy models`
selection-id lookup, the gateway-mode environment, skills.json/mcp_config.json merges and the
entry-scoped skills.json revert, explicit selection of the discovered default or saved provider
target on bare launches (including preview-model tiers), and launch cleanup (spawn failure,
nonzero exit, Ctrl-C). `test_gateway_proxy_integration.py` runs the Antigravity proxy hooks over
real local HTTP (model path rewrite, `includeThoughts` body fix, provider header, Gemini-only
route). `test_agents_init.py`, `test_mcp.py`, `test_cli.py` (including `ug revert` keeping
skills.json entries added after configure) and `test_agents_commands.py` cover dispatch, the
native installer, `agy mcp list` parsing, `ug antigravity`/`ug agy`, and
`ug agents add antigravity`. These are unit/component checks. Automated live coverage is the
eight journeys in `integration/` (blocking Linux CI lane, Databricks Hosted and the Gemini
Enterprise MPS; see `integration/README.md`). The MCP journey uses `system.ai.web_search`
on pinned Gemini 3.8 Flash instead of SQL. It requires a completed call to the exact server,
tool and query, and an official Databricks URL present in both its result and the final answer.
Native file-reader guidance avoids shell-based tool discovery; permissions remain scoped to
reads and that MCP server. Offline evidence checks reject denied actions, provider/tool errors,
missing or unrelated calls, empty answers, misleading domains, and answers absent from the
search output. URL matching ignores surrounding Markdown emphasis and inline-code markers,
while preserving paths, queries, fragments, and unformatted literal asterisks.
These checks do not establish live reliability; SQL execution is no longer
covered by the Antigravity MCP case. Headless journeys save model request URLs even when
the command fails or times out.

`test_opencode_family.py` covers the code OpenCode and Kilo share in `agents/opencode_family.py`.
Kilo's rendered auth plugin must equal OpenCode's V1 plugin for the same state, and OpenCode's V2
plugin must share the V1 prelude. The plugin must list the same provider ids as `PROVIDER_KEYS`,
and Kilo must write the V1 plugin whatever Kilo version is installed. The token command in the
plugin must carry the host, the profile, `--use-pat` and `--force-refresh`. The shared `render_overlay`
and `model_overlay` are called directly: each provider bucket reads only its own limits lookup.
These are component checks.
Version, path and token lookups are patched on the wrapper modules, so they do not establish live
OpenCode or Kilo behavior.

`test_opencode_family_models.py` covers how both agents resolve an explicit model, pick a default
model and check the installed version: the exact error messages, Kilo's configure hint and Kilo
ignoring `opencode_default_model`. The default is the first model of the first non-empty bucket in
the order anthropic, gemini, oss, openai, grok, so a workspace with only GPT models still gets a
default. Amazon Ergo and then Qwen3.5 122B follow the other `oss` models. When Qwen is the only `oss`
model, `oss` goes last, so offering Grok changes a default only when that default was Qwen. The
installed version is patched on each wrapper module, so these are component checks and do not
establish live OpenCode or Kilo behavior.

`test_opencode_family_write.py` covers how both agents write their config file and `mcp` table:
the tool name and keys recorded as managed, the one state save, when a token is fetched, the
backup, the stale provider list (both agents remove every managed provider id), and
the MCP writers' return values and untouched files. The version, token, state and path names are
patched on each wrapper module, so these are component checks and do not establish live
OpenCode or Kilo behavior.

`test_opencode_family_overlay.py` covers the overlay both agents render into their config file: the
whole output for all four providers, the User-Agent and request-tag headers on every model, the
workspace selector taken from the first base URL, and token limits only on OSS models. The version
and base URL inputs are patched or passed in, so these are component checks and do not establish
live OpenCode or Kilo behavior.

The `openai` bucket holds the discovered Codex-family models minus ids whose name contains
`gpt-oss` (`openai_models` in `agents/opencode_family.py`); `codex_models` itself keeps them.
`test_cli.py` covers this on discovery: an opencode-only or kilo-only configure stores
`codex_models` and the filtered `openai` bucket
(`test_opencode_or_kilo_only_configure_persists_gpt_models`), and the state built for live
`ug status` has the bucket, with the buckets in the order anthropic, gemini, oss, openai
(`TestStatusLiveModels`). `test_managed_resolve.py` covers the managed path: OpenCode's buckets
include GPT models, a GPT-only config is servable and a gpt-oss-only config is unservable. These
are component checks.

`ug configure --global` (machine-wide settings only) is covered by unit/component checks:
`TestConfigureScopeFlags` in `test_cli.py` (the flag lasts one run, per-user-only agents are
skipped as a no-op, `--mcp`/AI Tools/`UG_SKIP_OS_SETTINGS` are rejected, the picker offers only
Claude/Codex, skills, MCP restore, Desktop and Cowork are skipped, and an installation in a
user's home folder is rejected, an agent failure fails the run only after the other agents and MCP setup; `TestPerUserPaths` in `test_managed_files.py` and
`test_user_profiles_dir` in `test_system_cross_os.py` cover the location check), the `global_flag` tests in `test_agent_claude.py` and `test_agent_codex.py` (only the
managed file is written, plus Codex's machine-wide model catalog for a static list; relay, legacy
Codex and platforms without one fail), and
`test_mcp.py` (no user-scope MCP fallback).
`TestConfigureSharedStateMcpCleanup::test_explicit_configure_switch_restores_saved_mcp_entries` covers
a `--global` workspace switch followed by a normal configure of the same workspace; these
unit checks mock the sudo write. `integration/test_ug_configure_scope.py` covers the files a real
`--global` run writes from a shared installation, and the later launch (see `integration/README.md`).

`test_mcp.py` and `test_cli.py` cover Claude/Codex MCP setup without their CLIs:
finding an existing config, creating one with `--agents`, and reporting status
from the file. They also check malformed config errors and stale client choices.
They use temporary files; real desktop apps remain untested.

`test_integration_contract.py` checks that isolated test sessions set Antigravity's
`AGY_CLI_DISABLE_AUTO_UPDATE` to the required literal `true` and the desktop app's
`CODEX_SPARKLE_ENABLED` to `false`, overriding inherited values.
This component check does not run the native updater; the integration runner retains its
before/after agent-version check.

`test_integration_managed.py` checks that Codex state snapshots never read disposable
executables under `.codex/tmp/arg0` or `.codex/tmp/arg0-linux`. Persistent file additions,
removals, and byte changes remain visible. These are offline checks of the snapshot helper;
the managed integration journeys exercise real configure and override rejection.

`test_ug_headers.py` covers the `UG_HEADERS` parser and the `--header` flag, `test_databricks.py`
ug's own requests carrying them, and `test_agent_codex.py` `UG_HEADERS` reaching a Codex launch
(plain and smart-routed) through `env_http_headers` variables, with no value on the command line and
no profile write. `test_request_tags.py` and
`test_agent_codex.py` cover Isaac launch tags reaching both `UG_CODEX_REQUEST_TAGS` (which a locked
provider sends) and the launch overlay's `-c` header, managed tag precedence, ASCII-only output, and
unchanged tags on invalid input. No automated test checks the
header at the gateway.

`test_claude_routing.py` and `test_claude_smart_routing_v2.py` cover recording the
original model selector, agent type and tool-call ID alongside the routed target.
Omitted selectors stay null. These local audit checks do not establish a resolved
inherited model, an executed-model match, or a remote metrics export.
`test_smart_router_session_log.py` covers per-session records, marked denial rows, privacy, retention,
permissions, failure handling and Claude subagent wiring; these are local component checks,
not live agent, Windows, or gateway coverage.
Record-shape assertions live here; missing/unreadable reader behavior is covered through
the CLI tests below. Filesystem failure cases cover directory creation, opening, and locking.
`test_smart_router_logs_cli.py` covers the hidden `ug smart-router-logs` JSON reader.
Its Codex fallback cases also check retained overview/detail history while off and reject
another session's detail ID. `test_codex_smart_router_logs.py` exercises the same local
reader through the native session tool: empty history, exact CLI report parity, recorded
model/source identities and literal content, saved validation failures, missing or invalid
controls, malformed/unknown/ambiguous IDs, and root binding. Malformed IDs fail before
any history read. Blocked local I/O cannot block or undo concurrent on/off controls.
The existing usage action retains its report contract. These are component checks;
they do not establish native Desktop UI behavior, skill-turn inference counts, or live usage.
Python supplies `selected_model_display_name` for overview/detail selections and `display_name`
for detail candidates and validation options through additive response fields. Component cases cover numeric and
legacy aliases, context hints, custom names and malformed aliases without changing stored
JSONL, raw model IDs or recorded Desktop labels. Native pane cases consume reader names,
retain raw candidate/explanation identity even when labels collide, and fall back to the
recorded model, with only its gateway alias decoded, when optional display fields are absent or
invalid. The selected model shows its recorded `canonical_model`; other candidates and route
validation options have none and show as offered. The log detail labels the canonical id `Selected Model`
and adds `Model Source` with the service id when they differ. Desktop Markdown prefers the canonical id,
then recorded profile labels; these checks do not establish a live Desktop UI pass.
`test_smart_routing_canonical_model.py` covers reading `params.canonical_model` from the
`routes:select` response, and carrying it to the Claude mod's route output, the subagent routing
box, the Codex first-prompt notice, the Claude print-mode notice and the owner pin. A server that
omits the field gets the model as offered.
Coverage also includes overview shape/order, malformed/foreign-version/unknown-type line skipping, missing and unreadable sessions,
and `--decision` hit/miss; local component checks only. The table, its Markdown form and the
native pane rows list the recorded routed effort beside the selected model; the pane drops a
level Claude does not accept rather than showing it, and the table shows `—` for older records
without effort.
Native logs-pane tests cover rendering and
launch gating with a fake logs reader, drill-down into preview-only decision details (metadata,
stale-request handling, Back navigation, detail-load failures and their error envelopes), reader
errors and recovery including truncated output, missing configuration, and refreshes on turn
completions and new subagent spawns while the pane is open. Long selected-model names fit the
list rows while the full name and candidate service ID remain available in the detail view.
Exact styling and missing-width
fallback are not asserted; interactive pane and live-session coverage remain absent. The refresh
case holds a reader pending while turn completion/status cleanup and foreground/background spawns
proceed, and checks that parallel spawns queue one rerun; resumed/denied spawns and closed panes do
not trigger reads.

`test_claude_credential_blanks.py` covers credential and Claude provider-switch blanks across
bare, global, and user configure modes. It checks that a plain launch makes no privileged write
after another writer drops them, skip mode, revert, and admin passthrough not overriding them.
`native_claude/test_credentials.py` runs Claude against a fake API with both shell variables set: the blanks make it send the `apiKeyHelper` token, or on the relayed
path its own OAuth token, with no empty header; without them the shell's values win (control cases). It
skips on a machine with Claude managed settings, which would replace the fixture's. The same native suite
checks relayed user hooks, skills, MCP, headless OAuth pinning, and isolated credentials with a
local relay and simulated upstream, including explicit user-scope exclusion. CI is configured for Claude 2.1.323 and
2.1.325; this does not establish live gateway or browser OAuth behavior.

`native_claude/test_poll_hold.py` runs the installed poll-hold PreToolUse and PostToolUse commands inside a real
Claude session. A scripted model has a subagent start a 20 s background build and poll its output file. With
routing on, the second poll is held until the harness appends the exit marker, and the finished read lifts the
subagent's counters; after routing is switched off through the session controls, the next poll of the still-running
task returns at once and the poll-hold state is left untouched. Component cases are in `test_claude_poll_hold.py`.

`test_claude_header_mod.py` covers installing the Claude header mod's files and managed entries
(no rewrite when unchanged), keeping an admin's `prependPlugins`, a failed install never enabling
the plugin, revert removing the files and keeping the guard, the sudo allowlist, `header_mod_active`
needing every file, an unreadable mod folder, and non-UTF-8 managed settings. It also covers
headless configure (installing beside an existing managed file, skipping without one, and a
terminal hint when sudo needs a password), and the Windows install and removal under Program Files. `native_claude/test_mod.py` validates the mod and runs its merge tests
(`native_claude/header_mod_tests`). `test_claude_header_mod.py::test_the_mods_built_in_reservations_are_the_headers_ug_reserves` checks that the mod's built-in reserved list matches ug's. `native_claude/recipe_mod_tests/request_gate.test.ts` checks standalone
gate admission, contention, deadlines and notices independently of request handling.
`native_claude/recipe_mod_tests/route_classifier.test.ts` checks standalone route and alias classification; `recipe_ownership.test.ts` checks write provenance.
`native_claude/recipe_mod_tests/register.test.ts` checks Isaac launch tags, managed tag precedence and reapplication after settings reload.
Claude re-reading `ANTHROPIC_CUSTOM_HEADERS` per request was
checked by hand on Claude 2.1.304. The existing organization mod reads the effective language and adds shared context only in routed
sessions, without rewriting Agent inputs or changing HTTP transport. It preserves other context,
translation targets, quotations and code identifiers, and follows the assigned task when the
language setting is absent. Unchanged prompts add no repeated instruction; language changes
refresh cached child context and the parent's preference. Native tests cover a same-session
English-to-Chinese settings reload, unchanged-turn deduplication, routing toggles, Chinese,
unset and excluded user settings, approved foreground/background calls and one denial per mode.
They require the selected child model, unchanged reviewed inputs and no fallback classifier.
Language inheritance requires the current UG organization mod installed by `ug configure`
without `--user` or `UG_SKIP_OS_SETTINGS`. Launches do not elevate or update managed files.
A missing, outdated or unverified third-party mod produces a routing-launch warning; routing
continues unchanged.
These controlled-provider checks establish instruction delivery, not generated-language compliance.

The same managed mod enables GPT cache-boundary preservation automatically on supported
UG-backed launches with Claude Code 2.1.321 or newer. UG launches require 2.1.323 or newer.
Smart Router is not required;
`UG_CLAUDE_GPT_CACHE_BOUNDARY=0` is the emergency opt-out (`=1` remains compatible).
It moves one eligible Messages cache marker to the request root through native `http.fetch`,
without a local proxy. The model gate follows UG's GPT identifier forms: bare, `databricks-`,
`system.ai.`, discovery aliases, and the `[1m]` context hint. The outgoing model is unchanged.
GPT-OSS, non-GPT models, custom model-service names and external-provider pass-through routes
are outside the GPT translator contract and remain unchanged.

Launch tests cover ordinary and routed launches, version, installed-source and relay guards,
and preservation of activation when routing setup falls back to an ordinary launch. Hook tests
also cover direct Claude launches using the effective UG gateway configuration, explicit opt-out,
and disabled-launch overrides that prevent that configuration fallback. Native tests capture
parent, ordinary-child and routed-child requests without overriding their Messages payload,
including GPT models beyond Terra/Sol. Separate controlled payload cases retain deterministic
out-of-order tool-result checks, disabled/untrusted mods, origin guards and explicit root controls.

The gateway resolves a root marker after translating and ordering tool results. Native requests
ending in system context therefore qualify alongside user-ending requests; their content and
order remain unchanged, and exactly one marker is moved with its original TTL. Existing root
controls win. Hook tests retain the original transport fields and cancellation signal.
The managed-mod test uses Linux bubblewrap to isolate `/etc/claude-code`; the host policy is untouched.
It skips before 2.1.321, where the launcher unit tests cover the unsupported-version guard.
CI runs the 2.1.323 compatibility lane and runs the native suite on 2.1.325 with bubblewrap.
The latter lane checks user-namespace support before testing; a failed prerequisite fails the job.
Claude 2.1.325 rejects rewritten authenticated requests when `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC`
is nonempty (including `0`); the optimization passes through in that mode, retaining the policy.
Inactive launch reasons are recorded with `UCODE_DEBUG=1` rather than warning on every launch.
These checks establish payload transformation and native activation, not gateway cache hits,
benchmark quality or dollar savings.

### Routing-off feedback

`native_claude/mod_tests/register.test.ts` covers native off's launcher bindings,
collection controls, frozen routing context, duplicate suppression and recovery.
An invalid control acknowledgement warns only when capture was attempted; otherwise
it is logged for debugging. Routing stays off and capture remains unconfirmed.
`native_claude/test_mod.py` also exercises
the real Python control writer. `test_session_controls_per_session.py` runs the real toggle,
native-off writer, routing hook and root-model recorder against one agent-view launch directory:
one session off leaves its sibling on, the recorder honors that session's controls, and a command
with no valid session ID is refused. The mods' `register.test.ts` cases
cover the hint row, language context and recipe per session. `test_claude_launch_directory.py` runs
real ug processes against a launch directory and job states: it stays only while a job may name
it. `test_smart_router_feedback.py` and `test_codex_metadata.py` cover Codex's automatic handoff and retained manual feedback.
Codex permission cases require no collector dispatch for textual opt-outs; failed
toggles leave routing on without requesting approval.
These component checks do not establish receiving-side acceptance; see the
[live acceptance checks](integration/README.md).

`test_claude_answer_delivery.py` covers Claude answer selection, composition, ownership,
failed tasks and resumed revisions using transcript inputs, background summaries that
native Claude rewrote (harness notes, hand-back pointers, block joins; an unexplained
summary delivers the child's text, or the hand-back when there is none, and records
`ug_cli_error` under `claude_answer_delivery` with `continued_with_fallback`), plus real subprocess I/O,
stream-input bypass and capability lifetime, and the startup metrics handoff at the
Claude spawn. Ug's own delivery failures (unparseable output, rejected selections)
record `ug_cli_error` under the `claude_answer_delivery` operation, and Claude's own
nonzero exits record none. Text, JSON and streaming JSON results
stay on stdout when UG redirects its diagnostics to stderr. Live model/gateway
selection and hook activation remain uncovered.

The **harness-latest** workflow runs every six hours on `main` and currently covers
smart routing only.
It resolves npm's `claude-code@latest`
and `codex@latest` tags to exact versions and records them in its artifacts. Three
isolated runners cover all of CUJ4, both agents' routing-hook cases, and the managed
skill-toggle and first-prompt banner cases. The Claude toggle cases assert the actual
recipe header values across on → off → on. It runs separately from PR checks, so
failures do not block merges. Existing pinned-version lanes remain.
All three suites use the same resolved versions. After success or failure, one
Slack message is sent through `SLACK_WEBHOOK_UG_CODING_AGENTS_POD`, including the
versions and a workflow-run link on success or a failed-job link on failure. Component tests in
`test_integration_contract.py` check the messages, setup failures, job timeouts,
GitHub link fallback, and Slack delivery errors without sending live messages.

Opt a test or class in with `@pytest.mark.harness_latest`, or an entire module
with `pytestmark = pytest.mark.harness_latest`. The lane discovers marked cases
under `e2e_cuj/` and `integration/`; no workflow edit is needed. Integration cases
retain their agent and workspace markers, including `managed_fixture` when needed.
See [the harness opt-in guide](integration/README.md#opting-into-harness-latest).

CUJ 4's Claude-only preset band journey (separate from the delegation journeys) checks Claude's ON/OFF status band, routing scope, and
updates after off/on toggles, and that the band is hidden after the launch turn and by
the second turn after each toggle. They also check that the prompt hint row under the
input ends with `smart router ON` from launch, flips to `OFF` and back to `ON` with each
toggle, and keeps that state after the band hides. Checks ignore terminal styling and
trailing UI controls; offline cases reject stale states, wrong routing scope, and command
confirmations, and keep the band, the hint row, and the toggle reply apart.
The mod's own tests (`native_claude/mod_tests`) cover the same rules for both toggles
without a live agent. They also cover the hint row's ` · N subagents running` suffix:
only native `running` statuses count, one uses singular wording, background work survives
parent-turn completion and routing toggles, existing tails are preserved, and zero hides
the count. Each entry shows the helper's name, its launched model unless the display flag
is `0`, and rounded elapsed time; entries past the budget fold into `+N more`.
A mounted row updates on the one-second timer without another prompt or a
redraw when the rendered text is unchanged. This count has no live TUI coverage.
They also check the Agent `tool.describe` hook: a host `Usage notes` section is kept, and
a host description with a missing or empty section still gets the fixed SendMessage
continuation note, with the `fork` exception only when the host offers fork subagents.

The live `test_smart_router_claude_resumes_same_subagent_with_send_message` journey
spawns one child and follows up through `SendMessage` by ID or name, requiring
both hidden file answers in the same child transcript and exactly one Agent/Task task:
Claude may redundantly re-spawn the byte-identical task while waiting for the first
child's completion notification (run 42721826953), so duplicate identical Agent/Task
calls are tolerated before the follow-up; a differently tasked spawn or any child
session or Agent/Task call created during the follow-up phase still fails, and the
resumed child must be one of those pre-existing children. Each phase completes once
the child's real answer reaches the parent (a native child-ID peer message or a parent
assistant answer); a parent hallucination stays in the artifacts but need not restate
the value (Windows job 129537991866). Each parent SendMessage is classified for the
original child: `resumed` (the native result
resolves to the child's ID), `queued` (accepted for the still-running child, `pin.id` equals
its ID), or `rejected` (a failed, undelivered send addressed to the child, as for an invented
`notify_when_idle` option). The journey requires at least one `resumed` send and tolerates
`queued`/`rejected` only alongside it (runs 41759864769 and 41768149986). Only parent
SendMessage calls are checked; child replies to the parent are allowed. Offline checks reject
missing recipients, other agents (resumed, queued, or addressed), unknown result shapes,
missing tool results, and a follow-up set with no real resume or with more than one
resumed child. The capability requires Claude 2.1.314+; run the UG journey with
Claude 2.1.323+; description-only component checks do not prove continuation.

CUJ3 expects GPT Luna in both agents' catalogs and pickers, including Claude's gateway alias,
and covers an explicit Claude headless task on that model.
Its Claude decoy catalog includes both Claude and Codex decoys; neither belongs in the scoped picker.
The managed Claude parent-schema journey expects numbered GPT models to carry `[1m]` in the
picker while retaining the catalog's display label.

Dedicated CUJs reuse `integration/utils` session/terminal mechanics and file-task
and transcript readers, not its config stubs or pytest fixtures. Prompt/model
correlation remains CUJ-specific. Concurrent runs may read the same CUJ workspace.
Workspace operations reuse the base class's authenticated Databricks SDK client;
offline tests require GET-only API calls and verify config changes fail without repair.
The live fixture compares configuration before and after the journey, even on failure.
CUJs never republish configuration or create a remote reservation.
CUJ helper tests also verify that unsupported agent names fail rather than defaulting to Codex.
Offline PTY checks verify that the Claude background-task wait observes "No tasks currently
running", a native task menu containing only completed rows, or a completed task detail panel
before sending `/exit`, without stopping tasks or confirming an exit dialog. Detail panels
accept native and routed agent-type titles and require the native footer and completed status.
Running/scheduled sections, incomplete row counts, and completed-task text outside the native
task view cannot satisfy the wait.
The live Claude subagent skill-toggle journeys use this wait after their final calculation.
CUJ4's Claude delegation sessions also use it after verifying delegated file tasks: a completed
answer does not prove that a resumed child has stopped running.
They cover Claude/Codex helper dispatch and rejection of routing decisions without
the agent-specific prompt-submission evidence.
The shared preset CUJ runs both agents for every version and derives routing and
orchestration assertions from each agent's resolved flags. Both must complete a native
child task. Every Claude preset also opens `/smart-router logs`, requires a nonzero session
routing count, and closes the pane before exit. This includes presets that hide inline model
details; these live log-pane checks have not been run locally.
`subagent_orch_v0_claude_only` routes Claude's child; Codex uses the managed
default without routing requests, new router decisions, recipe headers, or orchestrator context.
Enabled Codex presets check `x-codex-turn-metadata` on successful parent and child
inference: the recipe matches the router selector, `/root` has state `on`, and the
child's `agent_name` ends in `__sr_on`. Both retain the matching legacy recipe
header and omit the payload field; disabled Codex presets omit routing metadata fields.

Codex startup checks in `test_e2e_cuj_helpers.py` replay the 0.154/0.165 prompt layouts
and delayed hook review. The driver waits for the model/directory footer before typing;
the early startup draft is insufficient. These offline PTY checks do not run native agents.
Captured-screen checks in `test_integration_evidence.py` allow up to six blank or
ASCII/box-drawing border lines between Codex's input prompt and project footer,
rejecting numbered choices, missing/wrong-project footers and intervening text.
The offline PTY startup checks also retain hook review over a visible ready screen.
Live latest-agent journeys still require CI validation.

Agent-specific smart-routing preset component checks cover shared base presets, explicit agent mappings,
complete per-agent validation, session precedence, and preserving the preset selector
until managed-default agent selection.
They also cover the `subagent_orch_v2` alias of the V1 mapping, Claude's preserved V1
mapping, unknown-selector no-op behavior, routing/environment restoration, and the distinct
legacy and revision gates for per-prompt routing and routed effort. Compact-root tests pin the
default and require a native routed child and decision row, with controlled upstream responses.
The compact-root v1 launch check covers the Claude-only summary flag and nested-launch isolation;
its native smoke requires a routed child and no summary request. A controlled A/B enabled
SDK summaries and held routed children past the 30-second timer: v0 made one summary request and
v1 made none; each recorded one delegated row. Non-Claude preset and dispatch tests cover
cleanup before Gemini child and Codex preflight launches. This is not live inference.

The Codex orchestration component suite is `test_codex_owner_contract.py`. It covers the
forwarding instruction the orchestrator hook appends when the bundled skill carries
delegated-owner markers, the complete workflow with its truncation self-heal, compact-hook
delivery, the fail-closed behavior for unreadable or marker-corrupt skills, and the
hash-bound contract the library extracts. The actual bundled skill
is checked for both contract delivery and the absence of an unsupported capability claim.
`test_codex_smart_routing_v2.py` checks root-model cleanup and recording on the first turn,
including failed selection and missing-prompt behavior. `test_codex_routing.py` checks that
an expensive reviewer is denied and logged without leaving a pending decision, and that an
owner spawn on a delegating turn (worker, reviewer, `default` role or no role) reuses the
prompt-time pick with no second router call. `test_smart_router.py` and
`test_claude_smart_routing_v2.py` cover the owner-pin contract for both agents: worker,
reviewer and unnamed owners pin, a reviewer never inherits a pick a worker recorded at spawn
time, only worker and unnamed owners record a pick, and explorers, children, other roles and
other plugins' namespaces never pin. They also cover equal-cost router picks being declined,
an empty explorer menu preserving its session-root fallback, and explicit model choices remaining
with their caller.
The proxy tests exercise a local relay with a simulated upstream gateway;
none of these component checks is a live Codex, gateway, or quality run.

The shared request recorder and native compatibility-retry checks live in
`integration/utils/request_recorder.py`. The CUJ adapter keeps its existing
configuration glue and imports those helpers; request forwarding, header
redaction, and paired response assertions retain their behavior. The integration
runner installs `httpx` in its isolated test environment for these helpers.

CUJ3 and CUJ4 also verify Claude's native recovery from the known thinking-display 400:
the same payload without display must receive a non-empty 200 for adaptive or enabled thinking.
If the next attempt rejects `safeguards`, only its native removal is accepted before the final 200.
Retries match system context and session metadata so concurrent parent traffic is excluded.
Offline regressions reject missing/failed retries and changes to the model, prompt, budget, or effort.
Delegated tasks wait for the native child's answer, independently of the parent's final turn.
Offline checks require the child's hidden file value; a parent-only answer cannot satisfy the wait.
First-prompt tasks retain completed parent-turn evidence. Offline PTY checks cover billing-notice
input readiness, observed dismissal, and a later notice for child work.
Child HTTP matching accepts Claude's single appended transport newline after the routing
checkpoint; additional text, whitespace, and Codex prompt changes remain rejected.
Offline CUJ regressions cover Codex delegated-turn completion and exact task-request matching;
notifications alone, Claude title requests, and parent continuations do not qualify.
Unrelated and pre-checkpoint request bodies are excluded before JSON decoding.
CUJ4 accepts both top-level tool definitions (Codex 0.154.0) and Responses Lite
`additional_tools` input items (0.162.1). Encrypted child messages match the routed
task name to the recipient. Codex 0.165.0 plaintext child messages match the exact
`NEW_TASK` envelope, including sender, recipient, and routed prompt. Both child formats
require tools and follow the routing checkpoint. User prompts still match exactly.
The original smart-routing CUJ runs four fresh sessions: routed and explicit model for both
Claude and Codex, with explicit-model bypass assertions enabled for both agents.
Per-agent tests cover six `SMART_ROUTER_CONFIG_VERSION` cases each; every case checks
first-prompt routing, orchestrator context in inference input, and a completed explicitly
requested routed subagent. A separate Claude-only test covers the status band and hint row. It does not establish
automatic orchestrator delegation. Routing-disabled coverage is deferred until a separately
preconfigured workspace is assigned.

`test_entry_points.py` also runs both installed console scripts (`ug` and `ucode`)
and checks their version output against the `unity-gateway` distribution metadata.
`test_cli.py::TestHelp` checks command grouping, global option order, and value labels.
The help formatter supports Typer's pre-0.29 and 0.29+ type-display APIs.
Fresh-install checks in `integration/test_installation.py` require both console scripts
to render help and report their version with the resolved dependencies.
`test_startup_imports.py` guards the bare `--version` / `-V` fast path and deferred
command-specific imports in fresh interpreters. Component tests cover metadata lookup,
version suffixes, fallback, and unchanged dispatch for other arguments; they do not
claim a live agent launch or end-to-end startup timing. An isolated interpreter
without site packages also proves that intact metadata can produce version output
while `--help` fails on a missing CLI startup dependency.
`TestUpgrade` in `test_cli.py` covers both command names before, during, and after
the distribution rename with mocked installer calls, including `--help` verification
of the full CLI import path and failure recovery guidance.
`test_subprocess_cross_os.py` covers Windows npm shim resolution, native and Node targets,
literal argument preservation, and the shared `subprocess_cross_os.run` / `subprocess_cross_os.popen`
entry points, including UTF-8 text decoding, explicit encoding/error overrides, and unchanged
binary output. `test_launcher.py` covers terminal handoff and exit status.
Its standalone process contract calls the real `launcher.exec_or_spawn`
between real standard Python runtimes. Linux collects console controls only; Windows
also requires its installed `pythonw.exe` GUI runtime, failing honestly if missing.
A direct explicit-pipe runtime control validates the fixture before a handoff failure
is attributed to the launcher.
Fixed binary input must reach EOF, stdout/stderr must match exact bytes in separate
and merged modes, and exit codes 0/7 must propagate. Separate cases close all three
standard descriptors and require a no-I/O child to preserve status. Mixed cases
close each nonempty proper subset of descriptors and require every remaining
channel and exit status to survive; narrow OS-boundary cases require non-`EBADF`
descriptor-query failures to propagate before launch. Process groups
or owned Windows jobs bound cleanup; functional reruns are disabled. Receipts/assertions
retain only synthetic byte counts, hashes, match/status flags and launcher source hash,
without raw output or environment/argument values. Run 52842044610 established four
Windows GUI handoff failures while direct console/GUI, console handoff and all-closed
controls passed. Windows handoff now explicitly forwards validated raw descriptors;
missing members use `DEVNULL` when another descriptor exists, and all-closed launches
retain omitted stdio. Default restricted handle inheritance stays enabled. Existing
binary/merged/status/closed assertions remain unchanged; mock call expectations add
only the intended stdio arguments. Windows run 52853083645 at `6f58519f` passed
all 54 launcher cases, including the real GUI runtime and mixed descriptors.
That run also passed Desktop's unchanged setup-restart gate. These results do not
establish task-aware routing or complete native command acceptance.
Ruff rejects direct subprocess launches outside `os_compatibility/subprocess_cross_os.py` and tests.
`test_system_cross_os.py` covers the administrator check on Windows and elsewhere and the
Program Files lookup.
Claude's native resolver tests remain in
`test_agent_claude.py`; installation failures are covered in `test_agents_init.py`.
These are component checks, not live Windows coverage for every agent.

`TestEnsureHooksModulesGate` in `test_agent_claude.py` checks that an enabled Claude
feature cache avoids the config write lock, including while another writer holds it.
Updates re-read after acquiring the real lock, preserve concurrent changes, and remove
stale top-level flags. Dry-run, invalid/unreadable files, modes, write failures, and
concurrent MCP writers retain coverage. These are local component checks; the controlled
lock-contention benchmark in `scripts/benchmark_claude_hooks_gate.py` does not measure
live agent startup or the production frequency of lock contention.

`TestEnsureDatabricksCliVersion` in `test_databricks.py`
checks that repeated launch preflights reuse a successful CLI version probe, higher
minimums recheck insufficient cached versions, and an installer invalidates discovery.
The installer result is checked before another version gate can refresh it, and the
unparseable-version case preserves the cold-failure probe count.
These component checks do not establish end-to-end launch latency.

Agent configuration tests also verify `ug` auth/MCP helper commands, including
quoted executable paths and replacement of legacy `ucode` routing/web-search helpers.

`test_desktop_auth.py`, `test_desktop_auth_cli.py`, and `test_file_lock_cross_os.py`
cover Desktop token-only stdout, explicit workspace/profile arguments, interactive-only
browser recovery, bounded login/lock waits, cancellation, and lock contention.
Recovery regressions check token recheck before browser login, lock release after
success/failure, one shared deadline, and network/CLI failures at each recovery stage.
Long DNS diagnostics, including leading metadata warnings, remain network errors in
interactive and mid-session refresh contexts without starting browser login. Credential
values containing network markers remain redacted and do not change auth classification.
macOS CLI discovery regressions in `test_databricks.py::TestDatabricksCliResolution`
cover Homebrew and user-local installs with a Dock-style PATH.
They preserve existing PATH selection and keep fallback searches macOS-only.
`test_desktop_auth.py` also checks token fetch through the resolved user-local CLI.
These component checks control filesystem/version or auth subprocess boundaries;
they do not establish native Dock launch or live sign-in coverage.
Proxy bridge coverage checks that OAuth U2M discovery retains an authentication action
alongside normal tools, without opening a browser. It covers per-request metadata lookup,
recovery on the next operation after a failed lookup, PAT/non-U2M exclusion, pagination,
upstream name collisions, and result/transport metadata preservation. If upstream removes its authentication tool on a
fresh listing, local discovery and automatic recovery resume; pagination retains upstream
ownership within that listing. Discovery and unrelated replies continue during
interactive login. Metadata-helper cases return `False` for failed lookups and absent
connection kinds; later operations look up metadata again.
A stream scenario covers tool failure, explicit login, tool refresh, task retry, and later
reauthentication; explicit retry also works after cancellation. Discovery auth errors and
service-scoped login-URL challenges expose recovery after earlier success. The authentication
tool explicitly reports known sign-in requirements; successful discovery or login clears that
message while leaving recovery available. Gmail/Calendar
tool-error and login-elicitation regressions check automatic sign-in and one request replay,
cancel/persistent-error pass-through, PAT/non-U2M exclusions, and nonblocking discovery.
Direct URL-matcher tests reject other services/hosts and malformed URLs; representative
bridge cases verify pass-through for both error forms. Success results and policy or mixed
elicitations retain their responses. Generated guidance distinguishes authentication from
retrying data tools.
A refresh that still requires authentication returns a failed auth result. These
checks replace external login and do not prove native Cowork recovery.
Invalid token output must not appear in helper errors or stdout/stderr.
Shared CLI discovery selects the newest absolute binary for cached tokens and every
recovery subprocess; a missing CLI fails before token fetch or browser login.
Missing-option checks exercise plain and ANSI-colored stderr and require parser exit
code 2 with empty stdout. These component tests replace external authentication;
they do not establish native Desktop GUI or browser-login coverage.

`test_claude_desktop.py` exercises real temporary profile, shared metadata,
and previous-selection files. Coverage includes the fixed reserved UUID, complete
replacement without ownership records (including malformed profiles), repeat configure,
workspace/profile switches, deleted-profile recovery, labels, and preservation of
unrelated profiles and metadata. Revert deletes the reserved profile even after edits
or without selection state. Selection tests restore a still-existing previous profile
or preserve a later unrelated selection without leaving a dangling appliedId.

Injected failures at every profile, metadata, and selection-state write boundary verify
exact-byte rollback, including malformed pre-existing UG profiles. Concurrency checks
reject changed snapshots. Desktop-only lock-timeout tests preserve files and close
unacquired handles. Paths use temporary homes across simulated macOS, Windows, and Linux,
including relocated/default Windows Local AppData, missing apps, invalid paths, creation
failures, and parent-metadata preservation.

Rendering tests cover the exact profile fields (manual import enabled, no `_comment`),
complete model IDs, order/duplicates, literal helper arguments, copied headers, and
per-model `behavesAs` mapped from the resolved model list. Omitted optional fields
are removed on replacement. Shared managed-header parsing retains its pre-Desktop behavior;
the extra header-validation tests were removed with that out-of-scope parser change.
The default-model warning assertion was removed because that limitation is documented
instead of returned as a runtime warning.
Obsolete baseline restoration, edit preservation, ownership/migration, and workspace
canonicalization tests are replaced by reserved-file replacement/deletion coverage.
Reconfigure tests remove the legacy `_comment` field while preserving unrelated profiles,
metadata, and previous-selection state, and verify subsequent configure is a no-op.
Existing CLI URL normalization is unchanged. Native Desktop activation,
GUI/helper/browser behavior, project and chat import, and inference remain untested
by these component checks; they do not establish native Windows or Linux support.
The system.ai and subscription-relay Desktop journeys run on Linux and Windows.
Both verify profile configuration,
credential-helper execution, live Messages inference, native profile MCP calls, preservation,
and revert. Inference requires HTTP 200 and nonempty assistant text; MCP calls use web_search
to find Databricks' official website without SQL compute. See
[integration coverage](integration/README.md) for prerequisites and evidence.
CUJ1/CUJ2 compare complete Desktop profile/metadata JSON for system.ai models and non-relay
Anthropic MPS. CUJ1 includes hosted GPT routes with numeric Desktop aliases while Claude Code
keeps its existing IDs. The hosted lifecycle checks the complete mixed inventory;
component cases cover raw and aliased non-Claude hosted IDs in discovery/static lists.
CUJ3's existing picker journey checks Desktop exposes its scoped
`claude_haiku` and `claude_sonnet` routes, retains GPT/Kimi aliases, and preserves unrelated
profiles. `test_ug_configure_claude_desktop_custom_model` configures an existing custom service
without `claude-` in its ID and completes both ordinary and streamed Messages inference
using its generated Desktop credential helper, URL, headers, and the numeric Desktop ID when aliases are advertised (raw fallback otherwise).
Its Desktop label must be the full custom service entity name without a gateway alias prefix.
It selects the custom location through the interactive picker, reconfigures without a source
flag, checks inference again, and reverts. Component tests reproduce interactive selection and
saved-location reconfigure through both single-agent and selected-agent setup, checking the
actual Desktop profile and routing header. Select the live journey with `--parent-schema` and
`--claude-parent-model` pointing to an existing service in an explicitly selected workspace
without a managed CodingAgentConfig; model-source overrides do not bypass admin policy.
These cases do not launch Desktop, execute connector skills, or exercise browser login/renewal.
The [native integration plan](../docs/claude-desktop-integration-testing.md) defines the
separate interactive macOS and Windows coverage needed for those claims.

`test_desktop_setup.py` exercises configure, refresh, deleted-profile recovery,
successful setup without the default-model warning, recoverable setup failures that still warn,
dry-run, and revert with native path resolution under temporary homes on simulated macOS,
Windows, and Linux, without replacing the path resolver. The helper
executable uses an absolute host-native path containing spaces. Missing Windows/Linux
app data fails before external authentication or model discovery, and revert without
a UG profile leaves existing settings untouched. These remain component checks.
They also assert `Unity Gateway - <CLI profile name>` labels, label refresh without
changing the UUID, and configure/revert warnings on profile-lock timeout without
changing profile or selection-state files. An existing reserved UUID without records
is replaced on configure and deleted on revert. Workspace changes reuse the same file.
Subscription-relay component coverage configures the combined credential helper on all
three platforms. Helper tests cover macOS Keychain, Linux and Windows credential files,
`CLAUDE_CONFIG_DIR`, custom macOS Keychain entries, finite required expiry timestamps, silent
refresh before interactive login, shared login budgets, malformed environment tokens, and
credential separation. These component checks do not establish native Desktop invocation
of the helper or inference.
CLI revert clears workspace state even when Desktop cleanup fails. A lock-failure
regression invokes the Typer CLI and checks exit code 1, one warning, and a failed
Desktop summary while profile and previous-selection files survive. Retry returns
exit code 0, deletes the UG profile, and restores the previous selection without
workspace state; a repeated revert also returns 0.
This Desktop failure scenario uses isolated OS-managed paths for unrelated agent warnings.

`test_cowork_hooks.py` covers SessionStart guidance naming every connector without reporting
unanswered or timed-out probes, a timestamped sign-in line for connectors whose probe returns a
sign-in error, sign-in error recognition (`-32006`, `-32042`, HTTP 401, nested exception
groups) versus other errors, and skipping probes when the token cannot be minted.
UserPromptSubmit cases cover doing nothing after a short gap (measured from Claude's last
reply, so an already-recorded prompt does not count), probing and flagging stale disconnect
notices and sign-in needs after an idle gap, keeping that guidance without a token, and doing
nothing without a readable transcript or previous reply. Other events are ignored and CLI
stdout holds only the hook JSON. Probes and token minting are faked; native Cowork hook
execution remains unverified.

`test_code_plugin.py` covers the Code-scoped UG connector plugin with real
files and controlled native CLI boundaries: original registration names, Claude-only
filtering, Code-only discovery/authentication instructions, no duplicate MCP servers or
downloaded skills, no Cowork hooks or version metadata,
refresh after workspace changes and last-connector removal, scoped cleanup,
repeat cleanup, saved-root cleanup even after source deletion, config-root changes that
retain the old registration and saved root on installation failure, successful retry,
retained source after a failed removal, dry-run behavior, and
Code setup succeeding when Cowork setup fails. Native Desktop GUI discovery and
live connector calls remain unverified.
The packaged Code/Cowork Markdown templates remain covered through generated-plugin
tests and Cowork's frozen prompt fixture.

`test_cli.py` and `test_desktop_configure_cli.py` cover Code eligibility for MCP-only
Claude setup, merged server inputs for both plugins, and Code refresh after successful MCP
reconciliation despite skill-download failures in both single-agent and managed configure.
MCP failures preserve both plugins. Skill failures preserve the Cowork plugin while still
updating native Desktop connectors after model setup. Reconfigure regressions use real
profile writers to verify connector replacement/removal and unchanged plugin files after
a failed download in both flows. Authentication, model discovery, downloads, and native CLI
boundaries are controlled; these are component checks, not native Desktop or live connector coverage.

CUJ6 compares parsed Claude user settings across repeated configure calls. Its
preservation check requires the exact UG Code plugin and marketplace entries
alongside every seeded user setting; unexpected additions or changes still fail.

The component fixture keeps both Desktop profiles and Cowork account discovery in its temporary directory.
`test_cowork_plugin.py` covers active Cowork-root discovery, ambiguous-profile refusal,
generated marketplace/plugin manifests and native profile MCP registrations, the generated connector skill naming Claude-only
MCP servers with discovery and retry-later guidance, bounded descriptions and full connector lists for
both Code and Cowork, and one sign-in recovery attempt for access/IP
denials with a stop on persistent denial, the generated `SessionStart` hook command,
current-workspace managed-skill selection,
Claude-only MCP filtering, absolute proxy executables, saved PAT mode, custom-OAuth refusal,
install/update selection, idempotent cleanup, and saved-root removal. Alias checks cover
short service-first names, unchanged proxy routing, custom-name preservation,
order-independent collisions, and repeated replacement of old keys. Manifest checks require
the `ug` name and display name in both manifests. Legacy-registration checks cover
replacement after successful install/update, preservation on install failure, scoped
cleanup, and unrelated-plugin preservation. CLI component tests
cover managed setup after successful skill/MCP reconciliation, preservation after transient
reconciliation failures, and cleanup for unmanaged or non-Claude configurations. These tests
mock the Claude plugin CLI and do not establish native Desktop policy, account-feature,
late MCP connection, tool discovery, or inference behavior. A frozen fixture verifies that
Cowork's skill text, including its description, uses discovery without startup sleeps and asks the user
to retry shortly if tools remain unavailable, with either the default scope or explicit
`code=False`. Generated-skill assertions also require the startup-readiness caveat, retry
guidance, and no login based solely on a visible authentication tool. These prompt checks
do not establish model compliance with that fallback.

`test_desktop_marketplace.py` covers ordinary default/`--user` configuration writing
only the user source, no elevation, preservation of the registered legacy root source,
one registration when switching an earlier root source to user scope, explicit cache
refresh, content versions (including asset-only skill updates), downloaded workspace
skills/assets, previous-account cleanup,
malformed marketplace metadata (including missing or nonstring directory paths),
equivalent path aliases, source-switch failure recovery
for both current and legacy-only plugin identities, preserved nonlocal registrations,
and retained user source/state after refresh failures. Legacy uninstall errors and timeouts
warn while preserving the updated plugin and native connectors; retry removes the legacy
registration and preserves unrelated plugins. Explicit global skips ordinary
Cowork setup. First-time ordinary configure skips an absent Cowork sessions directory.
Overlapping installer/state checks and duplicate simulated-OS cases are consolidated;
user installation, persisted account state and registered-source preservation remain covered.
Unreferenced root-path sentinels and an ineffective temporary-directory alias test were
removed; content updates and empty-payload cache refresh now share one lifecycle test.
Equivalent registered-directory aliases remain covered separately.
Dry-run preservation covers both fresh and already-configured installations.
`test_desktop_bundle.py` covers macOS publication through on-demand elevation, target/source validation,
whole-bundle updates/removal, failed-replacement recovery, and linked/special-file rejection.
It exercises the packaged POSIX shell with temporary path, ownership and OS adapters;
Windows MDM is unsupported.
Temporary filesystem destinations are real; external Claude registry/cache operations
and platform privilege boundaries are simulated. These checks do not establish native
Desktop sync, Windows ACLs, fresh-user MDM provisioning, or connector runtime.
A native Linux spot check with Claude CLI 2.1.317 and an isolated home confirmed
`marketplace add --cowork` preserves a repeated same-path registration and updates
it for a different directory with the same marketplace name. The fixture follows
that behavior. A null directory path was rejected by native registry validation;
ignoring it during UG inspection does not establish automatic registry repair.
This check does not establish native install/update failure recovery or Desktop GUI behavior.
`test_desktop_configure_cli.py` also checks explicit-global selection versus default and
`--user`, reset after the command, and skipping user Desktop profile, Cowork, and Code-tab plugin writers. MDM cases also
cover skipping non-macOS platforms and surfacing provisioning prerequisite failures.

`test_desktop_mdm.py` covers macOS guards, provisioning before a Cowork account
exists, string-encoded inference/MCP/tool-search policy, shared command bindings without
administrator credentials, and a required organization plugin containing skill assets,
connector guidance, warming hooks, and matching version metadata. MCP definitions appear
only in the plist; no per-user native plugin commands or refresh job are used.
Update/removal checks cover changed skill versions, removed connectors/assets, untouched
user registrations (including malformed records), foreign-policy preservation, failed
discovery/download before publication, and retry after partial publication failure.
Plain revert covers user plus MDM cleanup, MDM-only installations, continued cleanup after
sudo denial, state retention and successful retry, and no prompt without an MDM deployment.
Scope flags are rejected. Foreign policy is preserved without blocking UG cleanup.
Packaged file writes check executable helpers, readable policy, and binary-plist updates/removal.
The root bundle tests exercise the packaged shell worker with temporary target/ownership
adapters, including binary/executable assets, linked/special-file rejection, missing manifests,
and failed-replacement recovery. Workspace APIs and machine ownership are simulated.
Runtime checks retain isolated Python import probing, shared virtualenv paths, early
Databricks/Claude CLI trust validation within MDM, and provisioning-credential scrubbing. Global
Desktop skips unsupported PAT/custom OAuth and shared-host selections with warnings,
while CLI configuration continues.
Claude profile refresh tests retain five validated local preference fields across repeated
same-workspace default and `--user` configure routes: egress hosts (including an empty deny-all
list), allowed folders, disabled tools, browser domains, and proxy preferences. Workspace URL or
selector changes clear the network preferences while preserving folder and disabled-tool choices.
Unknown, malformed, legacy, and stale workspace-bound fields are dropped while connection/model/auth
values refresh. Malformed values are skipped with a warning so configure can continue. A repeated
`ug configure --global
--mdm` CLI test verifies the Desktop machine policy refreshes its workspace, models, headers,
and MCP list while the user's platform-specific `configLibrary` profile remains byte-for-byte
unchanged.
Existing auth/MCP/tracing command behavior is unchanged. Global configure authentication
routing matches Claude and Codex for external bearers, bearer commands, and the normal
login path. MDM calls the common token helper and preserves its errors. These checks
substitute authentication boundaries; they do not validate live service-principal credentials.
LaunchAgent scheduling, cached-marketplace synchronization, and account-cleanup tests were
replaced with organization-plugin publication and user-file preservation checks because
those MDM mechanisms were removed. Ordinary user-plugin/cache coverage remains.
These checks do not establish native macOS organization-plugin loading, fresh-user login,
GUI tool/skill invocation, managed-plist precedence, or update delivery after restart.
Follow `docs/claude-desktop-mdm.md` for migration and the native rollout checklist.

`test_desktop_scope.py` exercises the configure CLI with real Desktop writers in temporary
directories: no flag and `--user` write only the user source, and explicit
`--global` publishes MDM without changing the user's profile, source or registration. It also
checks an existing MDM deployment stays byte-for-byte unchanged under default/user configure,
provisioning before account creation, warnings on Desktop failures, dry run, command-local
scope, and skipping Desktop on platforms without MDM support.
Public Desktop CLI scope cases check that Desktop-only prerequisite/authentication failures
warn and leave CLI configuration successful.
Command-local scope checks also run as a standard user. Failure checks cover runtime validation and publication after valid
authentication, without creating a user profile, source, or registration.
CLI-agent setup and external services
are isolated; this is component coverage, not native macOS or live connector coverage.
Omitted-agent cases cover managed and interactive selection: Codex-only configuration
works without Desktop privileges, while selecting Claude still completes CLI setup if
MDM prerequisites fail. An explicit `--global --mcp` case rejects user-level
MCP registration before any Desktop publication, following the shared global contract.
`test_cli.py::TestConfigureMcpFlag` retains coverage for ordinary MCP-only configure;
`TestConfigureScopeFlags` covers rejection of user-level requests under `--global`.

`connector_behavior/test_connector_skill.py` is an explicitly selected live-model suite.
It checks that Claude uses an available Slack tool despite a stale disconnect notice, discovers
deferred tools without login, and asks the user to retry when tools remain unavailable. These
scenarios run with both the description alone and a skill loaded before the break. Fixed-wait
scenarios now require discovery or a retry-later response, with no sleeps or startup polling.
A persistent authentication tool must not trigger login by itself; a separate scenario requires
one login after discovery explicitly reports a sign-in need. Successful tasks require actual
tool calls and an answer containing a random value returned only by the synthetic Slack tool.
An idle-resume case shows only the skill description plus the `UserPromptSubmit` hook note and
requires discovery and a Slack call instead of trusting the disconnect notice. Code cases start with cached
Gmail tools and require successful authentication before service calls, through either
native HTTP CLI login or a proxy's exposed authentication tool. Cancellation must finish
without calling Gmail; login and service calls in the same model response are rejected.
Model requests are not retried. Connector tools and CLI results are synthetic to isolate
skill compliance from credentials; these are not native Desktop OAuth, Gmail, Cowork,
proxy reconnect, or sleep/resume tests.

The suite is excluded from default collection. Run it with an explicitly chosen workspace,
profile, and exact Claude model-service name; missing inputs fail rather than skip:

```bash
PYTHONPATH=src uv run pytest --confcutdir=tests/connector_behavior tests/connector_behavior \
  --workspace https://<workspace> --profile <profile> --model <catalog.schema.claude-model> -v
```

`test_cowork_skills.py` checks current-workspace managed and user-downloaded skill copies,
project/other-workspace/user-authored exclusions, and add/update/remove CLI flows using
names, schemas, and the picker. It checks generated bundle contents and stale-file cleanup
while preserving managed skills; project-local skills stay excluded during plugin refreshes.
Skill APIs and the native plugin CLI are substituted; native Cowork skill invocation
remains unverified.

CUJ1 requires both GPT discovery aliases in its complete static Desktop profile. CUJ3's
complete profile assertion includes its existing metadata/reader MCP registrations.
The custom-service lifecycle exercises `--model-location` reaching Desktop for selected
agents; component checks cover both single-agent and selected-agent configure paths.

Model-source component tests cover numeric aliases only for non-Claude `system.ai.*` models
outside provider catalogs, across static allowlists, schema discovery and simulated macOS,
Windows and Linux. Static custom services retain advertised workspace/schema legacy aliases,
with the original raw-ID fallback; discovery and provider IDs retain their existing behavior.
Repeated configure covers both advertised and absent aliases, duplicates and literal brackets.
Both MDM policy writers retain that custom-service selection alongside encoded hosted GPT
entries. Provider labels, duplicate-label fallback and context metadata remain unchanged.
Claude names and existing context hints remain recognizable.
The shared GPT rule adds an outer `[1m]` before hosted-model encoding, excluding GPT-OSS.
Hinted hosted GPT entries set `prefer1m: true`; Claude and explicit `[200k]` hints retain their
settings. Frozen wire vectors check hosted canonical/legacy/numeric normalization and
custom/provider preservation in the independent native-runner helper too.
Tests preserve static selection, ordering, duplicates, labels, input lists and disabled live
discovery. The decoder and existing workspace alias flag are prerequisites for newly encoded
hosted models. Shared decoder tests reject malformed byte groups, invalid UTF-8, control
bytes, whitespace, other namespaces, and unknown outer hints. Literal hosted Unicode
vectors check the UTF-8 contract; existing Claude hash aliases remain unchanged.
These checks do not establish native inference, native context-window recognition,
or prove which model backs a service.
`test_cowork_session_evidence.py` uses UG's own routing record as selection evidence:
`requested_model` must match `selected_model`, and the native receipt must resolve to that
selection. Component regressions reject mismatched or missing UG requests and retain
completed-reply, assignment and receipt checks.
It also checks orchestrator delivery through redacted parent `hook_additional_context` records
shaped like Cowork's: routing on fails without the active context on a parent
`UserPromptSubmit` (disabled, sidechain or `SessionStart` copies don't count), routing off fails
with it, and a same-task off follow-up fails unless its newest prompt context is the disabled
text. These are offline checks; the GUI lanes need `/integration-test <sha>` to run them live.
All explicit tasks, routing parents and routed children use one expected-model response keyword
check with case/digit-version equivalence and token boundaries. Longer matching IDs from the
configured inventory prevent confusing base and Flash variants. Component cases cover dated and
provider-prefixed Claude names, GLM/Kimi, cross-family/fallback rejection, both platform profile
layouts and missing/unreadable inventory. There are no model-specific constants or branches.
Synthetic records cannot prove completed inference; no deployment suffix is enumerated or removed.
Native runner model lookups still encode hosted names through the independent evidence helper
and retain provider targets unchanged. Additional macOS file-task legs select hosted GPT and
OSS numeric aliases and require correlated inference and file-read evidence.

Model-label component tests cover catalog display names in `labelOverride`, unchanged
decoded model identity and order/duplicates, and readable fallback labels for missing/empty names
or display names that echo the routing ID.
Cases include Anthropic release IDs, Bedrock regional/global IDs, Mantle-style IDs,
and Databricks/UC names. Distinct IDs with colliding labels show full IDs, including
collisions between catalog and fallback labels. Databricks-hosted `system.ai` Claude
IDs and External Models targets naming a Claude model — Anthropic native, dated and
regional Bedrock, Vertex `@`-dated, and legacy `databricks-` spellings — get `behavesAs`
with their Claude model ID, including gateway-alias spellings and rows whose colliding
labels show full IDs; custom model services and targets that don't name a Claude model
get none. Machine-wide MDM policies carry the same field. Static managed lists retain their model
selection and get fallback labels even when discovery fails. Repeat configure refreshes
catalog labels or restores fallback labels. Source lists/maps remain unchanged.
These checks use temporary files on simulated platforms, not the native model picker.

Workspace-backed assertions also read the generated Desktop profile in the existing
Databricks Hosted, Anthropic, Bedrock, Foundry, and custom Foundry configure/TUI journeys.
They check literal expected labels and unchanged routing IDs/provider headers; expected
labels do not call the application's formatter. The dedicated CUJ1/CUJ2 workspace checks
compare complete hosted/Anthropic profiles, with CUJ2 requiring `Claude Haiku 4.5` for its
dated target. The Desktop lifecycle journey checks that hosted label across reconfigure.
These are installed-CLI/profile checks; they do not launch the native Desktop model picker.

Desktop OTEL component tests cover native trace settings gated by `claude_otel_tracing`
for static and discovered models on simulated macOS, Windows, and Linux. They verify
the collector base URL, protobuf protocol, refreshing `.sh`/`.cmd` headers helpers
without persisted tokens, literal argument quoting, repeated native helper execution
with rotated bearer overrides, Unicode and trailing-backslash arguments, and
JSON-only stdout/failure output. Windows wrappers select UTF-8 before the command.
Lifecycle checks cover repeat configure, workspace changes, disable/re-enable, rollback of helper bytes
and permissions at each write boundary, and revert preserving unrelated telemetry.
Revert also cleans up the helper and selection state after the Desktop library or
application-data root is removed, without recreating either directory; failed cleanup
restores helper bytes, permissions, and selection state for a later retry.
Byte-writer checks cover explicit permissions independent of contents, unchanged
JSON formatting, helper execute-permission repair, and failed atomic replacement
without leftover temporary files.
These checks do not prove native export, token refresh in open sessions, or ingestion.

`TestChildStdoutLaunch` in `test_cli.py` checks Claude `-p`/`--print` and Codex `exec`
(plain and `--json`) and `app-server` status/error output on stderr, argument forwarding with
and without ug's `--`, and an unchanged stdout descriptor. Detection checks exact tokens before
the agent's `--`, including `e` and tokens after unknown or variadic options, without parsing
Codex's options. An option value or prompt token equal to `exec`, `e`, or `app-server` also
routes UG diagnostics to stderr; arguments and native agent stdout remain unchanged.
Launches without a matching token retain stdout for status messages.
`TestBootstrapStdout` in `test_agents_init.py` substitutes local Python processes
for Databricks and agent installers/upgraders, asserting real stdout/stderr routing
on success and failure, preserved version-output capture, and clean native handoff.
These are component checks, not live installer, Isaac, or inference coverage.
The live Claude/Codex headless prompt-argument and stdin journeys also require raw stdout to
parse as JSON/JSONL without stripping UG messages; those assertions still require a live run.

Codex browser-login component tests cover invalid refresh tokens, token-only stdout,
network errors, and reuse of a concurrent sign-in within the timeout. Codex config
tests cover the helper flag; real browser consent and desktop behavior are not covered.

Claude catalog selection with a custom OAuth CLI profile needs a live Isaac check,
including default discovery, model locations, and providers when the ordinary profile
has expired. The automated suite does not cover this combination.

`test_mcp_web_search.py` and `test_agent_claude.py` cover custom OAuth search
registration, stale registration repair, SDK cache reuse/refresh, CLI profile
selection, and errors without browser consent through the MCP handler. These
component checks replace external auth/network boundaries; they do not establish
live search, parent/child discovery, or classifier permission behavior.

`TestRegisterWebSearchMcp` also checks that an absent user entry skips removal,
a stale generated entry is removed before replacement, and removal errors still
allow registration. These component tests replace the Claude MCP helpers.

`test_databricks.py` also covers process-local CLI token memoization, expiry
margins on both wall and monotonic clocks (including suspend and clock rollback),
short-lived failure entries only for confirmed invalid/missing credentials,
forced refresh, and login invalidation. Unknown CLI failures, network errors,
and malformed token responses retry on the next call without a stale-profile hint.
Concurrent callers share a per-profile fetch, and an in-flight result cannot
restore a memo invalidated by login.
Fake CLI subprocesses check that re-auth runs only when a successful help probe
advertises `--no-browser`. Search component tests verify token reuse and transient
timeout retries.
`test_mcp_connection_login.py` controls only browser, HTTP, and clock boundaries. It checks
service-name encoding, workspace-ID resolution, the selected profile user's credential,
pending/FAILED/404 states, transient errors, denial, malformed responses, wrong-account
timeout, manual URL fallback, and workspace-token failures. Success requires an ACTIVE
credential; success, denial, and timeout preserve the workspace profile and token memo.
These replace obsolete resource-flag support, CLI resource-login, and token-invalidation
cases because connector browser sign-in no longer runs CLI login or replaces its session.
`test_mcp_proxy.py` checks async post-login retries and recovery when a service returns
the MCP authentication-required error. HTTP 401 regressions cover no browser on
initialization/discovery/background requests, and connector login only for actual tool calls.
Async HTTP-client checks replace the upstream network and verify unchanged tool-call bodies
across retries. The combined browser-flow case verifies connector readiness polling,
profile/token preservation, and replay without refreshing workspace credentials.
PAT and non-401 errors retain their behavior.
These checks do not establish live login or launch-time savings.

`TestConfigureSharedStateOverlapsProbeAndListing` in `test_cli.py` uses a loopback HTTP
server and the real pooled client for three paths: a skip-discovery Claude launch with
server-side search off overlaps its web-search listing with the probe and returns the selected
model; ordinary discovery overlaps the calls and reuses both process caches on a second configure;
and a skip-discovery Codex-only launch sends only the probe.
`test_skip_model_discovery_overlaps_web_search_listing_with_probe` also asserts the bearer
token, JSON Accept header, and a single listing GET on the wire. A fake of `_http_get_json`
holds the listing open while a failed probe abandons a skip-discovery launch. A separate
exception injection checks that a listing error propagates without saving state.
The pooled-client helpers and fixture live in `conftest.py` and are shared by `test_cli.py`
and `test_databricks.py`.
The empty-UC-listing fallback to legacy Codex endpoints remains covered by
`TestConfigureSharedStateSkipDiscovery::test_fetches_web_search_model_without_replacing_agent_models`.
The skip-preflight tests also reject starting a background worker. These are component
checks, not live gateway timing, agent launch, or launch-time savings evidence.

`TestConfigureSharedStateCachedGatewayVerification` in `test_cli.py` serves the gateway probe and
model-services listing from a loopback HTTP server, so requests use the real HTTP client and
the saved state file. A cold launch probes and records verification; a warm launch within 7 days
by the same ug version, profile and auth mode that skips model discovery sends no request, for
Claude and Codex. Full discovery, explicit configure, a missing, malformed, expired or
future-dated record, a changed ug version, profile or auth mode, changed custom OAuth settings
(reordered scopes excepted), a workspace switch on another host or workspace ID, and a missing
saved web-search model when that lookup is needed still probe. PAT and external-bearer launches
always probe live and never write the record. Empty, inconclusive and not-enabled (HTTP 404) probes
clear the same workspace's record on disk. `TestWarmClaudeLaunchGatewayVerification` runs
`ug claude` through the CLI and asserts a server-side-search launch with managed defaults and no
saved search model probes once without listing; after clearing process caches, the next launch
reuses saved verification and sends no request. A relayed launch retains the search-model lookup
and saves the selected model to state. Model-services requests use loopback HTTP; agent
configuration and launch are faked at the CLI boundary. These cases do not exercise policy changes
during startup or fallback discovery after restart. Unchanged native-deny selection is covered by
`TestServerSideWebSearchOptIn` in `test_agent_claude.py`, including
`test_unchangeable_deny_keeps_gpt_search_and_warns` and
`test_project_settings_deny_keeps_gpt_search_and_warns` for normal and routed launches.
Full Claude model discovery saves UG's selected web-search model, refreshing a stale value. Empty
listings, listings without GPT models, and failed listings preserve it. Loopback component tests
verify the saved model enables a subsequent warm launch without workspace discovery requests.
`TestExplicitConfigureGatewayVerification`
asserts `ug configure` probes despite a fresh record. Authentication, managed-config and budget
fetches, and most agent configuration and launch behavior are faked at the CLI boundary. These are
component checks and do not establish live launch-time savings.
`TestExternalCodexConfigCatalog` checks external catalog eligibility, preserves rows whose
visibility is omitted, rejects hidden-only catalogs, and verifies cold/stale saved model state is
replaced through the CLI's loopback model-list request. It also checks late managed-policy
fallback uses one final configuration pass and that the per-launch catalog reaches routing without
rewriting its source. Agent handoff is captured; native Codex behavior is not exercised.

`test_mcp_web_search_concurrency.py` drives the real stdio dispatcher with controlled
HTTP and authentication boundaries. It covers concurrent results and catalog requests,
the four-worker limit, active and queued cancellation, isolated worker errors, and
draining pending searches on EOF. Input failure and interruption cancel queued work.
These component checks make no live gateway requests.

`test_claude_search_provider.py` covers external-provider setup and launch using
real temporary config files and local helper JSON-RPC subprocesses. It checks
legacy ownership, copied marked helpers, custom/disabled entry preservation, config conflicts, caller
arguments, routing/direct/relayed paths, and concurrent standalone/custom helper
catalogs. It also checks that an empty search-model catalog preserves registration
ownership for later external handoff or standalone refresh. These are component
checks, not a live Isaac or gateway journey.

`test_claude_search_discovery.py` covers fresh Claude-only and provider-mode setup through model
discovery, saved state, and search registration, with both UC and legacy model
catalogs. `TestConfigureSharedStateSkipDiscovery` in `test_cli.py` checks provider mode
prefers UC model-service IDs, replaces a saved legacy search model, and falls back to
serving endpoints when UC returns no GPT models or fails, preserving existing agent models.
The discovery matrix verifies UC Luna, UC Mini, then the discovered default across both setup
paths, and one legacy fallback case per setup path, without reordering the agent's catalog.
The discovery tests also check refreshing a saved search model and preservation of an
existing Isaac server when no GPT model is available. These component tests mock
external discovery and the Claude CLI; they do not establish live search coverage.
`TestResolveWebSearchModel` in `test_agent_claude.py` checks malformed saved model entries,
including blank/non-string names, whitespace normalization, and an entirely invalid list.

`test_metrics.py` covers interactive prompt labels on nested configuration/dependency timings
and startup handoff/finish, non-interactive input, terminal sudo with and without a password,
and unmarked nonterminal, root, and dry-run sudo paths. `test_interactive_picker.py` drives the
real Questionary checkbox with space/Enter input and checks startup/configuration wait labels,
nonterminal input, and unmarked construction/skipped questions. `test_metrics_commands.py` checks
that `finish()` records one `ug_configure_duration_ms` for `configure` (none for other commands)
with login/wait labels, and that a failing `ug configure` run through the entry point still
records it. `TestGlobalCli::test_published_config_records_configure_duration` in
`test_published_agent_config.py` checks that a successful published `ug configure --global` run
through the entry point records exactly one sample. These component checks do not verify live
telemetry uploads.

`test_agent_claude.py`, `test_agent_codex.py`, and `test_managed_files.py` cover headless repair of
conflicting managed settings, compatible/absent no-ops, policy and backup preservation, denied
authorization, and one-shot `sudo -n` with disconnected stdin. These are component regressions with
privileged writes replaced by temporary-file operations, not automated Isaac, real sudo-policy, or
live telemetry-export coverage.

`TestCodexManagedConfig` in `test_agent_codex.py` covers Codex's machine-wide model catalog: a
static list writes `/etc/codex/ug-model-catalog.json` and names it in the managed file; dropping the
list or adding a provider or UC location removes both; a failed catalog write leaves the managed
file unchanged; revert keeps the catalog while the managed file still names it; and a launch with
no terminal rewrites a changed or dropped list but leaves a metadata-only change alone. The real
backup/revert flow also covers a second user dropping or replacing the list, restoring the original
catalog before its TOML reference, catalog rollback after TOML write/verification failure, failed
rollback diagnostics, failed-revert retry, and preservation of later catalog edits. Privileged
writes are replaced by temporary-file operations, so real sudo and Codex reading the catalog are not
covered here.

`test_configure_managed_writes.py` covers a headless `ug configure` writing Claude's managed
`apiKeyHelper`, `ANTHROPIC_BASE_URL`, and custom headers (new and existing file) and installing the
header mod, a headless launch still leaving the file alone, a denied write failing configure with
root/sudo/`--user` guidance, the write policy on each OS, root running privileged commands without
sudo, and `ug configure`/`ug revert` requesting explicit writes. `test_agent_codex.py` covers the
same write and failure for Codex. The CUJ `Session.configure` helper runs headless and so now
writes machine-wide settings with the runner's passwordless sudo, which the `cuj` teardown reverts.
No automated test runs a real root configure.

Managed smart defaults are covered by `test_managed_config.py`, `test_cli.py`,
`test_managed_setup.py`, `test_databricks.py`, and `test_managed_budget.py`: parsing the
`smart_defaults` wire field, reading older `spend_tiers` caches, skipping recommendations
without tier rules, applying recommendations when tiers exist, and serializing the current
API field. These are unit/component checks; live request-count coverage is not included.

`test_usage.py`, `test_budget.py`, and `test_cli.py` cover budget usage without an
opt-in, including the five highest usage percentages, stable ties, missing percentages
ordered last, and the full listing with `--all`.
They check workspace authentication, unavailable usage, and lookup errors without
reporting failures as absent budgets.
Presentation checks cover short budget IDs, spacing, usage colors, over-limit values,
output without colors, and the hint when more limits exist.
These are unit/component tests; CUJ5 checks live `ug usage --all` output against budget
figures before and after the command.

Dashboard-link component coverage in `test_usage.py`, `test_databricks.py`, and
`test_workspace_selection.py` checks the authenticated dashboard GET, workspace selector
headers, the optional footer after limits or empty/unavailable-budget messages, literal
URL rendering, and omission for absent URLs or failed lookups. One representative
failure reason covers the optional lookup; existing budget tests cover `--all` separately.
An explicit missing-URL case checks that no footer or extra blank line is printed.
Presentation checks use a real Rich Console at 40 columns with explicit modern-terminal,
legacy-Windows, and redirected modes. Modern terminals emit the hyperlink target; legacy
Windows output keeps the full styled URL without OSC 8 links. Checks also cover the bold
label and link indicator, trailing blank line, URL color, and intact long URLs. These
checks do not establish native Windows console behavior or live dashboard navigation.

`test_codex_prompt.py`, `test_cli.py::TestCodexInteractiveInitialPrompts` and
`test_codex_smart_routing_v2.py` cover native initial prompts, forwarded leading flags,
Isaac-style config prefixes, literal command/option prompts, native command exclusions,
opt-outs, attached model pins, config/profile precedence and retained interposer launch.
The single-word prompt test reads help from a temporary executable and checks that
new commands and aliases stay out of the prompt path.
The first-launch CLI test installs that executable during bootstrap and checks both
a prompt and a command added by the installed version.
Image tests distinguish split lists of files from an attached file followed by a prompt.
`test_codex_metadata.py` checks current initial/follow-up instructions, per-turn state and
native off with feedback required. `--no-daemon` uses a fresh engine while literal values
remain unchanged; incompatible native-only prompt options warn before unrouted fallback.
Bare attached-model and config-model cases preserve interactive launch eligibility and the
orchestrator's exported root model. Demo guards reject actual native exec commands even
after UG's forwarding separator, while preserving a second native literal separator.
See the integration index for HTTP assertions.

`test_codex_smart_routing_v2.py` checks that the remote Codex TUI receives the
gateway provider on Windows, injects a default model only when no native model argument
is supplied, and preserves split, equals and short model options on both platforms. Routing
hooks stay with the app-server. This is component coverage, not a live Windows
sign-in or TUI test.
`test_cli.py` covers forwarded model arguments under explicit enable/disable, managed
defaults and routing presets for Claude and Codex, including pinned-root bypass of
first-prompt routing and Isaac's config-prefixed Codex launches. Native `resume`
and `fork` stay eligible for routing and honor an explicit opt-out.
The model-forwarding cases fix Codex's reported version at 0.165.0 so managed routing
does not depend on an agent installed on the test runner.
`test_smart_router.py` also runs each agent's orchestrator hook in a fresh Python
process and requires enabled workflow context, covering hook-startup import cycles.
It also runs the generated hook commands from a project whose `types/` package would
shadow the standard library, so every orchestrator hook must launch with `python -P`.
It also runs the Claude mod's `/smart-router` and root-record Python commands from a project whose
`types/` package would shadow the standard library, failing without `python -P`.
It does the same for Cursor's gateway auth helper and the Cowork hook command, and
`test_claude_search_provider.py` for the managed web-search MCP server Claude spawns in the project.
Reviewer-outage component tests preserve the spawn while pricing is unavailable, including
pending/failed refreshes, and decline the same fallback once root pricing is known.
`test_codex_config.py` distinguishes native option values and session arguments
from positional prompts and utility subcommands. The cloud launcher and the
routing classifier share the list of options that take values.
`test_cli.py` checks that model and profile defaults on an app-server keep
first-prompt routing for its clients while the same options pin a TUI launch.
`test_codex_smart_routing_v2.py` checks that resumed, forked and model-pinned
sessions skip the startup model and Auto picker. Directory and permission options
retain the complete interposer. `test_codex_launch.py` covers supported thread
request inputs, configured roots, read-only policy, approval precedence and native
trust choices. `--no-daemon` uses UG's fresh owned app-server; the flag is removed
only from its remote TUI. `test_codex_metadata.py` checks native off with feedback
required, latest-user-instruction capture, per-turn metadata and validation-warning
lifecycle across the adapted entry points. Native `--worktree` preparation has no
faithful remote equivalent: `test_cli.py` requires an explicit warning and an
unrouted native launch with its arguments preserved. Split image options consume
multiple paths. Attached image values leave the next command or prompt intact.
New chats in the same workspace retain added directories. Subsequent resumes and
forks keep their own workspace roots and permission choices.
Help/version flags and both remote-attachment spellings bypass routing, including
when forwarded after UG's `--`; option-only suffixes are not mistaken for prompts.
The launch-policy matrix uses one native model spelling per tool; shared parser,
classifier and routed-launch tests retain the split, equals and short-form checks.

`test_codex_exec_smart_routing.py` covers native exec/e/resume/fork classification,
real Typer passthrough contexts, image-option arity, preset restoration and explicit opt-out, native
handoff without a TUI or stdin reads, managed versus launch-only hooks, recipe and
default-model metadata, retained resume settings, first-prompt/Auto/legacy fallback,
and non-interactive version fallback. CLI coverage checks managed and explicit
fallbacks preserve stdin, JSONL stdout and native exit status while warning on stderr.

`integration/test_ug_codex_v2_routing.py` checks native v2 through code mode on Codex 0.171.0 or newer.
Its pre-existing user-owned catalog disables code mode; the production launcher enables it
in a session copy while preserving the original catalog. This exposes plaintext assignments:
the exact multiline assignment reaches the real hook, router, and native
child; the child completes on the routed model while the parent stays pinned.
The saved-model and `--model VALUE` variants cover native TUI launch;
the explicit variant also uses `--no-daemon` and an additional directory, checks
effective writable roots and validates root request metadata on the real HTTP path.
The managed variant covers `--model=VALUE` with an offered model, only in the managed CI lane.
Launcher tests retain split, equals, and short option syntax coverage.
The audit's SHA-256 digest and character count identify that exact assignment without
persisting its text. The request recorder correlates each routing request with its
HTTP response and selected model; native hook and child assertions compare the full text.
The production launcher supplies the native configuration, and user settings and
the Databricks provider are preserved. `test_agent_codex.py` covers the routing
minimum version separately from ordinary launches.
`test_codex_smart_routing_v2.py` checks the native v2 overrides take precedence over
conflicting saved values in both launch paths, with saved files unchanged,
and the shared upgrade flow. Explicitly routed Codex 0.170 cannot reach execution when the upgrade is
declined, fails, or leaves the version below the routing minimum. Unrecognized
versions stop before an upgrade prompt or updater, including automatic-update mode;
successful and automatic upgrades of known old versions allow routing.
The managed-launch cases in `test_cli.py` exercise Codex 0.156, 0.164, 0.170, and
0.171.0-alpha.12 through the real version gate. Declining, failed/manual or automatic
updates, EOF followed by update failure, and an update that leaves the version old
all warn and launch unrouted with routing environment controls disabled. Upgrading
to stable 0.171.0 allows routing. `--disable-smart-routing` allows an ordinary launch
without invoking the updater. Every case checks launch-scoped environment restoration.
`test_codex_routing.py` checks that long Unicode assignments reach the router and hook
unchanged while audits contain their hash and length, and bound each reason to 1,000
characters. Shared-writer coverage keeps Claude's full task and reason fields intact.

Claude picker composition is checked directly through the catalog and renderer functions in
`test_agent_claude.py`; focused CLI cases cover source selection and launch precedence.
Ownership regressions there and in `test_managed_model_lifecycle.py` keep UG's discovered
picker refreshable across three launch cycles while preserving unrecorded or edited admin
pickers. These are component checks, not repeated live `/model` validation.
Explicit Claude/GPT `--model` regressions in `test_cli.py` exercise the real launcher
without a managed catalog and preserve family defaults; these are component checks.
Managed UC schema regressions in `test_cli.py` retain non-default catalog models with an overall
default, a family default, or both, while preserving startup selection and family mappings.
`TestBuildClaudeArgv` also checks that caller permission denies survive ug's technical
native-search deny in direct, relayed, and routing settings composition. Inline/file
inputs, repeated settings, and empty launch overrides retain restrictions and leave
source files unchanged. `test_claude_launch_settings.py` drives normal and relayed
launches with oversized Windows settings, preserving merged values and literal
prompt arguments while keeping the settings file alive until the child exits.
Success, nonzero exit, interruption, and spawn failures clean up temporary files;
relayed failures also stop the proxy. Separate launches use separate files, and
short Windows commands and POSIX keep their existing argv. Real Python children
read the file for large catalogs and commands containing non-BMP characters.
Windows command limits and child lifecycle are otherwise simulated; the native
Bedrock integration journey still supplies live Windows/Claude coverage.
These are actual argv/configuration assertions, not native classifier acceptance
coverage.
<a id="claude-gateway-catalog-coverage"></a>
`test_databricks.py` checks bounded Anthropic catalog requests with `limit=1000`, including
scoped routing headers, model display metadata, skipped malformed entries, and rejection of an
incomplete catalog after 100 pages.
`TestGatewayModelsCache` in `test_agent_claude.py` checks atomic replacement, a preserved cache
with a warning and launch on fetch failure, blocked launch on cache write failure, relayed port
reconciliation, custom OAuth with unrelated saved metadata, and discovery
that routing enables before setup or an unrouted setup-error fallback, for direct and relayed
launches. Cache refresh follows proxy setup and precedes the native relayed fast path as well.
`test_cli.py` isolates the launch catalog HTTP boundary while exercising native model arguments.
`test_claude_gateway_catalog_reuse.py` exercises CLI launches against a loopback gateway for
unmanaged, managed MPS and managed UC-location catalogs. It checks one models GET and the full
cached model dictionaries when requests match, live fallback with the changed headers, credentials
or workspace selector on the wire, pagination after a truncated first page, and missing or failed
speculation.
The picker request retains its original headers. For the models endpoint, reuse excludes the
coding-agent-mode header from request identity comparison; it does not remove it from requests.
Other header mismatches still trigger a live refresh. The tests check HTTP and refresh metric
counts and `cache_hit` labels for reuse and fallback, including 401/200 recovery. A real loopback
response changes ambient headers to verify the catalog keeps the sent request's identity;
another check verifies credential, workspace, provider and Accept precedence on the wire.
The shared decorated fetch measures both reuse and live refresh. A real loopback
request between discovery and launch verifies an unrelated HTTP call cannot replace the catalog
identity, whose digest contains no raw authorization header. The
complete catalog travels in launch options, and a CLI lifecycle case verifies it never enters state
writes during or after a normal handoff.
`test_claude_smart_routing_v2.py::TestV2Launch::test_relayed_setup_fallback_reuses_listener_and_releases_port`
checks real relay port reassignment and state persistence without the transient catalog. These are
component tests with stubbed authentication and agent handoff, not live startup latency or
inference measurements.
The gateway fetch uses its own Claude catalog refresh duration metric. `test_databricks.py` also
verifies that Windows CLI install and upgrade use WinGet and report an actionable error when WinGet is unavailable. Windows
PATH refresh regressions prime a cached missing CLI, then verify that existing WinGet aliases
and persisted user PATH entries are discovered without reinstalling, including repeated bootstrap.
These are component checks, not a live Windows launch. Subprocess regression checks force a
cp1252 default at the dependency seam, then verify UTF-8 text decoding and unchanged binary
output. `test_codex_catalog.py` covers the same forced-locale failure at Codex catalog validation.
The managed-default and discovery integration journeys below check the generated settings
and real picker.

Agent-picker regression coverage in `test_ui.py` and `test_cli.py` drives actual
keyboard selection: nothing is selected by default, selecting Codex installs only
Codex, and submitting an empty selection installs nothing. Rendering checks cover
the selected and empty checkboxes. These are local component checks, not live gateway tests.

`test_claude_smart_routing_v2.py` checks plugin-qualified names, exact model
definitions, and temporary plugin loading in both routing modes. The GLM-to-Haiku
notice regression verifies that both hook messages name the routed agent with
orchestration on and off. It mocks the router response, not native Claude rendering.
Existing launch tests cover caller argument preservation and file removal after exit. These checks
do not cover plugin-write/process-start failures, native plugin refresh, or daemon behavior.

`test_claude_smart_routing_v2.py` checks that the decision log retains the exact candidate
models and router name sent in the request. `test_codex_routing.py` checks that
Codex decisions carry the same request metadata. These use mocked HTTP responses.

`test_claude_pty_replay.py` drives `run_claude_pty` against fake TUIs. One models Claude Code
2.1.295 and later, which keep a hook-blocked prompt in the input box: `/model` must run as a
command, and the replay must arrive unchanged after a switch, a switch timeout, or a missing
quiet window. Another models Claude Code 2.1.325, which reads 64 or more bytes that arrive
together as a paste: clearing a long held prompt and typing `/model` must still run as keys,
also when that fake stops reading partway through the clear. A held prompt that is exactly one
`<pasted_content>` marker pair is replayed as its body, since Claude Code wraps the replay paste
again; any other prompt is replayed unchanged. Socket component checks cover ownership before
and during first-prompt routing, disabled holds, unreadable records, invalid Unicode, release after
failed record or socket cleanup, and continued routing when hold-record writes fail. A failed first
attempt releases the prompt and does not route later prompts. Portable ownership tests cover
platforms without AF_UNIX.
These are component checks; live first-prompt routing on a pinned Claude Code version is not
executed here.

Codex version tests cover one longer probe after an inconclusive cached result. Supported
versions can pass that probe; old, unparseable, or repeatedly timed-out versions still fail
the smart-routing gate. Plain launches retain their existing version rules.

<a id="routing-off-feedback-coverage"></a>

Collection controls and exemptions are defined in the
[routing-off feedback rules](../README.md#routing-off-feedback).
Claude and Codex native off use the shared `fixtures/routing_off_observation.json`
contract. Component checks cover prompt-free handoff, frozen routing context,
prepare/commit correlation, and confirmation while preparation is pending or
failing. Disabled collection and a normalized truthy opt-out are checked through
the routing paths.

`test_smart_router.py` covers session controls and the unchanged CLI reason,
Omni and prompt-skip rules, plus competing process writes and structured native-off
results under quiet/narrow output, including structured errors for invalid controls.
A busy lock asks the user to retry without requesting approval or changing the controls.
Shared-writer checks require one confirmed transition across competing processes;
older writers that do not take the shared lock are not covered.
Unchanged controls and already-off sessions need only read access, including sessions
that store only the routing-off flags. A real change still requires write permission.
An already-off state with different ancillary overrides must not count as a new routing transition.

`test_smart_router_feedback.py` covers native command authorization on new turns
(`turn/start`) and during active turns (`turn/steer`). A steer must be acknowledged
for the expected turn before it completes. Rejected, mismatched and late replies
leave routing on and do not start feedback capture. A text-only refusal followed by
a selected-skill retry and re-enable checks the session controls and the menu guidance
given to the model; it does not run a TUI or a model. Tests also cover session binding,
removal of inherited Claude session identity, duplicate off commands, and failed or
concurrent control writes. Permission and runtime write errors cannot confirm capture.
Missing collectors leave off successful with a debug diagnostic, and manual Isaac
feedback guidance appears only when feedback is enabled.
Manual model selection retains its form, empty-task selector and delivery handling,
including upload-start failure and a failed control write after upload starts.
Direct collector/router cases preserve disclosure, empty/cancelled answers and the
trimmed Unicode length boundary; a missing prior task still produces its analysis notice.

`test_codex_metadata.py` covers the interposer's forwarding and ownership checks,
interrupts, manual-picker cancellation and stale replies, and overlapping manual
deliveries. The selector journey checks cancellation cleanup without upload or delivery
monitoring. A separate picker journey covers successful and unconfirmed delivery and
monitor failure while checking model and effort preservation.
Caller-owned tools remain untouched. These are component checks with
controlled transcript inspection and upload boundaries.

`native_claude/mod_tests/register.test.ts` covers saved controls, resumed sessions,
manual feedback, collection gates and confirmed routing transitions. It checks
duplicate suppression, Omni's already-collected marker, actionable control errors
and frozen routing context. Missing launcher bindings prevent preparation and can be
restored for a later off. Failed results and rejected control-process promises check the configured deadline,
preservation of every routing key, fresh capture IDs on retry, and failure after re-enabling.
Failed feedback target inspection leaves the form closed and never displays stderr;
an unsupported `--inspect-target` names the fixed cause and suggests `isaac update`.
Failed inspection in the Auto path keeps routing enabled and reports the fixed cause
without opening the form.
`native_claude/mod_tests/feedback-target.test.ts` and `auto-validation.test.ts`
cover these feedback behaviors:

- Task selection: failed forms and environment preparation retain the original
  target for an empty retry, including empty and resumed sessions. Failed history
  inspection can retry without caching an empty target. A prompt observed during
  initial inspection does not replace the inspected task or its preview. New text, a different
  manual-model choice and a completed or cancelled report let the next report
  select its own task.
- Form lifecycle: Cancel, Escape and session changes end the report and upload
  nothing, including a submission still preparing; delayed history, environment
  or placement work cannot revive it or overwrite a newer report, and a report
  superseded by another one ends without a failure message. Cases: `manual cancel/escape
  during preparation prevents upload...`, `Cancel during feedback preparation abandons
  the Auto-off request and its upload`, `a session change during Auto feedback
  preparation says the report ended`, `a target lookup finishing after session end...`,
  `a late form closes after its replacement finishes by ...` and `manual replacement
  (...) ends superseded Auto preparation without a failure toast`.
- Auto controls: retrying the same model choice or empty `/isaac-feedback` retains
  its task, including chained failures. Reselecting Auto abandons unplaced forms and
  turn-off reports while preserving placed manual reports through `/auto`,
  `/model auto` and native Auto reselection. Manual feedback requests no routing change.
  Auto reselection also preserves direct-text manual feedback during target lookup.
  Explicit Cancel during feedback preparation abandons the routing-off request and its upload.
  Refused Auto placement keeps retry guidance; a failed control write preserves
  routing and the selected Auto model while feedback finishes.
- Form content: earlier-task notices update after later prompts. Preview collection
  stops after a 2,000-code-unit input prefix and displays at most 120 Unicode code
  points without splitting astral characters. Text blocks retain separators and
  control characters are normalized. Malformed text blocks are ignored while the
  prompt is forwarded and valid text remains in the preview. Other feedback sends
  its category and text and ends the pending report.

The native component runner executes the production mod with controlled UI
placement and Isaac-process boundaries. Host closure, rejected promises and Auto
post-command continuations use `support/registered-handlers.ts`; internal closes
carry a simulated plugin origin. These checks make no model calls and do not
establish native host dispatch, terminal clipping or live delivery; native
acceptance follows steps 2-7 of the [manual feedback checks](integration/README.md).
`native_claude/test_mod.py` runs the pinned Claude binary with the real Python
control writer for a direct launch and an Omni launch with a prompt exemption.
It preserves each test's relative path and copies `mod_tests/support/` to the temporary runner's `tests/support`.
Import support relative to the test file: `./support/` from a top-level test and
`../support/` from a test nested one directory deeper.
Under quiet/narrow output, off must update persisted and live routing without
changing the parent session's feedback settings.

These checks make no model calls and do not establish live delivery or deployed
analysis. Receiving-side fixture coverage belongs to Isaac's feedback pipeline.
Released-client acceptance needs an approved session: open the resulting feedback
ID and verify the native trace, surrounding context and analysis eligibility.
Exercise permission denials, failed switches, repeated events, re-enable/off and
capture failures; routing must complete without waiting for upload. Live Omni
deduplication and manual-picker submission remain coverage gaps.

`test_integration_evidence.py` checks that the Codex approval driver accepts only the
exact local command. Other commands or environments are rejected, and an incomplete
dialog cannot borrow the confirmation footer from a previous dialog.
Windows cases cover the ConPTY replacement selection marker and both the `-not`
and `IsNullOrWhiteSpace` checks of the two session environment variables. Extra
commands, substitutions, other variables, and different conditions remain rejected.

`test_orchestrator_acceptance.py` runs the Claude orchestrator hooks on helper-completion payloads and
checks the delivered output: edit evidence from a finished helper reaches the root once, ahead of
the standing context and inside Claude's 10,000-character cap (evidence that cannot share the cap
is delivered alone and none is dropped), is bounded for large transcripts, ignores other sessions
and child-agent hooks, and is cleaned up at session end. The tests also check that Codex records
and receives no receipts, disabled orchestration records and delivers none, and hook sync preserves
user hooks when orchestration is disabled.

`test_skills.py` checks agent-specific instruction installation, bundle updates,
and matching prompt/compaction hook content for Claude and Codex. It also checks the
installed Codex discovery instruction requires both coverage and validation, and covers
shared `SKILL.md` bundles. These are component checks, not live agent execution.

`test_smart_routing_config.py` checks unset, disabled, enabled, and conflicting routing,
orchestration and display flags against the supported presets for both agents. It uses the named
version constants but independently hardcodes each preset's settings and asserts exact
`resolve_environment` and `apply_config` settings, true-unset omission, unrelated-key and
input preservation, valid-selector consumption, and environment restoration.
Absent/unknown selectors are no-ops, and the `subagent_orch_v2` selector expands to the V1 flag set
for both agents; CLI checks cover auth, revert, and launch dispatch.
These component checks do not establish live agent, hook, or gateway behavior.
The routed-effort revisions of `subagent_orch_v0_router_policies_v1` and
`first_prompt_and_subagent_orch_v0` are checked against their base versions for both
agents, including inherited effort values, selector precedence, and restoration.
Three additional component cases compare the legacy flags with `subagent_only_v1`,
`subagent_orch_v1`, and `first_prompt_and_subagent_no_orch_v0`, including first-prompt,
subagent-routing activation, orchestration, and preservation of the chosen router name.
`first_prompt_and_subagent_orch_v0` joins the shared presets, the grid, the legacy
equivalence and describe cases; a first-prompt orchestration case checks its mapping for
both agents and that `first_prompt_and_subagent_orch_v0_claude_only` gives Claude the same
flags. The `_claude_only` version also joins the Claude-only Codex opt-out, describe and
enabled-version cases. In `test_claude_smart_routing_v2.py`, a hook case holds then re-sends
one prompt under the `_claude_only` version and checks that the orchestrator hook returns the
same workflow both times. These are component checks; no ug test yet runs the pair in a live
Claude TUI or Codex session.
`test_enabled_version_routes` checks which agents the version chosen by
`--enable-smart-routing` or workspace smart routing routes, and
`test_warns_once_and_launches_unrouted_when_version_leaves_codex_unrouted` in `test_cli.py`
checks the one-line Codex warning (its flag wording, and its workspace wording for the
managed default), that those launches
skip the routed launch path (no Smart Router skills or hooks) and the hook-review note, and that
Claude, routing versions, `--disable-smart-routing`, plain launches, and native subcommands do
not warn. The live Codex managed-default journey also requires the workspace warning text.
Claude smart routing supports Model Provider Services by default; Codex provider launches
remain unsupported. `test_cli.py` checks Claude's default provider routing and that a saved
Claude provider fetches its provider-scoped catalog for a routed launch. These tests mock
dispatch; they do not verify catalog delivery to the router or a live routed provider launch.

The toggle integration journeys retain the legacy routing-only and orchestration cases and
add the three subagent-only `SMART_ROUTER_CONFIG_VERSION` presets. They require only
`smart-router` for routing-only cases, and both bundled skills when orchestration is enabled;
Claude checks local mod confirmations and the inference payload's `smart_router_recipe_name`;
Codex checks saved session controls and native tool-result confirmations after each toggle.
If Codex requests permission to read the controls, the driver approves only the exact
public toggle command through the native dialog, leaving the sandbox intact.
Both explicitly request their children,
including while routing is off.
Claude's toggle variants run in the scheduled **advisory** workflow (`integration-advisory.yml`,
every six hours on `main`): their first-attempt pass rates on main were 88% (Linux)
and 86% (Windows) between 2026-11-30 and 2026-12-03. The Integration workflow
deselects the `advisory` marker centrally (every `-m` expression that does not name
the marker gains `and not advisory`). Direct routing hooks, CUJ4, and routing
component tests remain required. See [the advisory marker, evidence, and restoration
criteria](integration/README.md#advisory-tests).
The managed-fixture banner journeys separately cover the selector unset (managed default) and
`first_prompt_and_subagent_no_orch_v0` for real first-prompt tasks.
Preset parameterization augments only routing hooks, skill toggles, and first-prompt routing;
their original legacy-env or managed-default cases remain. Explicit-model selection, command
forwarding, app-server initialization, and catalog fallback retain their original legacy flags
and on/off coverage; preset-specific behavior there is not covered.
`test_integration_evidence.py` checks native tool-result extraction for both agents,
including collapsed-output records, and excludes user echoes and assistant claims.

Dedicated regression coverage is missing for root-only Smart Router Orchestrator activation,
compaction, retained skills in ineligible sessions,
role-contract preservation, and isolation from legacy preference files. The native
v2 journey covers a pre-existing observer hook alongside UG's hook and normal TUI
trust. Other hook combinations and automatic delegation remain uncovered.

The portable Windows routing test checks native executable forwarding, generated
hooks/plugins, caller arguments, and cleanup without Unix imports. It does not
establish live Windows hook execution or interactive routing.

Pi's token-command tests in `test_agent_pi.py` exercise Windows executable paths
through POSIX parsing, including spaces, apostrophes, profile names, and PAT mode.
They do not launch Pi or Git Bash on Windows.

Shared native transcript parsing is checked by `test_integration_agent_helpers.py` and
`test_integration_evidence.py`. These component checks protect existing journey evidence;
they do not establish live agent coverage.

## CUJ coverage matrix

These are **implemented assertions**, not a claim that every version passes.
Consult the run's JUnit report and artifacts for results. Each function states
its **Scenario** and **Expected** outcome and shows its configure and launch
commands. Fixtures supply fresh environments and credentials, never configured ug.
Integration tests live directly in `integration/`; shared mechanics live in `utils/`.

Generic Codex and Copilot GPT file tasks use `system.ai.gpt-6-luna`; their OpenAI,
Azure OpenAI, custom Azure and Foundry provider journeys default to `gpt-6-luna`.
Managed tracing and Codex lifecycle fixtures use the hosted model too. Dedicated CUJ1 and
CUJ6 Codex Luna selections also use `system.ai.gpt-6-luna`; CUJ2's OpenAI MPS uses
`gpt-6-luna`. Their separately provisioned workspace configs and CUJ2 MPS must match
the test expectations; tests never update those fixtures.

Dedicated-workspace CUJs live in `e2e_cuj/` and use the shared `cuj` fixture plus
integration utilities; only CUJ-specific evidence correlation stays in a test file.

| Test | User action | Expected evidence |
| --- | --- | --- |
| `test_sources_{claude,codex}_discovers_mixed_models_and_uses_custom_default` in CUJ9 | Configure mixed model sources, inspect native discovery, and complete a TUI task on the custom default | Exact Claude/Codex picker inventories without an Auto row under the managed default, Codex model/list, native completed answers and paired exact-model HTTP 200 responses; Claude's per-prompt `routes:select` for the task is answered and the custom default still serves it |
| `test_sources_copilot_discovers_mixed_models_and_uses_service_default` in CUJ9 | Configure mixed model sources, inspect the live registry, and complete a TUI task on the hosted GPT default | Exact active registry IDs and wire providers, a native completed answer, paired exact-model HTTP 200 inference, and registry removal on exit |
| `test_sources_{claude,codex,copilot}_inference_on_each_source_model` in CUJ9 | Run an explicit headless file task on every expanded source model | Each provider deep link, custom service, schema wildcard and provider wildcard contribution serves a hidden-value task; Codex and Copilot never route |
| `test_sources_{claude,codex}_smart_router_usage` in CUJ9 | Run a TUI file task on each source with Smart Routing on, then open native Smart Router usage | Completed exact-model inference and native usage without an unavailable estimate |
| `test_sources_claude_routing_response_selects_an_expanded_source` in CUJ9 | Delegate a real TUI task with Claude-only managed smart routing | At least one routing request; every `routes:select` request names the task, offers Claude models from the expanded catalog, and has its own HTTP 200 response selecting one offered model. Native recovery may issue additional requests; the child and parent must complete their answers |
| `test_cuj_configuration`, `test_cuj_codex_inference`, `test_cuj_claude_inference`, `test_cuj_claude_mps_smart_routing_header` in `test_cuj2_mps_mcp.py` | Read the permanently preconfigured two-agent MPS/MCP config; run separate configure, Codex TUI, Claude TUI, and Claude smart-routing cases | Configuration verifies both native MPS APIs, generated settings, and sandbox inclusion with web_search excluded; inference cases record the MPS target header, model, paired HTTP 200, and completed greeting. The smart-routing case checks the managed MPS header on first-prompt and delegated-task router requests, their HTTP 200 responses, and completed native turns. The recorder matches the exact greeting prompt, excluding auxiliary session-title requests; offline tests cover both request orderings. Live sandbox execution is deferred because MAS cannot downscope the CI service principal. No workspace config CRUD is performed |
| `test_ug_configure_claude_databricks` | Configure Databricks Hosted; execute the generated auth helper; launch plain `ug claude`, read a file, and open `/model` | Generated helper invokes `ug` with clean token stdout; assistant returns an unpredictable file value; native discovery caches `system.ai` models and the picker shows a discovered model without an opt-in flag; normal exit; reopen with working keyboard input |
| `test_ug_configure_claude_anthropic_mps` | Select Anthropic MPS in the real configure picker; launch Claude | Saved provider in status; completed TUI file task on the pinned Haiku model; out-of-allowlist model rejected; normal exit |
| `test_ug_configure_claude_foundry_mps` | Select Foundry MPS in the real configure picker; launch Claude without an explicit model | Saved provider and Haiku/Sonnet deployment defaults; completed TUI file task on Sonnet; normal exit |
| `test_ug_claude_fresh_foundry_mps` | Launch fresh Claude with a Foundry provider and deployment name | Correct provider header; successful structured answer containing an unknown file value; no routing |
| `test_ug_configure_claude_custom_foundry_mps` | Select custom Foundry MPS through the configure picker, then launch plain Claude | Saved provider and Sonnet default; correct Claude provider header; completed TUI file task on Sonnet; normal exit; no routing |
| `test_ug_configure_codex_custom_azure_openai_mps` | Select custom Azure OpenAI MPS through the configure picker, then launch Codex without a provider override | Saved provider; completed TUI file task on the selected GPT deployment; normal exit; no routing |
| `test_ug_configure_claude_bedrock_mps` | Select the restricted Bedrock MPS in the real configure picker; launch Claude without an explicit model | Saved provider in status; Sonnet 4.6 is selected from the Sonnet + Haiku allow-list and completes a TUI file task; normal exit |
| `test_ug_configure_claude_bedrock_mantle_mps` | Select the Mantle MPS in the real configure picker; launch Claude on Opus 5.5 without a provider override | Saved provider and Claude provider header; completed TUI file task on the selected model; normal exit; no routing |
| `test_ug_codex_desktop_macos_skill_calls_mcp`, `test_ug_codex_desktop_windows_skill_calls_mcp` | Reuse the existing CI credential in an isolated CLI token profile, configure Codex with --use-pat, add web-search MCP, and invoke a local skill | Verified CLI identity before configure/add; hidden reference token on screen and in a completed managed-model desktop turn; successful native MCP receipts with the hidden query in that same turn. Uses the saved-token path with inherited bearer overrides removed; browser OAuth and token refresh are not covered |
| `test_ug_configure_codex_databricks` | Configure Databricks Hosted; execute the generated auth helper; open Codex TUI and read a file | Generated helper invokes `ug` with clean token stdout; completed assistant answer contains the file value; normal exit and reopen |
| `test_ug_configure_codex_openai_mps` | Select OpenAI MPS in the real configure picker; launch Codex | Saved provider in status; completed TUI file task; normal exit |
| `test_ug_configure_codex_bedrock_runtime_mps` | Select the Bedrock Runtime MPS in the real configure picker; launch Codex on its GPT-5.6 inference profile without a provider override | Saved provider in status; completed TUI file task on the selected model; normal exit; no routing |
| `test_ug_configure_codex_bedrock_mantle_mps` | Select the Bedrock Mantle MPS in the real configure picker; launch Codex on GPT-5.6 without a provider override | Saved provider in status; completed TUI file task on the selected model; normal exit; no routing |
| `test_ug_claude_custom_oauth_cli_boots`, `test_ug_codex_custom_oauth_cli_boots` | Launch with `ENABLE_CUSTOM_OAUTH_FROM_CLI=1`, `--workspace`, and `--client-id databricks-cli` | Real TUI reaches a usable prompt, accepts keyboard input, exits normally, and saves `client_id = databricks-cli` in its generated CLI profile; Claude also reads the OS-managed settings and requires a profile-only `apiKeyHelper` |
| `test_case_07_configured_claude_discovers_system_models` (CUJ7), `test_case_09_fresh_claude_discovers_system_models` (integration) | Launch configured/fresh Claude with no discovery flag or source override | Claude caches `system.ai` models (including recognized Anthropic gateway aliases), includes ug's discovered family defaults, and shows a discovered picker entry; case 07 lives in `e2e_cuj/test_cuj7_model_discovery.py` |
| `test_case_08_configured_codex_uses_default_models` (CUJ7), `test_case_10_fresh_codex_uses_default_models` (integration) | Launch configured/fresh Codex with no source override | ug discovers `system.ai` models but leaves model/reasoning preferences unset; app-server exposes native GPT entries without a generated scoped catalog; case 08 lives in `e2e_cuj/test_cuj7_model_discovery.py` |
| `test_case_11_*` | Launch configured and fresh Claude with an explicit provider and no managed config | The provider catalog replaces built-in picker rows; the cache contains exactly the provider model, and the picker shows both its row and Default resolving to it; fresh launch also writes the selected provider's routing header. Startup/picker assertion failures save cache state and a bounded, redacted native debug-log tail; offline checks cover capture and redaction, not live failure reproduction |
| `test_case_12_*` | Launch configured and fresh Codex with a provider | App-server models exactly match the independently fetched provider catalog, which must include the selected provider-task model |
| `test_case_13_*` | Launch configured and fresh Claude with a model location and no managed config | The explicit parent's catalog replaces built-in picker rows and appears in the real picker; Default resolves to the model in the scoped fixture catalog |
| `test_case_14_*` | Launch configured and fresh Codex with a model location | The app-server list exactly matches the independent API-compatible parent catalog, includes the dedicated Codex service, and contains no out-of-schema models |
| `test_ug_claude_headless_prompt_argument`, `test_ug_claude_headless_prompt_stdin`, `test_ug_claude_headless_prompt_after_separator` | Run Claude from a script using each prompt form | Structured final answer contains the file value; exit zero; no routing |
| `test_ug_claude_headless_allow_all_bedrock_provider` | Launch Claude through the Bedrock MPS with `allow_all_targets` and no declared targets, explicitly selecting `us.anthropic.claude-sonnet-4-6` | Structured final answer contains the file value; inference completes through Bedrock; no routing |
| `test_ug_codex_headless_prompt_argument`, `test_ug_codex_headless_prompt_stdin`, `test_ug_codex_headless_prompt_after_separator` | Run Codex from a script using each prompt form | Completed turn and final answer contain the file value; exit zero; no routing |
| `test_ug_copilot_headless_completes_file_task`, `test_ug_copilot_headless_gpt_responses_task` | Run Copilot CLI from a script (`-p ... --output-format json`) on a Claude model (Anthropic Messages) and a GPT model (Responses) | Completed turn whose assistant message contains the file value and was sent as the requested model; the session started on the matching registry provider; no file under the session home holds the Databricks credential; no session registry left (blocking CI lane) |
| `test_ug_copilot_one_setup_runs_claude_then_gpt_by_provider_ref` | One configure, then headless tasks on a Claude model older than its family's newest (only the full catalog registers it) and a GPT model chosen as `databricks-responses/<model>` | Each answer contains its file value and was sent as the requested model; sessions started on `databricks` and `databricks-responses` (blocking CI lane) |
| `test_ug_copilot_one_setup_runs_glm_kimi_and_deepseek_on_chat_completions` | One configure, then headless tasks on a GLM, a Kimi and a DeepSeek model named by catalog id | Each answer contains its file value and was sent as the requested model; every session started on `databricks-completions`; the saved catalog lists all three, DeepSeek coming from the model-services listing (blocking CI lane) |
| `test_ug_copilot_one_setup_runs_models_offered_by_their_listing` | One configure, headless tasks on a Grok, a Qwen and an Amazon Ergo model, then a `gpt-oss` launch | The saved catalog lists them all; each answer contains its file value and was sent as the requested model on `databricks-completions`; the `gpt-oss` launch exits 1 with the reason (blocking CI lane) |
| `test_ug_copilot_unknown_model_lists_available_models` | Interactive launch with a model the workspace doesn't have | Exit 1 before Copilot starts; stderr names the model and lists the available ones, without `claude-opus-4-1`; no session registry left (blocking CI lane) |
| `test_ug_copilot_tui_switches_from_claude_to_gpt_with_model_command` | TUI: answer folder trust, Claude task, `/model databricks-responses/<model>`, GPT task, `/exit` | The footer shows the Claude model's readable label; both answers sent as the Claude then GPT model; the switch notice names both models without `system.ai.`; the session records the switch; normal exit; no session registry left (blocking CI lane) |
| `test_ug_copilot_refreshes_a_revoked_token_mid_session`, `test_ug_copilot_reports_expired_sign_in` | Sign in through `DATABRICKS_BEARER_COMMAND` minting short-lived PATs; mid-task the agent revokes them (or also signs out) | Revoked: a token is minted after the revocation and the task completes without restarting Copilot. Signed out: output shows "Databricks sign-in expired" with `databricks auth login`; the failure is in `~/.ucode/logs/copilot-proxy.log`, not the terminal (blocking CI lane) |
| `test_ug_configure_copilot_repeat_and_revert` | Configure Copilot twice over a user-owned `~/.copilot/mcp-config.json`, run a GPT task, revert twice | Task completes; no file holds the bearer; revert removes `~/.copilot/ucode.env`, leaves the user file byte-identical and reports Not Configured. (blocking CI lane) |
| `test_ug_mcp_add_copilot_registers_server_in_copilot_config` | Over a developer-owned, disabled server in `~/.copilot/mcp-config.json`, configure Copilot, `ug mcp add --agents copilot --names system.ai.web_search`, run a headless task that calls the tool, then revert | `copilot mcp list --json` lists ug's server from the user config, enabled, next to the developer's still-disabled one; `ug mcp list --agents copilot` reports it enabled; Copilot's session events record a successful call loaded from the user config; revert leaves only the developer's server and no legacy `ucode-mcp-config.json` (blocking CI lane) |
| `test_ug_copilot_upgrade_scrubs_token_saved_by_older_ug` | Configure Copilot with ug v0.2.0 (pinned commit; saves the bearer in `~/.copilot/ucode.env`), then configure with this ug, run a GPT task, revert | v0.2.0 left the bearer; after this ug's configure no file holds it; task completes; revert leaves no token and no `ucode.env` (blocking CI lane) |
| `test_ug_configure_honors_managed_copilot_vscode_off` | Under the injected `copilot_vscode_off` managed config (Copilot entry with `vscode_integration.enabled: false`), `ug configure`, then `ug status` | Configure succeeds and says the workspace turns off GitHub Copilot in VS Code instead of looking for `code`; status shows `VS Code: off (workspace-managed)` |
| `test_ug_configure_copilot_vscode_installs_and_reverts_the_extension` | Beside a developer's own VS Code `settings.json`, `ug configure --agents copilot` twice, then `ug revert` | `code --list-extensions` lists ug's extension after each configure, one copy installed; its `ug-config.json` names the workspace, a sign-in command, and the Claude and GPT test models on the Anthropic Messages and Responses wires; no file holds the bearer; after revert VS Code no longer lists it and the settings file is byte-identical. Configuration only (blocking CI lane) |
| `test_vscode_copilot_chat_switches_from_claude_to_gpt_in_one_window` | Configure, then in the real VS Code window on a fresh profile: continue without signing in, close Welcome, trust the folder, turn on Copilot Chat ("Add Models..." in the model picker or ug's "Turn On Copilot Chat" notice), stay in the Copilot session the chat opens on, pick the Claude test model, ask Agent mode to read a file; then pick the GPT test model and read a second file | Visible clicks and keys only, nothing seeded; each answer contains its own file value; the Claude turn's requests hit `/ai-gateway/anthropic/v1/messages` and the GPT turn's `/ai-gateway/mlflow/v1/responses`, each for its picked model with ug's User-Agent naming the bundled Copilot Chat and a non-empty 200; the Copilot session's saved events record both turns on their Databricks models with a tool call, the value, no error; no file holds the bearer after the window closes (blocking CI lane on Linux; the Windows leg runs in the scheduled advisory workflow) |
| `test_vscode_copilot_chat_reads_a_file_on_a_provider_service_model` | `ug configure --agents copilot --provider` with the OpenAI MPS, then in the real window: first launch as above, pick the service's GPT model, read a file | The extension lists the service's model id; the answer contains the file value; every request hits `/ai-gateway/openai/v1/responses` with the provider service header, for that model, with a non-empty 200; the gateway's backend is not asserted (blocking CI lane on Linux; the Windows leg runs in the scheduled advisory workflow) |
| `test_vscode_copilot_chat_lists_the_new_models_after_reconfigure` | Claude turn, quit VS Code from the keyboard, `ug configure --agents copilot --provider` with the OpenAI MPS, reopen the same profile | After reconfigure the extension lists only the service's models; a turn on the service's model hits `/ai-gateway/openai/v1/responses` with the provider header and a non-empty 200; then the picker's search finds no workspace Claude model (blocking CI lane on Linux; the Windows leg runs in the scheduled advisory workflow) |
| `test_ug_opencode_headless_prompt_argument` | Run OpenCode from a script (`run --format json --auto`) with an argument prompt | Completed Read tool call; final text answer contains the file value; exit zero (blocking CI lane) |
| `test_ug_opencode_headless_gpt_model` | Configure OpenCode through a recording proxy, then run the same headless task with `ug opencode --model <GPT model>` from the configured `openai` bucket | Completed Read tool call and final answer as above; every request on `/ai-gateway/codex/v1/responses` gets a non-empty 200; at least one request for the chosen model carries a `function_call_output` input item; other models on that route only from the `openai` bucket; no request counts (blocking CI lane) |
| `test_ug_agents_self_managed_opencode_journey` | Under the injected `managed_workspace_default` config (enables Claude/Codex, not OpenCode): bare configure, `ug agents list`, refused OpenCode launch, `ug agents add opencode`, real headless task, `ug agents remove opencode` (marker `managed_fixture and opencode`, blocking CI lane) | OpenCode absent from the list and launch fails with "doesn't enable OpenCode" / `ug agents add opencode`; after add it is listed self-managed and the headless Read task returns the fixture value; after remove it is hidden and refused again |
| `test_ug_agents_admin_managed_guardrails` | `ug agents add` / `remove` on an agent the admin config enables | Add is a no-op noting the admin manages it; remove is rejected with nonzero exit |
| `test_ug_claude_headless_fresh_workspace`, `test_ug_codex_headless_fresh_workspace` | From fresh state, launch an agent with `--workspace` against a workspace with no managed config | Claude Haiku 4.5 and Codex GPT-5.4 Nano read an unpredictable file value through the gateway and return it in a structured completed answer; exit zero; no routing |
| `test_ug_codex_fresh_provider_launch` | From fresh state, launch Codex with `--workspace` and an existing provider | Real CLI reports the selected provider and exits successfully without routing or inference; Case 12 covers provider discovery |
| `test_ug_claude_headless_fresh_model_location` | From fresh state, launch Claude in the CUJ7 workspace with `--workspace`, `--model-location ug_e2e.models`, and `ug_e2e.models.claude_haiku` | Haiku reads an unpredictable file value through the selected model location and returns it in a structured completed answer; exit zero; no routing |
| `test_ug_codex_headless_fresh_model_location` | From fresh state, launch Codex in the CUJ7 workspace with `--workspace`, `--model-location ug_e2e.models`, and `ug_e2e.models.gpt_luna` | Luna reads an unpredictable file value through the selected model location and returns it in a structured completed answer; exit zero; no routing |
| `test_ug_claude_preserves_preexisting_managed_family_defaults` | Launch fresh Claude with pre-existing OS-managed family defaults and select the Sonnet family | Every default survives unchanged; the selected family completes a file task through the preconfigured Sonnet service |
| `test_ug_claude_exports_trace_to_configured_table`, `test_ug_codex_exports_trace_to_configured_table` | Configure tracing, complete a headless task carrying a unique trace marker, then wait for ingestion | The configured trace table contains an agent span with the same trace-safe marker and requested model |
| `test_ug_claude_headless_explicit_model_bypasses_routing` | Pass `--model VALUE` / `--model=VALUE` before and after ug's separator with smart routing enabled, without workspace policy | Real file task completes; JSON `modelUsage` reports the requested model with output tokens; no routing wrapper |
| `test_ug_claude_relayed_picker_and_smart_routing` | Configure the relay MPS plus GLM from a checked-in managed fixture, open `/model`, and delegate a hidden-file task | Both models appear in native picker rows; every real router request offers the mixed catalog and selects one of its models; parent and child return the hidden value; inference receives nonempty HTTP 200 responses with subscription-relay auth evidence; normal TUI exit |
| `test_ug_codex_headless_explicit_model_bypasses_routing` | Pass `--model VALUE` / `--model=VALUE` / `-m VALUE` before ug's separator and within Codex `exec`, with smart routing enabled | Real file task completes; completed-turn model matches the selection; no routing wrapper |
| `test_ug_claude_preserves_caller_settings_and_hook` | Pass a settings path containing spaces | Real SessionStart hook executes; caller file unchanged; file task completes |
| `test_ug_claude_reports_unsupported_short_model_option` | Pass Claude's unsupported `-m` | Actual agent error and exit status preserved |
| `test_ug_claude_auth_help`, `test_ug_claude_mcp_help` | Request subcommand help with legacy smart routing off/on | Real agent help; no routing wrapper |
| `test_ug_codex_app_help`, `test_ug_codex_app_server_help`, `test_ug_codex_exec_help`, `test_ug_codex_mcp_help` | Request subcommand help with legacy smart routing off/on (app-server's routing-on case runs in the Codex smart routing lane) | Real agent help; no routing wrapper |
| `test_ug_codex_app_reports_unknown_argument` | Pass an invalid option directly to `ug codex app` with legacy smart routing off/on | Real Codex parser error and status preserved |
| `test_ug_codex_app_server_client_initializes` | Connect a stdio client, direct/`--` separator, with legacy smart routing off/on (routing-on runs in the Codex smart routing lane) | Actual JSON-RPC initialize response; no non-JSON stdout; `hooks/list` shows ug's subagent routing hook with routing on and not with routing off; no routing wrapper |
| `test_ug_codex_app_server_runs_unrouted_below_routing_floor` | Connect a stdio client with legacy smart routing on, on the baseline lane's Codex below the smart routing floor | Actual JSON-RPC initialize response; no upgrade prompt; stderr warns the app-server runs without smart routing; no routing wrapper |
| `test_smart_routing_claude_route_subagent_hook`, `test_smart_routing_codex_route_subagent_hook` | Pipe a native spawn payload to the installed Claude mod command or Codex PreToolUse hook with legacy subagent routing or each supported routing preset | Claude returns model/rationale/updatedInput JSON naming the routed agent the mod labels; Codex returns an allow-hook decision; requested model replaced by a routed agent definition (Claude) or ug's dashed-to-dotted native slug for an offered model (Codex); one audited decision matching the session and task |
| `test_smart_router_routes_claude_subagent_at_launch`, `test_smart_router_skill_turns_{claude,codex}_subagent_routing_off`, `test_smart_router_skill_turns_{claude,codex}_subagent_routing_back_on` | Configure, launch a real subagent-only TUI with legacy routing-only/orchestration flags or the three subagent-only presets, each in its own fresh session: spawn a tagged child at launch (Claude also with `subagent_only_v0` and a GLM-only menu; Codex launch coverage is the first phase of its back-on journey); invoke the installed Smart Router skill to turn routing off then spawn a child; or spawn a routed child, turn routing off and spawn an unrouted child, then turn routing back on and spawn a routed child | Routing-only cases install `smart-router`; orchestration cases also install `smart-router-orchestrator`; each tagged native child completes; routed children (launch, before off and after back on) produce a live routing decision correlated with the child and show a native model/rationale row (Claude) or subagent banner (Codex), including under the managed default `subagent_orch_v0_router_policies_v3`, while each child after off shows neither and has no decision; Claude's recorded task inference payloads carry `smart_router_recipe_name` as the launch recipe (`at_launch`, `back_on`, where the second child must match the launch child) or DISABLED (after off), omit the recipe header, and receive successful gateway responses; opted-in Codex banners include `[orchestrator on]`; no first-prompt routing wrapper; the customer full-mode preset is intentionally outside this journey; normal exit |
| `test_smart_router_managed_default_matches_codex_version_at_launch`, `test_smart_router_managed_default_routes_supported_codex_at_launch` | Configure with managed smart routing and no explicit selector, then launch Codex and delegate a tagged calculation | Supported Codex installs both routing skills; the child and parent complete with a correlated live routing decision and no first-prompt routing. The version-aware journey also checks that declining the upgrade on older Codex continues without routing skills or a decision |
| `test_ug_codex_native_v2_plain_assignment_routing` | Configure and launch the orchestration-enabled `subagent_orch_v0` preset with a native v2 catalog and a user-owned observer hook; delegate a multiline Unicode file task interactively or through piped `exec --json -` after native hook approval | Requested text begins the plaintext native assignment, optionally enclosed in BEGIN/END lines and followed by orchestration instructions; the full message reaches the router and native child; observer retains the original task name while the child has its enabled attribution suffix; a successful file read and child completion use the routed model; parent completes on its selected model; Databricks provider and user settings are preserved. Headless stdout is JSONL; served parent/child requests carry recipe and default-model metadata |
| `test_ug_configure_claude_repeat_and_revert`, `test_ug_configure_codex_repeat_and_revert` | Configure twice over user settings; complete a task; revert twice | Settings preserved; no bearer in ug state; generated config removed; status unconfigured |
| `test_ug_configure_claude_cleans_stale_skills_mcp_on_workspace_switch` | Configure the first workspace, register its skills MCP, switch to a second real workspace, and use Claude | One cross-workspace removal reported; old registration removed from Claude and the new workspace state; old workspace bucket preserved; repeat configure stays clean; real file task completes on the second workspace |
| `test_ug_configure_claude_rejects_invalid_credentials`, `test_ug_configure_codex_rejects_invalid_credentials` | Configure with a rejected bearer against the real workspace | Authentication failure; no successful saved setup |
| `test_ug_configure_managed_claude`, `test_ug_configure_managed_codex` | Configure on the managed workspace with the stubbed `managed_workspace_default.json` CodingAgentConfig | No agent selector; each agent's generated config exposes exactly the admin's static model_services; real gateway prompt on launch. The Codex case also checks the shared catalog pointer, restart guidance, and a fresh bare app-server's visible model list |
| `e2e_cuj/test_cuj5_budget_defaults.py` | Launch bare `ug` with separate low-spend and above-tier principals against the fixed 1% tier (`spending_percentage=0.01`); explicitly launch `ug claude`, and `ug claude --model`, above the tier | Bare launches check Claude/Sonnet below the tier and the Codex/Luna recommendation above it; `ug usage` agrees with backend spend, threshold, and percentage. Explicit `ug claude` displays the backend's Codex/Luna recommendation while its generated model setting and native header select Sonnet. `ug claude --model <Sonnet id>` (the workspace's only Claude model) displays the same recommendation, selects Sonnet in the native header, and leaves the user and OS-managed settings files byte-identical to configure's (Sonnet `ANTHROPIC_MODEL`); a following plain launch selects Sonnet without rewriting them. A differing Claude budget pick, alone or with smart routing, is unit-covered only. No budget writes or inference tasks. Runs on its own `E2E CUJs · CUJ 5 · Budget-driven defaults` runner with both credential pairs documented in `integration/README.md`. Above-tier cases need this month's spend from the daily `cuj5-spend-seed` workflow; if they fail with `current_spend: '0'`, follow "If the above-tier CUJ5 cases fail" in `integration/README.md`. |
| `test_case_01_*` | Launch managed Claude without defaults after configure and from fresh state | Claude receives the admin MPS header; its gateway cache and replacement picker match the independently fetched provider model IDs; catalog labels are preserved and a model appears in a numbered picker row. Startup/picker assertion failures save the same cache and redacted native startup diagnostics as case 11 |
| `test_case_03_*`, `test_case_05_*` | Pass a provider or model-location override to managed Claude after configure and from fresh state | ug rejects the override before Claude starts and preserves agent-owned state |
| `test_case_02_*` | Launch managed Codex after configure and from fresh state | The scoped and stable catalogs, ug-launched app server, and fresh bare app server match the independently fetched admin MPS model IDs. The configured case uses real `ug revert` to remove ug's shared pointer and stable file while preserving a user setting |
| `test_case_04_*`, `test_case_06_*` | Pass a provider or model-location override to managed Codex after configure and from fresh state | ug rejects the override before Codex starts and preserves agent-owned state |
| `test_ug_configure_managed_codex_catalog_fallback` | Configure from an injected managed response containing a GPT model absent from Codex's bundled catalog, then inspect the picker with legacy smart routing off/on | Actionable metadata warning; conservative catalog entry for the unknown model; real Codex picker lists the custom catalog model |
| `test_managed_fixture_codex_http_headers_in_managed_file` | Interactive PTY configure with injected managed `http_headers` for Codex | The specified header (`x-databricks-workspace`) lands in `model_providers.Databricks.http_headers` in `/etc/codex/managed_config.toml` with the exact admin value |
| `test_managed_claude_mps_defaults_accompany_discovery`, `test_managed_claude_parent_schema_defaults_accompany_discovery` | Configure from a stubbed config and launch Claude with MPS discovery (`main.ucode.dont_delete_ci_company_anthropic_mps`) and with `system.ai` Unity Catalog discovery, respectively, on the staging MPS workspace and managed workspace | Both generated settings files retain every admin-authored default alongside the source header and every independently fetched catalog model with its label; MPS pickers keep family shortcut rows separate from catalog entries; only UC Opus/Sonnet family ids gain `[1m]` |
| `test_launcher_sessions_prompt_at_most_once` (CUJ8) | Three launcher sessions: a second writer applies a launcher's OS-managed field set on drift, then a real smart-routed `ug claude` TUI with the launcher's args and env opens `/model` and runs a task | At most two privileged writes in the first session and none after; no ug password notice after the first session, warnings, or errors; writer's picker shown; every writer field unchanged except ug-owned ones; no discovered defaults in either settings file; orchestrator on; inference served on the writer's Haiku default; `ug revert` restores the writer's file exactly |
| `test_unmanaged_claude_preserves_preexisting_family_defaults` | Seed Claude's OS-managed family defaults, then configure against one real workspace verified to have no managed config | Every pre-existing Claude family default remains unchanged in the OS-managed settings file |
| `test_managed_fixture_claude_model_lifecycle`, `test_managed_fixture_codex_model_lifecycle` | Configure across no config -> static A -> static B -> MPS -> no config (stub-injected, `null` for no-config; MPS via a real provider service) | Each agent's model files reconcile to each static config (removed models pruned); switching to an MPS and a workspace with no managed config clears ug's static picker/catalog so no stale list is enforced |
| `test_case_01_managed_claude_uses_admin_discovery_after_configure` | Restart managed Claude in the same home | Cache timestamp advances past restart time and the real model picker reopens; no inference |
| `test_ug_configure_global_skip_installs_without_and_with_agents` | Run the MDM `ug configure --global --mdm --agents claude,codex --skip-installs` from a shared installation against a stubbed managed config, first with Claude and Codex hidden from PATH, then with the pinned agents installed | Hidden: exit 0, one not-found warning per agent, no install, Claude/Codex machine-wide files, ug policy with `mdm_os` and marker written, and no Codex catalog; installed: no not-found warning, each agent's path and `--version` unchanged, and the Codex catalog built; `ug revert` removes every file (Linux managed lane; runs once, in the Claude job, which installs both CLIs) |
| `test_ug_installed_wheel_exposes_help_and_version` | Invoke freshly installed console command | Package version matches; public help works |
| `test_ug_status_in_fresh_home_is_unconfigured` | Request status before configure | Unconfigured status |
| `test_ug_auth_without_configuration_explains_how_to_configure` | Request auth before configure | Actionable setup error and nonzero exit |
| `test_ug_and_ucode_auth_helpers_emit_only_the_supplied_bearer` | Run both auth helper commands with the public bearer override, with and without forced refresh | Exact token-only stdout, no warnings or ANSI escapes; no workspace authentication or saved state |
| `test_ug_and_ucode_web_search_helpers_preserve_mcp_stdio` | Initialize and list tools through both web-search helper commands | Exactly the MCP JSON-RPC responses; no text/ANSI contamination; existing server/tool identities preserved; no model request |
| `test_ucode_smart_router_describe_reports_the_launch_environment_offline` | Run `ucode smart-router-describe` with the `subagent_orch_v0_claude_only` selector, then without a selector | One JSON object listing only Claude, then no agents; no stderr or saved state. Not a routed launch or managed config |

With Claude and Codex selected there are **88 live cases** (12 marked TUI cases),
**1 two-workspace case** (marker `workspace_switch`),
**44 managed-fixture cases** (marker `managed_fixture`, with only
the CodingAgentConfig input injected from a JSON file in `fixtures/managed_config/`), and **8 installation checks**. The 14 retained numbered scenarios
comprise **24 explicit journeys**: 12 managed configured/fresh executions and 12 unmanaged
executions. The remaining managed-fixture cases cover focused model, MCP, skills,
saved-config replay, and lifecycle shapes, including two Claude defaults cases. The Codex MCP
journey checks its OS-managed native HTTP entry, exact service/resource URL, pinned OAuth
client, and absence of a duplicate user-scope entry. Parametrization varies
argument spelling or external routing selector, never hides the agent/provider in the test name. Duplicate boot-only cases
are incorporated into the Databricks configuration TUI journeys.
Generated-file cleanup and strict app-server stdout assertions remain enforced.
Unmanaged discovery Cases 7–14 configure, list models, or open the picker without
submitting inference prompts; separate task journeys still perform inference.
They require a real workspace with no CodingAgentConfig; a read-only prerequisite
check reports any published config rather than bypassing it. `UG_ENABLE_MODEL_DISCOVERY`
is not supported on current main. Its duplicate managed variants and obsolete
unmanaged disable scenarios are removed; Cases 1–6 cover managed discovery and
override rejection. Cases 7–10 cover automatic/default launches.
Configure-time model locations are also unsupported; Cases 13–14 cover the supported
launch-time `--model-location`. Repository scenario numbers run consecutively from
01 to 14; configured/fresh variants share a number. External design-document
numbering is unchanged and is not the source of these repository IDs.
Managed Codex state comparisons exclude `.codex/tmp/arg0`, the disposable executable
links recreated by Codex version checks; persistent agent files remain compared.
Claude discovery assertions match numbered picker rows, not startup banners or
footers. Offline regressions cover that distinction, native Haiku/Opus/Sonnet
deduplication, and raw catalog ID/display-name rows for scoped pickers.
Managed discovery expectations come from separate read-only, provider-scoped
model-list requests; they do not rely solely on ug's generated catalog.

The dedicated-workspace CUJ suite adds three independently runnable CUJ2 MPS+MCP cases:
one configuration case and separate Codex and Claude TUI task cases. The workspace is
preconfigured for CUJ2 and is read-only; every case validates it, and the fixture compares
it again during teardown. Each MPS target must advertise the fixture's exact native APIs,
ignoring order. Offline checks accept Responses with Chat Completions in either order and
reject missing or additional APIs.
The TUI cases forward agent requests through the shared per-test
loopback recorder to the real workspace and assert the provider-service header, model,
paired HTTP 200 response, and a nonempty final answer in the completed parent turn matching
the submitted greeting prompt. Request IDs correlate recorded traffic without constraining
answer text. Offline evidence checks reject empty, incomplete, unrelated and child-session
answers while retaining hidden-value requirements for file tasks.
The configuration case verifies sandbox MCP
selection and generated client listings; live sandbox execution remains deferred because
MAS cannot downscope the CI service principal. CUJ1 and CUJ2 also initialize Claude Desktop's
Linux profile path and verify that its profile uses, respectively, the published Databricks-hosted
Claude models or Anthropic provider service and model. This is installed-CLI coverage of real
published managed configs, not Desktop GUI or helper execution. Failed TUI runs
retain terminal output/actions/screen and best-effort agent transcript snapshots under the
runner artifact directory before the temporary homes are deleted. The suite requires
`UG_CUJ_SP_CLIENT_ID` and `UG_CUJ_SP_CLIENT_SECRET`, with `ug`, `claude`, `codex`, and
`databricks` on PATH; run it with
`uv run --with pexpect==4.9.0 --with pyte==0.8.2 pytest --confcutdir=tests/e2e_cuj tests/e2e_cuj`.
Pytest prints the per-test artifact directory; the fixture forwards only its short-lived
bearer to the isolated session. It reads the published config as an input only and does not
use `UCODE_MANAGED_CONFIG_STUB`.

ug no longer runs a post-configure agent probe; the deprecated `--skip-validate`
flag is accepted as a no-op where older journeys still pass it. Tests retain
`--skip-upgrade` as a deprecated no-op too; UG only upgrades agents below its
required minimum. Tests disable optional Databricks AI Tools. Help forwarding
does not claim MCP functionality.

Unit/component tests cover automatic Fable discovery and legacy-state cleanup,
available-subset configuration (including a nonzero exit when none are available),
deprecated skip flags, and required-only agent upgrades. They replace the obsolete
Fable opt-in, strict-subset, and optional-update assertions; these options do not
have dedicated live integration coverage.

Fresh consumer dependency resolution covers the install path behind #496, rather
than consuming `uv.lock`. Use `--dependency PACKAGE==VERSION` or replay the archived
dependency graph to reproduce a user's combination. Ready same-repository PRs and
hourly/manual `main` runs execute both smoke and the full CUJ suite. Smoke covers the
Databricks Hosted configure/TUI, custom OAuth CLI TUI, and headless argument
journeys for both agents, in two parallel jobs. In parallel with smoke, the full
suite runs the remaining live cases in separate agent and OS jobs, with cases
serial inside each VM. Codex smoke and general full/managed coverage retain
0.156.0. Separate required full and managed matrix rows use 0.171.0 only for
`codex_smart_routing` cases; CUJ4 also uses 0.171.0, while other CUJs retain
0.156.0. The catalog-fallback routing-off case stays on the baseline version.
The existing workflow contract tests collect both selections and require disjoint
case sets whose union preserves coverage. Windows' existing native-toggle exclusions remain.
CUJ7's five journeys collect eight cases in the required
`E2E CUJs · CUJ 7 · Unmanaged model discovery` shard: configured Claude picker and
Codex app-server discovery, fresh Claude/Codex model-location file tasks, and Claude
managed-family-default preservation on launch. Task journeys cover model selection before
and after ug's separator. Each case reverts its local setup. The class
pins `WORKSPACE_URL` to `https://dbc-14e376e8-6541.cloud.databricks.com` rather than using
a workspace secret. The workspace must publish no `CodingAgentConfig`, expose discoverable
`system.ai` models, and retain the existing models `ug_e2e.models.claude_haiku`,
`ug_e2e.models.claude_sonnet`, and `ug_e2e.models.gpt_luna`; the shared service principal
needs read/use privileges on all three.
CI starts integration alongside unit tests and the existing e2e shards. Integration
does not wait for agent e2e or get skipped when an agent shard fails. These suites
share workspace capacity; overlapping their requests can still encounter rate limits.
A native Windows lane runs the five fresh-install, CLI, auth-helper,
and local MCP checks in `test_installation.py` without credentials. The two POSIX
version-floor journeys are outside this Windows subset. It uploads separate evidence
and is part of the required gate.
A Windows headless job reuses the Claude prompt-argument journey:
public configure, real launch, and a completed gateway-backed file task.
It installs the shared CI Claude version and uploads independent evidence. Codex's Windows CI
journey is deferred while its npm proxy access is blocked. Native TUI
and managed-settings coverage remain deferred; a green installation check alone
does not establish a successful live task.
Required macOS and Windows jobs open the pinned ChatGPT desktop app after managed `ug configure`, send a
prompt through the GUI, and assert the exact answer, model, and completed turn from the app's rollout.
Both also invoke a user-authored `$CODEX_HOME/skills` skill whose reference file supplies a hidden
query and completion token, after registering `system.ai.web_search` with `ug mcp add`.
The token must render in the GUI's Conversation area (a chat title equal to the token does not
count) and complete on the managed model; native successful MCP receipts
must carry the query in that same Codex Desktop/Databricks turn, and every matching call must succeed.
Before sending the Windows skill prompt, the test waits up to 120 seconds for the app's first-launch
runtime install to report `installed`, because the app restarts MCP servers when the install finishes.
The pinned app versions are
macOS `26.1103.31037` and Windows `26.1103.7773.0`; harness-latest also selects the macOS journey.
`test_codex_desktop_evidence.py` rejects false positives from failed/missing calls, unrelated
turns/queries/servers, wrong origins/models and echoed or incomplete answers. Skill/MCP evidence
selects the single root rollout and retains any child rollouts in the artifacts. Missing or
ambiguous roots fail, and successful child evidence cannot satisfy a failed or incomplete root.
These are offline parser checks; live desktop coverage requires the native CI jobs.
`test_windows_uia.py` runs the PowerShell helper's command paths against stub UI controls using
PowerShell Core (`pwsh` on PATH); on Windows it additionally drives a real WPF window with
Windows PowerShell and native UI Automation. It waits for the enabled, on-screen window, button,
and edit controls within one 30-second deadline, then exercises the same native interactions; it does
not require WPF's separate `ContentRendered` event. The native-Windows case is skipped on other platforms.
A stub case requires the model picker's Enter to wait until the picker holds keyboard focus.
Before typing, the helper re-focuses the clicked composer until it holds keyboard focus, and fails
after 45 seconds so its own error, not the 60-second response timeout, is reported.
Composer replacement retains the caller's name filter: an unnamed click may
reacquire only one enabled, on-screen editor in the same owned process, regardless
of its name. Explicit names keep the initial click's case-sensitive equality and
whitespace normalization; no match or multiple matches still refuse typing.
The existing two-editor WPF case now explicitly names its synthetic composer,
retaining the search editor, exact typed values, focus and replacement-count
assertions. Four additional real-driver WPF cases cover a uniquely renamed unnamed
editor, explicit-name case-change refusal, unnamed ambiguity and duplicate explicit
names, with disabled/hidden editors excluded. These use the existing Windows-only
platform convention and require Windows PowerShell; missing native prerequisites
fail on Windows. Linux collection or nonnative checks do not establish their pass.
Native WPF typing cases share one bounded pytest-session input lock across workers,
so separate forms cannot compete for the desktop keyboard and foreground focus.
Windows run 52853083645 at `6f58519f` passed all five native WPF typing cases.
Its Desktop command journey completed second-chat and Back/Forward status receipts
and reached the final settings assertion. Routing, logs-detail prerequisites and
both settings assertions still failed, so the native journey remains unaccepted.
Both inference and skill journeys wait for the typed draft, click Send, and require the submitted user prompt
in the rollout before waiting for an answer. Windows first completes its visible sandbox setup.
The app's saved elevated sandbox mode proves completion even after its short-lived banner disappears;
the tests only read that native setting. Missing or partial TOML is polled until the setup
deadline; component checks cover recovery and deadline failure. Windows artifacts retain early MCP/setup diagnostics.
If a sandbox-readiness error replaces the setup screen or follows the app's setup restart,
the journey presses its visible Try again control once per screen within that screen's
deadline; a persistent or repeated error fails. The app can then finish setup without showing
its banner, so the setup wait also accepts the saved elevated mode; a missing banner alone fails.
The app can also start setup itself before the first onboarding click, so the wait for setup's
app-server restart counts events from launch.
No task is resubmitted.
Offline submission checks reject assistant echoes, unrelated prompts and non-message events.
The native MCP approval is answered with Allow once only when the dialog names web_search on
the expected server with the exact hidden query. Offline checks reject other tools, servers,
queries and ambiguous approval controls.
The `All integration tests` check requires every blocking integration job to pass, including
all managed-config lanes. Advisory lanes run separately after the blocking integration call;
the required `e2e` check does not wait for them. Full coverage does not depend on a label or
a manual request.

CUJ8's one journey (`tests/e2e_cuj/test_cuj8_second_managed_settings_writer.py`, shard
`E2E CUJs · CUJ 8 · Second managed-settings writer`) reproduces a launcher's workflow so ug
changes cannot regress launchers that also write managed settings: each of three sessions
applies a second writer's OS-managed
Claude settings (a launcher's full field set with neutral values, its own `modelPicker` and
opus/sonnet/haiku defaults, OTEL pointed at the CUJ workspace, rewritten only on drift through
`sudo mkdir`/`chattr`/`cp`/`chmod`, leaving `apiKeyHelper`, its TTL, and foreign header lines to
ug), then runs `ug claude --workspace <ws> -- <launcher's Claude args>` in a real TUI with the launcher's
launch environment, including its `subagent_orch_v0_claude_only` routing preset, opens
`/model`, and completes a file task. It requires at most two privileged writes in the first
session and none after, no ug password notice after the first session, no ug warnings or
errors, the writer's picker in `/model`, every writer field unchanged except the ones ug owns,
no discovered defaults in either settings file, the orchestrator context on the task request,
recorded inference served on the writer's Haiku default, and `ug revert` restoring the writer's
file exactly. Deviations: prompts are counted as
privileged writes because CI sudo is passwordless; auth uses the CUJ bearer instead of a
custom OAuth app; ug's default router recipe replaces a server-side one; and
`ANTHROPIC_MODEL=haiku` avoids the gateway's rejection of Claude's Opus 5.5 effort field. The
class pins `WORKSPACE_URL` to `https://dbc-6a91dc96-859b.cloud.databricks.com`, which must
publish no `CodingAgentConfig` and serve `system.ai` Claude models; it serves no Fable model,
so the fable ping-pong itself is covered by unit tests.

The existing e2e workflow runs seven parallel shards: gateway checks plus one for
each of Claude, Codex, Gemini, OpenCode, Copilot, and Pi. Each agent shard installs
its own CLI. Configure-subset checks run in the Claude shard because configuration
invokes the Claude CLI. The Windows OpenCode leg runs as four time-balanced shards
(`launch-opencode` in `tests/live_test_times.json`, planned by `tests/live_shard.py`
from recorded case times): each leg collects only `TestOpencodeLaunch`, keeps the
cases its shard owns, verifies its JUnit ran exactly that slice
(`python -m tests.live_shard verify`), and uploads its JUnit and shard report. The
`All agent tests` check requires every shard to pass, then proves the launch shards
together ran every case once and uploads fresh times as `live-test-times-launch`
(`scripts/live_shard_times.py --launch`). The proof runs there, not in `Live shard
coverage`, because the Integration workflow can't wait on CI's shards and
fork-integration.yml never runs them.
Without a workspace (including fork PRs), launch collection retains skipped placeholders
rather than the live model catalog, so a planned shard can own zero collected cases.
The launch hook accepts pytest exit 5 only after writing a nonempty collection report
with an empty owned slice, no workspace, and no keyword/marker filters. Unsharded,
filtered, configured-workspace and reportless empty selections still fail.
`test_launch_shard_collection.py` checks that contract and exact-once coverage offline;
it does not establish live OpenCode inference.
Windows OpenCode and Full Claude weights use each case's maximum duration across
runs 46576959447, 46581021523 and 46581303711 (12 and 36 cases respectively).
The existing balancer caps recorded work at 188 s for OpenCode and 174 s for Claude;
contracts reserve 80 s of the 4.5-minute target for setup. Live CI measures the actual total.
Copilot's per-model greeting smoke uses Anthropic Messages for Claude, Responses for
GPT-5+, and Chat Completions for other models. Existing
Codex-specific, and Grok exclusions remain. `test_agent_copilot.py` covers API
selection, model-override precedence, persisted configuration, and token refresh
locally; it does not establish live inference or in-session model switching.
Check names describe the coverage: `Unit tests`, `Gateway API tests`,
`Agent launch tests · Claude`, `Smoke journeys · Claude`, and
`Full journeys · Claude` (with the other agents named likewise).
Unit tests run as 24 Linux and 64 Windows shards (`Unit tests · <OS> · <n>/<total>`). `tests/shard.py` assigns each test slower than 2 s on its own, plus every file's remaining tests in interleaved 4-second chunks, slowest first to the least-loaded shard using `tests/unit_test_times.json` (measured per OS on hosted runners); each shard receives only its files, so it imports and collects only what it runs. `Unit test times` runs wherever the shards do, pull requests included, and fails unless, for each OS, every unit ran exactly once, every test ran exactly once and both OSes' shards are present; `test` requires it, so every run proves shard coverage before merge. Each run records fresh per-file timings as an artifact; the audit warns when a recorded file gains more than ten cases, so commit that artifact to refresh stale weights while allowing small test additions. `Checks` runs ruff check, ruff format and ty and lists every failing one. All of them restore one Python environment keyed on `uv.lock` and `pyproject.toml`, saved by main, and run its tools directly; uv is installed only when that cache misses. `E2E CUJs · CUJ <N> · <topic>` runs one runner per
`tests/e2e_cuj/test_cuj<N>_*.py` file, because CUJs share machine-wide `/etc` agent
settings — except a file recorded with several shards in `tests/live_test_times.json`
(`CUJ 4` runs five), which runs that many runners, each keeping only its cases.
CUJ 4's weights come from all 37 cases in run 46561132535 rather than equal estimates.
Ordinary Full Codex Linux runs two shards using the same coverage contract and that run's JUnit times.
Codex desktop macOS and Windows run independently: their app state, managed fixture inputs,
profiles and task files are runner-local; only inference capacity is shared.
The slowest blocking live lanes shard the same way, balanced by `tests/live_shard.py`
from per-case times in `tests/live_test_times.json` (measured on hosted runners, like
the unit shards): `Full journeys · Claude · Windows` runs six shards,
`Full journeys · Claude · Linux` two (its 40 recorded cases total 470 s, run
45863967776, balanced at about 235 s per shard), `Full journeys · Codex · Windows`
three, and `Anthropic MPS ... · Claude · Windows`
three (its Cowork Desktop steps stay on the first shard). Ordinary Codex Windows
uses a separate job that runs all three shards at once, leaving other Full lanes
parallel; that requires managed-workspace GPT-6 Sol/Luna ITPM of at least 1M.
Its 43 recorded cases total 554 s (run 45672220380, artifact 15050747212), balanced
at about 185/184/185 s. Replaying their native input-token usage with the same run's
other Codex lanes gives a worst Luna window of 492,113 tokens/60 s with all three
active (447,395 with two), so the plan holds only while ITPM stays at least 1M.
These partial ledgers estimate load, not a quota guarantee; other PRs still share capacity.
`Managed config · Codex · Smart routing` runs two shards at once, which needs
managed-workspace GPT-6 Sol/Luna ITPM of at least 1M; its 17 recorded cases total
461 s (run 45863967776), balanced at 234.43 s and 226.16 s.
`scripts/run_integration.py --test-shard i/n --shard-lane <lane>` splits
the lane; the suite's conftest keeps only the shard's cases, pytest stays serial inside
each VM (configure and revert touch machine-wide settings), and every shard uploads
its JUnit XML and shard report. `Live shard coverage` fails unless the shards together
ran every case exactly once and records fresh timings as an artifact to commit when
shards drift; `All integration tests` requires it. All matrices use
`fail-fast: false` so one failure does not cancel other coverage.

The small `test` and `e2e` compatibility gates retain the exact status contexts
required by the repository's branch rules. `test` requires `Unit tests`; `e2e`
requires both `All agent tests` and the complete integration workflow. A failed
or skipped dependency fails the gate, and a running integration suite keeps it
pending. The Windows installation and headless lanes are part of `All integration
tests`. The descriptive jobs provide the actual coverage and diagnostics. The flaky tail
— the quarantined Claude Smart Router toggle journeys and the VS Code Windows leg — runs in the scheduled
**advisory** workflow (`integration-advisory.yml`, every six hours on `main`) instead: no PR event
triggers it, so it never delays or blocks a merge, and its failures show as red
scheduled runs.

The post-gate `Managed quota probe (advisory)` reads the managed model configuration and makes
three concurrent, single-attempt minimal requests per configured probe model, sequentially by
model. Its artifact records status, latency and selected rate-limit headers without credentials.
A successful small burst does not establish quota independence or capacity at higher concurrency.

Basic managed Claude and Codex, managed Codex smart routing, and the macOS → Windows desktop
chain run independently after the Security Gate. The version-aware old-Codex journey runs once in
the smart lane with its isolated pinned 0.156.0 client; the other smart cases retain 0.171.0.
Each lane uploads a redacted native-response model ledger and rejects observed cross-lane models
or unmapped model evidence. Native-session evidence is partial: it does not prove that every
background or failed request was captured or that other shared limits do not exist.

One shared `Security Scan` runs from the default branch on `workflow_run: requested` for
PR CI. A new request cancels an older scan for the same event, source repository and branch.
Its protected resolver validates the PR, source repository, branch and commit against GitHub;
its separate hosted job statically scans the PR using policy from the workflow's main commit.
`tests/test_security_scan_request.py` covers request validation and that policy wiring. There is
no bootstrap pass when the trusted workflow is missing.

CI checks, unit shards, Windows provisioning, VS Code extension tests and live suites all wait
for `Security Gate`, as do publisher tests. Trusted PR authors (OWNER/MEMBER/COLLABORATOR or
same-repo Dependabot with the Bot type) pass immediately using the PR event's metadata.
Everyone else, including commit-label waivers and authorized comments, waits while the gate
finds the PR's CI request and requires a successful `workflow_run` scan for that run ID.
A same-named PR-authored scan cannot satisfy it. All ordinary PR gates use hosted runners;
polling uses the public API. Authorized comment runs use main's gate on the allowlisted pool.
The gate polls every 10 seconds for two
minutes, every 30 seconds for three minutes, then after one minute and every two minutes, for at
most 27 polls and 20 minutes of total sleep. API latency is additional; the job timeout is 25
minutes. A rate limit leaves the scan pending: `Retry-After` takes precedence, otherwise an
exhausted primary quota waits for `X-RateLimit-Reset`, and secondary limits without a retry time
back off from one minute. Waiting never exceeds the original sleep budget, and a limit that
outlasts the gate still causes a timeout. Extra pages or gates sharing an IP can reach the
anonymous API's 60 requests/hour per IP limit; failures report that limit explicitly. Each scan
poll logs the observed status, allowing its timestamp to be compared with scan completion.
GitHub API 5xx responses also leave the scan pending within that same poll budget; persistent 5xx
responses still fail closed.
`test_security_gate_waits_for_the_current_scan` covers failure/timeout, pagination and scan
provenance; separate cases cover authentication and mismatched request/comment identities.
Rate-limit and server-error cases cover recovery and persistent failures; the API-error cases
cover access errors and network timeouts.
The workflow-expression tests verify runner/token selection and PR author-field wiring.
`test_security_gate_skips_only_trusted_pr_authors` checks zero API calls/sleeps for trusted PRs
and continued waiting for untrusted authors, label waivers and comments. These component tests
do not establish live event delivery, private-membership classification, event/API freshness,
organization runner restrictions or ruleset enforcement.

Organization rules must require `security-gate.yml` from protected main and restrict runner
access; PR workflow definitions alone cannot enforce those controls.
`test_security_gate_supports_required_workflow_events` checks its direct PR/merge-queue
triggers alongside workflow reuse. Push, schedule and dispatch skip the gate. Merge queues
rely on native PR enforcement; live verification remains a
[rollout blocker](#security-scan-rollout).

`test_pr_jobs_with_credentials_require_a_successful_security_gate` checks both PR-code callers
for credential-bearing jobs without a successful gate. `test_security_scan_provenance_and_gate`
checks the publisher dependencies and diff flags that keep a PR's `.gitattributes` from hiding
changes. The shared scanner test
`test_exfil_scan_recognizes_every_ci_secret` requires every secret-backed workflow variable to be
a name the exfil scan watches. `test_security_scan_parsers_survive_diff_and_path_tricks` checks
that added lines posing as diff headers and quoted or non-ASCII file names still reach the exfil,
secret and sensitive-path checks. These shared scanner tests live in `test_security_scan.py`,
alongside coverage for commit-scoped waivers, trusted-author exemptions, decoder detection,
justfile warnings, symlink handling and multi-batch Semgrep report parsing. They use inert
fixtures and never execute contributed code. Semgrep rules, `nosem` behavior and live
advisory-service responses have no automated coverage. Bash cases run only on non-Windows
hosts, matching the Linux scanner; Python parser checks also run on Windows. Sensitive-path
rejection checks the annotation as well as the exit status.

Fork PRs get no secrets, so their `pull_request` run skips every credentialed integration
job. Only org members can comment `/integration-test <sha>`, on any PR: integration runs the PR's
code with CI secrets, so a member reviews the changes first and other contributors ask one.
The full 40-character reviewed SHA is required and must exactly match the current head.
`test_fork_integration_authorize_requires_the_full_reviewed_head` runs the workflow Bash
with synthetic GitHub CLI responses. It rejects bare commands, short or malformed SHAs,
a changed head, and deleted forks, and accepts matching full SHAs for fork and same-repo PRs.
For fork PRs, the repository's GitHub `pushed_at` must precede the command's `created_at`.
Any branch push in the fork invalidates approval. Equal timestamps and missing, malformed,
or unreadable times refuse the run; same-repo reruns do not use this timestamp check.
The Bash cases use synthetic times and cover these refusal paths without CI credentials.
`test_integration_secrets.py` checks explicit secret declarations and maps for the fork
integration and nested Cowork calls. Integration receives 13 used entries; Cowork receives
only its four used entries. CUJ workspaces come from test classes. Credential scope and
expiry are not checked by these tests.
Scanner coverage recognizes both Codex token names, and budget checks inspect runner-job
environments without treating reusable-workflow secret maps as environment variables.
These component tests do not run credentialed jobs or exercise live GitHub event delivery.
After authorization, the shared gate must find a successful
scan for that exact commit before integration receives CI secrets. A comment reuses the latest
scan for the authorized SHA; its later timestamp does not invalidate the earlier scan.
Missing or invalid PR/SHA inputs fail instead of skipping the gate. Scan failures, missing scans
and API errors skip integration and post a failed `Fork integration` status on the authorized SHA.
`test_security_gate_comment_requires_existing_scan_of_authorized_commit` covers reuse and SHA
mismatches; `test_fork_integration_reports_scan_failure_on_authorized_commit` exercises the report.
It posts a `Fork integration` status, and works on in-repo PRs too as an on-demand rerun.
Each new push needs a new command.
It runs main's workflow definitions and never caches fork builds. `/ug-review` requests
Open Code Review with the trusted UG rubric and inline findings.
It reuses the review service principal through the Databricks gateway's Anthropic route.
Adding either `ug-review` or `code-review`, or marking a draft ready for review, also
requests review on in-repository PRs. Only members and owners can request `/ug-review`.
On forks this runs Open Code Review alone. Polly checks the head repository ID
before authentication and skips fork or missing heads.
Label removal and ordinary pushes do not rerun reviews. `test_ug_review_bot.py` covers
gateway authentication,
OIDC-authenticated npm-proxy configuration and credential cleanup, and the workflow contract,
not live inference or GitHub posting. It also covers the advisory recommendation
derived after a complete review: the `RECOMMENDATION: APPROVE|REJECT` marker parse,
the zero-finding approve without a model call, a parsed reject from model findings,
unparseable or failed model output degrading to "no recommendation" with no label
change, and the workflow's `ready-to-approve` add-and-remove contract. Live
recommendation inference and label posting remain unverified. The old custom
Responses/diff/parser/summary-rendering tests are obsolete because that implementation
is removed. `test_polly_review.py` covers the Polly review workflow contract and its
summary helper. `/user-journey-check` runs the user-journey gate,
which runs automatically only for in-repo PRs.
`test_comment_command_authorization.py` evaluates integration/review job guards with synthetic
GitHub events covering member and owner requests, rejected contributors even on
their own PRs, rejected first-time and unrelated contributors, integration commands with or
without a SHA, ordinary comments, and non-PR issues. These component checks do not establish live GitHub event delivery or
the timing of GitHub's contributor classification.

## Gaps and deferred scope

Custom OAuth lock tests cover release after use, Windows contention retries, and
permanent lock-error propagation. Native Windows browser consent and concurrent
OAuth helpers still need platform validation.

`test_file_lock_cross_os.py` exercises the shared timeout mechanism used by Desktop:
real contention, preserving the holder after timeout, and acquiring after release.
New lock-wait limits are scoped to Desktop profile updates; existing non-Desktop
callers retain their prior behavior.

Gateway proxy tests exercise a busy cached port falling back to a free port with
address reuse disabled, plus the platform-specific reuse policy. Linux runs do
not establish native Windows socket behavior.

`test_managed_files.py` covers a lazy sudo worker shared across multiple managed-file writes,
no elevation for unchanged files, target/symlink rejection, bounded shutdown and cancellation,
and real-shell copy/rename failure handling in temporary directories.
`test_configure_managed_writes.py` checks that `ug revert` names the Claude/Codex managed
settings file when deletion fails, exits with an error, and preserves the file, backup,
and ug state without attempting a replacement write.
It also covers manual-cleanup guidance for existing Claude/Codex files without backup records,
including after a Claude relay conflict, unchanged file contents and normal state cleanup,
missing/unsupported paths, inaccessible paths, and restored baseline files that need no warning.
`test_cli.py` covers the workspace configure session boundary.
These are unit/component checks; they do not establish live sudo password-prompt behavior.

Codex desktop OTEL component tests cover the systemd unit, the macOS LaunchAgent, and the
Windows scheduled task (`launchctl` and `schtasks` are simulated), reuse of CLI proxy/auth,
fixed-port collisions, setup failures that only warn, unchanged launches that keep the
service running, and leaving another exporter alone. They do not establish a live
desktop GUI, a real `launchctl` or `schtasks` run, or a login/reboot pass.

`test_managed_config.py` and `test_managed_files.py` cover machine policy versus user-owned
`refresh_ts.json`, launches replaying the saved read without a request, no privileged write for unchanged policy or
retrieval-only drift, configure-only sudo selection, Windows ProgramData install/replace/removal
with a stubbed `icacls` (elevated only, administrator hint otherwise, linked folders refused),
Windows launch/revert rules, per-user cache only for `UG_SKIP_OS_SETTINGS`, deferred-update warning/fallback, matching
removal, workspace isolation, fingerprint invalidation, and dry-run behavior.
Policy-read authentication cases in `test_managed_config.py` drive a PATH-isolated fake
`databricks` CLI (argv logged per invocation) shared from `tests/conftest.py`: the profile cases
serve the managed-config GET from a real loopback HTTP server (machine policy and per-user cache
paths, custom-OAuth and workspace profiles, asserting the `Authorization: Bearer` token on the
wire and that the next launch replays the recorded outcome without another token or HTTP call),
the re-auth cases fake the GET at the HTTP transport boundary over a CLI whose `auth token` fails
until `auth login --no-browser` signs in (bare `ug`, explicit configure, the spec check, and the
`ug agents add/remove/list` commands re-authenticate; `ug <agent>` launches never do, and a cold
unauthenticated machine degrades to "no policy" reporting only a recovered `ug_cli_error`), and
the read's fetch is timed once even when a later timed fetch reuses the token. `test_cli.py`
runs a real bare `ug` launch against the loopback server and the recovery CLI, asserting the
sign-in and the re-authenticated bearer on the wire, and `test_agents_commands.py` does the same
for the agents commands.
Startup-path profile cases share `tests/conftest.py`'s profile-bound fake CLI (`auth token`
serves only the custom-OAuth profile; every other one fails like the credential-less default):
the relay lookup, the Claude launch's exported `OAUTH_TOKEN`, the budget recommendation, the
skills refresh, and the provider-service resolutions each assert the `--profile` on the token
fetch's argv, the Codex web-search overlay asserts it on the registered proxy argv, the relayed
launch's proxy token provider and the Gemini, Pi, OpenCode, and Kilo config writes assert the
launch profile reaches their token provider or fetch, the Pi and OpenCode/Kilo auth-helper
commands assert it on the rendered `auth-token` argv, and a warm `ug claude` launch replays a
cached policy with a verified gateway record so every in-process `auth token` invocation in its
log carries the launch profile. These are component checks of the subprocess and HTTP
boundaries; they do not establish live sign-in or gateway latency.
Pending-change regressions cover one warning across rechecks, distinct-change warnings,
retrieval/key-order stability, removal, and clearing after remote/MDM/configure reconciliation.
Workspace-lock regressions in `test_managed_config.py` and `test_cli.py` refuse foreign workspaces
before cache/auth/bootstrap, including bare/agent launches, dry-run, and skip-preflight.
`test_ug_managed_machine_refuses_foreign_workspace_launch` adds the black-box managed journey
(stubbed managed config): configure followed by rejected bare/Claude/Codex workspace overrides, with policy,
refresh metadata, and user state unchanged. This new live case has not been run locally.
`test_ug_managed_config_launch_replays_saved_config` is the live journey for root-owned `0644`
policy, a user-owned `0600` record with a `published` outcome and no timestamp, and unchanged
policy and record bytes (inode/mtime/ctime for the policy) across two launches. The record is
backdated first, so the removed five-minute refresh would have refetched and rewritten it. Its live sudo/password behavior still requires a disposable clean VM.
Non-root writer regressions cover terminal/script launches, initial install and removal, and
verify that neither a sudo capability probe nor a prompting worker is started.

| Scenario | Status / requirement |
| --- | --- |
| Broad live MCP functionality | CUJ2 covers sandbox MCP configuration and generated client listings. Live sandbox execution is deferred because MAS cannot downscope the CI service principal. Installation tests cover the local web-search MCP handshake and tool listing, not upstream proxying or a real search request. Other MCP services, live parent/child search, and permission decisions remain deferred |
| Dedicated CUJ Skill coverage | CUJ6 covers the named managed skill `ug_e2e.skills.fixture-summary`: download to both skill roots, an unchanged repeat configure, and removal from disk and from both agents' `/skills` once the selector is dropped, including after relaunch. Skill fixtures need a schema on customer S3 storage because Default Storage rejects skill uploads. CUJ2 checks that only the named skill downloads, byte-identical to the live fixture, is listed in `/skills` without its siblings, and is invoked by both agents. CUJ3 checks that every skill in `ug_e2e.skills` downloads and is listed, the `ug_e2e.other_skills` decoy stays absent, `ug status` counts the skills, and both agents invoke one |
| Broad configure flags, multiple workspaces, and PAT flows | Deferred while focusing on basic CUJs |
| Workspace-switch MCP cleanup | The `workspace_switch` CUJ covers real registration, cleanup, repeat configure, and a completed Claude task. Unit/component tests cover duplicate attempts and injected removal failures; the CUJ does not force an agent timeout. It runs in the required managed CI lane for full/live runs. |
| Relayed/subscription MPS discovery | Not covered by the scoped discovery journeys |
| Relayed launch from a managed static model-service list | Unit/component checks in `test_databricks.py` (relay detection), `test_agent_claude.py` (state helper, signed-in gating, static picker kept when relayed without a provider) and `test_cli.py` (`relayed` reaches configure). No dedicated live journey; checked manually against a relayed workspace. |
| Codex ChatGPT subscription through a model service | `test_cli.py` covers managed list selection and an explicit seat service outside the saved or selected discovery schema, and skipping the managed smart-routing upgrade prompt when that seat is selected. `test_agent_codex.py`, `test_databricks.py` and `test_gateway_proxy.py` cover browser and personal-access-token login detection, automatic browser login only for an explicitly selected seat service, a generic manual-login warning and workspace authentication for signed-out list/default launches and configure, interactive and exec launches retaining the full catalog and configured default, launch cancellation on explicit-login failure/timeout, signed-out explicit configure relaxing unchanged ug-owned provider-selection locks while preserving gateway authentication, native defaults, the catalog and MCP settings, later login/logout/relogin launches without reconfiguration or privileged authentication writes, revert preserving independent MCP additions and edits through migration and subsequent configure for new and pre-existing files, failed login or privilege acquisition preserving the previous authentication, preservation of original/modified/published policy and incomplete ownership records, rejection of concurrent policy changes, and independent managed authentication remaining authoritative, OpenAI seat discovery in primary and fallback destinations, where a fallback's explicit zero traffic share disables it and its provider is neither discovered as a seat nor relayed, 24-hour relay detection reuse and explicit configure refresh, retry after invalid cache data or unavailable credentials, reuse of the existing subscription relay, and switching between a saved provider, a relay-backed service, and a stored-auth service within one Codex session. Explicit and managed provider pins retain their targets. |
| Saved Claude picker selection | Unit/component checks in `test_agent_claude.py` cover mapped family aliases, `[1m]`/`[200k]` variants, and unavailable-model fallback without changing saved settings. No dedicated live journey. |
| Claude debug-file launch marker | `test_debug_file_*`, `test_debug_fifo_does_not_signal_reader`, and `test_unsafe_debug_files_do_not_stop_launch` in `test_agent_claude.py` cover marker writes, argument forwarding, unsafe files, and skipping the marker without `O_NOFOLLOW`. `test_codex_launch_does_not_write_claude_marker` covers Codex isolation. No live integration journey checks the marker. |
| Fresh provider/parent validation and mixed Bedrock filtering | Not covered after removing the duplicate model-discovery suites |
| TUI initial prompt supplied on the launch command line | `test_ug_codex_initial_prompt.py` covers Codex initial prompts and follow-ups. |
| Follow-up turns and conversation resume | Not covered; reopen proves startup, not conversation resume |
| Claude/Codex interactive smart routing | First-prompt routing through `first_prompt_and_subagent_no_orch_v0` is covered by the `managed_fixture` banner journeys and CUJ4's preset journeys. CUJ4's managed journeys verify that `smart_routing.enabled` alone gives Claude's prompt the managed default's per-prompt `routes:select` (each answered with a selection) and the orchestrator workflow text its verdict selects, and that Codex's managed default stays unrouted and unorchestrated; the Claude managed-default skill-toggle cases and a Codex launch-only opt-out case cover those paths; `--enable-smart-routing` has component coverage only. The live subagent-only journeys spawn native children and invoke the installed Smart Router skill to verify routing at launch, off, and off -> on in separate Claude/Codex sessions. The scheduled harness-latest workflow repeats CUJ4, routing hooks, skill toggles, and banners with both latest agents. CUJ4's agent-view journey launches `ug claude agents` under the default configuration, checks its routing options, and checks that turning routing off in one TUI-dispatched session leaves a sibling routed. Plugin-refresh survival remains deferred. |
| Codex orchestration owner contract | Offline checks cover delivery of inline-answer guidance to an unrouted Codex root and of the narrow easy-task escape (greeting, known one-liner, explicit no-subagent request) to routed Claude/Codex delegate prompts, preservation of routed Claude/Codex owner picks, the hook-delivered hash-bound owner contract and the `subagent_orch_v2` alias of the V1 flag set, and the routed Codex hook output carrying the acceptance check that confirms artifacts, edit diffs and cited evidence before relay. No live check establishes that Claude or Codex roots answer inline. No live child-brief delivery, quality, equivalence, or savings result is established. |
| Full allow/deny tool-permission matrix | Not covered; onboarding/trust uses actual TUI choices |
| Desktop Codex app, Isaac itself, auto-upgrades | Not covered by command forwarding or pinned-version tests. Codex desktop's shared-config catalog pointer (repeat configure and a user-owned pointer) is covered by `integration/test_ug_configure_codex_desktop.py`; GUI inference, local skill execution and MCP web-search invocation on macOS and Windows by `integration/test_ug_codex_desktop_macos.py` and `integration/test_ug_codex_desktop_windows.py`; UC skill downloads through the desktop, connector browser sign-in, desktop tracing and Linux GUI are not |
| Native macOS/Windows live TUI, managed settings, resize/signals | Windows fresh-install, CLI, local helpers, and the Claude headless gateway journey run in required lanes; Codex Windows CI is blocked on npm proxy access. Live PTY/TUI, managed settings, and signal behavior still need separate platform implementation and coverage |
| Other agents | Live scope is Claude Code and Codex, plus two required OpenCode headless cases. OpenCode and Kilo provider journey via TUI: not covered. Kilo has no live journey |
| OpenCode `--model` / `-m` | Unit/component tests cover raw CLI forwarding, configured model selection, launch arguments, rejection of unknown models before starting the native process, and the existing failure when no default model is available. Live: `test_ug_opencode_headless_gpt_model` passes `--model` with a GPT model; `-m` and other providers have no live journey |

See [integration/README.md](integration/README.md) for commands, CI, artifacts,
and reproduction. Follow [AGENTS.md](AGENTS.md) and [CLAUDE.md](CLAUDE.md) when
adding, modifying, or removing tests. The ordinary suite enforces both the
no-mocking boundary and the Scenario/Expected docstring format.

Hidden subagent-model display has component coverage for Claude/Codex verification
notices, restored native labels, missing-model warnings, and parallel streamed calls
that still route at launch. CUJ4's delegated journeys reject verification notices too;
its no-delegation status-band matrix omits the two blind presets, whose toggle behavior
is shared with the existing orchestration preset. These additions have no live run evidence.

Native launch-option component tests (`native_claude/test_mod.py`) check two real Claude
processes with different resolved routing baselines. Python cases cover Claude-specific presets,
unknown selectors, and absent versus empty flags. These checks do not establish gateway/TUI coverage.

The real session-control process call is covered by the live skill-toggle journeys;
native component tests stub the subagent routing process protocol. No component
check asserts that the launch paths withdraw the skills.
`native_claude/test_routing_resume.py` runs native commands and the real controls CLI
across separate Claude processes sharing one config directory. It checks OFF on the
same resumed conversation, no second feedback requirement, ON removing the saved OFF
choice, a fresh conversation retaining its launch default, and Auto ignoring the saved
ordinary-mode choice. These commands make no model requests and do not establish live
routed-child or terminal UI acceptance.
The TypeScript launch test also checks event/result forwarding. Separate cases cover
denied-write rollback, invalid request bodies, disabled launches, and body-merge validation;
no simulated subprocess success is used to claim toggle coverage.

`integration/test_ug_smart_routing_hooks.py` checks `smart_router_recipe_name` in its existing
Claude skill-toggle journeys. The recorder forwards to the real workspace, configured
through public `ug configure --workspace <recorder-url>` without hand-writing ug state.
Checkpoints and each calculation's unique marker correlate parent/child inference
requests to the launch, off, and back-on phases. All matched tool-capable inference payloads must carry the
launch recipe, `DISABLED`, then the launch recipe again, omit the recipe header, and reach non-empty HTTP 200
responses, with only the existing verified native compatibility retries accepted.
The expected launch recipe comes from the recorded routing request, so a default
recipe change does not require editing the test.
Local Claude mod confirmation replaces the old saved-control-file/assistant-turn wait;
Codex retains its CLI control-file checks. No extra TUI sessions or tasks are added.
Clear/reload, compaction, and denied-write rollback are not independently checked.
A native process check runs the real disabled routing CLI from Claude with inherited
launch flags; it makes no gateway request.

Subagent-routing failures have shared warning coverage in `test_codex_routing.py`;
the live hook journeys retain their routing assertions and include stderr when no
decision is returned. This diagnostic coverage does not prove routing service health.

Smart-routing scenarios use checked-in model menus assigned to the explicit CI
workspace. Codex uses one fixture (GPT-6 Sol / Luna) in both CI workspaces. Claude uses DeepSeek V4.1 Flash / Sonnet 5.5 / GLM 5.3 Flash / Sonnet 4.6.
Direct hook inputs share the US fixture; managed TUI inputs use their workspace's
fixture. No workspace is auto-selected or modified. All real routing, native notice,
audit correlation, and child completion assertions remain required.

Routing-toggle journeys wait for the child's own persisted assistant answer, in addition
to the parent answer. A parent reporting the expected value while the child is still
running cannot satisfy child completion. The wait is bounded and still fails on timeout.

Codex routing-display unit coverage accepts a generic child label only after the tagged
prompt and before the next prompt, requires the expected orchestration state, and
rejects stale or unrelated panels. Live audit correlation and child answers remain required.

After Codex compaction removes a prompt, display correlation may instead use the
native Spawned row immediately following the routing box. Unit checks reject later
answer text, intervening prompts, and nonadjacent or unrelated spawn rows.

Browser MCP review regressions check stale ACTIVE credentials wait for a changed credential
or an observed non-ACTIVE state, pending provisioning continues, and missing services fail
before browser launch even with a cached workspace ID. Polling bounds each HTTP call
by the remaining deadline and never reports success from a late response. These component tests control external boundaries
and do not establish live browser sign-in or endpoint availability.

Pre-browser credential reads retry transient HTTP/network failures twice before reporting failure.

Credential validation rejects malformed initial responses before browser launch and non-string
states during polling. The browser subprocess runs Python in isolated mode.

MCP review regressions cover bounded connector descriptions with a complete body list,
malformed upstream tool entries and slow metadata
discovery while unrelated replies continue. Failed metadata discovery retries naturally
on the next operation, without a cache or cooldown. These are component
checks, not native Cowork invocation or live provider sign-in.

`test_mcp_proxy.py` also runs the real SDK HTTP transport against a mock HTTP boundary
to check server-negotiated protocol headers, malformed negotiation, and preserved metadata.
Modern stdio envelopes supply per-request HTTP version/method/name headers without a
legacy initialize handshake. Header checks cover mixed-case stale overrides, invalid
metadata and safe name encoding. The real relay/backend/HTTP journeys in
`test_mcp_proxy_shared.py` exercise discovery and named tool/resource/prompt/event requests
with changing versions, foreign metadata, Unicode/control characters and literal encoding
sentinels. These local protocol checks do not establish a latest Desktop or gateway pass.

Proxy startup has component coverage in `test_mcp_proxy_cli.py`: both console-script
entry points bypass MCP and CLI imports, preserve saved workspace/profile/PAT
settings, accept explicit overrides, and report a missing workspace on stderr.
`test_mcp_proxy_shared.py` runs real relay and backend processes against a local
HTTP MCP peer. It covers concurrent startup, colliding request IDs, independent
sessions and headers, credential separation, one agent closing while another keeps
working, backend crash/restart, EOF/reset reconnect diagnostics, local authentication,
idle shutdown, and live login diagnostics with native line endings. It also replays the
gateway's error shapes: a 401 sign-in challenge on `initialize` reaches the agent as its
-32006 error with the sign-in URL, and a 403 denial of a notification leaves the session
serving the next request's in-band -32007 error. CI runs these on the locked mcp 2.x, which
already reads such bodies; `test_mcp_proxy.py` pins what mcp 1.x reads (it raises on the HTTP
status before reading the body) through the client class `_run` hands the SDK. With
`UCODE_RELAYED_PROXY_DIAGNOSTICS=1`, timestamped transport diagnostics use generated proxy-connection
and request IDs and record only phases, status and error type, never credentials or request contents.
A bounded queue drops and counts excess events without blocking the relay; `transport.log` retains at
most one size-capped backup while existing `backend.log` stderr is unchanged. Multi-workspace
selectors use separate backends, and session headers reach authentication worker threads without
changing another session's headers.
Credential resolution is replaced only in the PAT provider component
check. On Windows, an observer uses the native console and window APIs to verify
the actual backend has no visible console window, then the client completes a tool call.
Isolated Python environments run with `pythonw.exe` present and absent. The backend
keeps `python.exe` and a hidden console so auth subprocesses inherit it. A real external
bearer command supplies fresh credentials for repeated tool calls and records its
own console visibility; every observed auth subprocess must also have no visible window.
The external bearer path also has cross-platform process coverage.
These tests do not establish live gateway or Desktop GUI coverage.

Desktop connector component checks cover `toolSearchEnabled: true`, native stdio registration,
removal of plugin MCP declarations on repeated setup, preserved skills/hooks, registration before
the first Cowork session, last-connector removal, and profile rollback on plugin failure.
CLI configure regressions retain native connectors after discovery errors or rate limits,
apply replacements/removals despite failed skill downloads, and keep connector fallback
scoped to the same workspace, including workspace selector headers.
Missing, malformed, and other-workspace profiles leave plugin setup untouched.
Installed-CLI Desktop journeys read MCP commands from `managedMcpServers` and require the
installed plugin to contain no duplicate servers. Reconfigure comparisons include connectors
added through `ug mcp add`, while retaining the original model/authentication-field assertions.
These checks do not prove Desktop GUI
tool search, reduced context usage, or native connector consent.

### Routing explanation coverage

The decision-audit writer omits task text and explanations when task-text logging is
disabled, retaining the task digest and length. Codex passes that privacy setting;
Claude's session log retains its existing bounded preview. These choices never
change the selected model. The existing `/smart-router logs`
detail validates session and tool-call identity, the routed model, and the exact offered
catalog before displaying comparisons. Native tests cover malformed and oversized
metadata, dotted and gateway-wrapped model IDs, per-model selection, optional numeric
estimates, and the default-hidden estimates control. Invalid explanation data leaves the
selected route and rationale visible. These checks do not establish deployed-service
explanation availability. See the Claude mod guide for the optional service response
contract.

The Claude `/smart-router logs` pane and Codex table decode Claude Desktop's numeric model
aliases and Claude's legacy gateway aliases for display. Cowork Markdown logs use the same
`display_model` and profile `labelOverride` names as the delegated-task display, including
candidate labels when available, with the normal `system.ai.` display prefix removed; older
records and candidates without labels fall back to decoded model names. Decision IDs remain
stored as routing IDs, and malformed aliases remain
unchanged. Component checks cover overview rows, selected-model details, candidates, and
Codex/Cowork output; they do not establish native Desktop or terminal rendering.

Routed child identity regressions cover model-visible launch context, original-result
preservation, reversed parallel completion, missing model information, denied/failed
spawns, and native role menus. Native auto-mode tests verify both foreground and
background Agent calls deliver the host-reported model to the parent's next request
while preserving reviewed inputs and denials.

`ucode.agents.model_sources` owns schema/provider wildcard dispatch and provider-ID qualification.
`ty` checks the schema catalog callbacks registered in `SCHEMA_MODEL_CATALOGS`.
Copilot schema wildcards use UC model-service entries and the existing Copilot catalog builder,
which includes Claude, GPT, and supported open models while filtering incompatible APIs.
Component tests cover Claude MPS picker labels, Codex MPS labels with dotted versions,
and mixed hosted/provider wildcard models reaching Copilot's registry with their full IDs,
wire APIs and Claude limits. Provider wildcard checks also cover by-tool catalog selection:
Claude expands from the Anthropic catalog and Codex from the Codex catalog whatever the
service's provider type, while other tools keep provider-based selection.
These checks use controlled discovery responses.
Claude picker description checks cover static and discovered gateway aliases with seven- and
eight-digit hashes, clean fallback descriptions, preserved explicit descriptions, request IDs and
context hints. Shared unwrapping checks leave malformed aliases unchanged. Native TUI rendering
is not covered by these component checks.
Machine-wide runs from a published configuration write the expanded models into Claude's
`availableModels`, picker rows and family pins and into Codex's catalog. They leave out a
wildcard with no models for an agent and fail closed when a wildcard can't be fetched or the
sources expand to nothing (`test_published_agent_config.py`). Launch fallback,
workspace-cache isolation, and per-user wildcard configure failures lack dedicated
component coverage. CUJ9 collects 23 installed-agent cases for mixed sources, qualified MPS
inference, and native Claude/Codex savings reports. Smart routing is expected for Claude Code
and Codex; the workspace must add the Codex Sol source and enable Codex routing before these
expectations pass. Tests validate the published configuration without a local artifact. Claude
and Codex use custom defaults, while Copilot uses hosted `system.ai.gpt-6-luna`.
20 of the 23 cases are active; the three
`test_sources_copilot_inference_on_each_source_model` cases are skipped (gap) pending
investigation (AIGTWY-5588) of a gateway 400 on `mlflow/v1/responses` for the
provider-service GPT luna model. These are implemented assertions, not a live pass. See the
[CUJ9 prerequisites and run command](e2e_cuj/README.md#model-sources-in-cuj9).

Copilot CLI registry label checks cover human-readable labels for qualified catalog models,
duplicate-label fallback to exact IDs, and unchanged wire identity. Direct-provider target names
remain raw so regional target distinctions are preserved. Native picker and inference validation
remain separate from these component checks.

Configure loading indicators: skill download component coverage verifies the shared spinner
starts before bundle requests and reports completed/total downloads. MCP and skill
reconciliation behavior retains existing component coverage; terminal appearance is not an E2E claim.

## Security scan rollout

1. Merge producer PR [#1653](https://github.com/databricks/unity-gateway/pull/1653)
   first. Update a PR to obtain the `CI #<PR>` run name and verify a real
   `workflow_run` scan using that CI request ID, its PR head SHA and policy from main.
   GitHub cannot start this producer until it exists on the default branch.
2. Land the consumers in [#1629](https://github.com/databricks/unity-gateway/pull/1629).
   An org administrator must require `.github/workflows/security-gate.yml` from
   `databricks/unity-gateway` at protected `refs/heads/main` using a **required-workflow
   ruleset**, not just a required check name. Keep the existing `test`/`e2e` checks.
   In organization **Settings → Rules → Rulesets**, target this repository and `main`,
   select **Require workflows to pass before merging**, and choose that repository,
   workflow path and ref. Limit bypass actors. Validate on a temporary branch first
   as described below, then activate on main and verify the effective branch rules
   include a `workflows` rule. A required workflow blocks merging; runner restrictions
   separately control which definitions can execute on the protected pool.
3. Restrict each managed runner group to approved workflow definitions at trusted refs.
   IT controls the shared small public-repo pool and restricts it to allowed workflow
   definitions. This repository cannot enforce which workflows in other repositories use
   the pool. The allowlist includes these Unity Gateway definitions:
   `databricks/unity-gateway/.github/workflows/security-scan.yml@refs/heads/main`,
   `databricks/unity-gateway/.github/workflows/security-gate.yml@refs/heads/main`, and
   `databricks/unity-gateway/.github/workflows/remove-ready-to-approve-on-push.yml@refs/heads/main`.
   They run the API-only scan resolver, comment-triggered security gate, and approval
   invalidation. The PR-code scan and ordinary PR/merge-queue gates stay on GitHub-hosted
   runners. Authorized comments that run fork integration still need
   `fork-integration.yml@refs/heads/main` in the protected runner group.
   Audit and migrate protected jobs in `integration.yml`, `user-journey-test-required.yml`,
   `ug-review.yml` and `polly-review.yml` before restricting a shared runner group:
   PR-ref jobs would be denied by a main-only allowlist.
4. **Merge-queue validation blocks enforcement rollout.** On an admin-controlled
   validation branch with the intended rules, verify that a missing/failed PR scan
   prevents queue entry, and that updating an already queued PR invalidates its old
   entry and requires the new head's scan. Record the settings and run links before
   activating the required-workflow rule on main. Retain the `ALLGREEN` queue policy.
   Update or reopen existing PRs after activating the rule.

The gate currently skips scan polling on `merge_group`; it relies on GitHub's PR-level
queue admission and head-update invalidation. GitHub [documents admission after required
checks](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/configuring-pull-request-merges/managing-a-merge-queue),
but head-update invalidation and this required-workflow setup have **not been validated
live**. The SHA suffix in an observed queue ref was the base commit, not the PR head;
do not use it as scan evidence. Runner policy also remains unverified: the current
credentials received HTTP 403 from the org runner-groups API. These are open rollout
requirements, not guarantees supplied by the YAML or component tests.

Re-running CI reuses its original scan. A maintainer can apply
`skip-scan:<full 40-character head SHA>` for a reviewed commit, then re-run all scan jobs
to refresh labels and the failed CI jobs. Later pushes need a new waiver; the old generic
`skip-security-scan` label has no effect. Gates use the bounded polling schedule described
above, with up to 20 minutes of scheduled sleep and a 25-minute job budget. Rate-limited
responses remain pending according to the retry-after, exhausted-primary and secondary-limit
precedence above; a limit outlasting the gate still fails closed. A static scan does not replace
human authorization for credentialed integration.

TLS trust-store component coverage in `test_tls.py` checks precedence (`UG_TLS_TRUST_STORE`,
saved `tls_trust_store`, default `os`), warnings for unknown values, `truststore` injection
and removal, the `ug configure --tls-trust-store` save, `ug revert` cleanup, the certificate
failure hint, the uv environment `ug upgrade` uses, and that each process entry point applies the
choice. `test_tls_https.py` makes real requests from a fresh interpreter to a local HTTPS server
signed by a disposable CA (`tls_ca.py`), with urllib, httpx, `requests`, the Databricks SDK, and
ug's own client: an untrusted CA fails all five with an actionable reason in both modes;
`python` with `SSL_CERT_FILE` alone leaves `requests` and the SDK failing; adding
`REQUESTS_CA_BUNDLE` fixes them; and `os` verifies all five with the root only in the OS store.
That last case runs on Linux (the store is a CA bundle file) and on the Windows CI runner, which
adds the CA to the certificate store and sets `UG_TEST_OS_TRUSTED_CA_DIR`; it is skipped on macOS
and on a Windows machine without that variable. No test goes through a real TLS-inspection proxy,
and `ug upgrade` is not run against one.

## Smart Router startup validation

The check runs at every smart-routed Claude and Codex launch, except two. Launches with
`ISAAC_LAUNCH_MODE=omni` skip both the startup check and the toggle check until Omnigent shows the
result: the Claude and Codex launch tests check that no request is sent and the toggle check is not
wired. A `ug codex app-server` launch on POSIX skips the startup check, because exec replaces ug
before the background check can finish; on Windows ug waits on the app server and the check runs.
The app-server launch test covers both platforms. `test_route_validation.py` covers the background
check against a loopback Smart Router, so the real HTTP transport runs: an
unsupported model list turns routing off for the session. Every other failure turns it off with a
recorded reason: HTTP errors other than 404, timeouts, unreachable hosts, malformed or unexpected
responses, and exceptions; a result past the 10 s deadline counts as a timeout, recorded at the
deadline, and a late transport result cannot overwrite it. Each case checks its error metric. Local
pooled HTTP/HTTPS tests check combined DNS/TCP, TLS and response-header timing plus request IDs;
urllib HTTPS records transport and request ID without phase timings. These do not prove which phase
caused a live timeout. The unchanged user-facing timeout reason is separate from safe diagnostics,
which terminal artifacts retain before the temporary session is removed. Malformed records are
reported without masking test failures.
The Codex back-on journey also records upstream connection, TLS and response-header phase events
from its forwarding recorder without recording request bodies or credentials.
Only HTTP 404 (the flag-off answer) leaves routing on silently. Result-write failures are isolated.
The `/smart-router on`
check turns routing on only for a supported list or a 404; an unsupported list or a failed check
keeps it off and records a logs row. The smart-routing launch tests cover the resolved Claude and
Codex model/harness list and provider; the Codex test checks them at the HTTP call. The Codex toggle uses the same verdict and is covered in
`test_smart_router_feedback.py`; its footer shows the warning and hint in `test_codex_statusline.py`,
and `test_codex_smart_routing_v2.py` checks the check is wired even when the first prompt is not routed.
Claude's native mod tests cover the band hold, the result handling, the unsupported and
validation-failed warnings and their one-turn hide, the failed logs row and detail, the 11 s fallback,
and the two transcript log lines (`Smart Router is off` and the warning) logged only when
`ISAAC_LAUNCH_MODE=omni`, which Omnigent will read to show routing off. ug does not send those
launches a check yet, so these mod tests drive the result directly.
The Claude and Codex back-on TUI journeys in `tests/integration/test_ug_smart_routing_hooks.py` check
the live validate request that turning routing on sends (HTTP 200, `is_supported: true`), and CUJ 4
checks the live startup request for both agents. These component tests
do not establish live Gateway or classifier compatibility.

`skip-security-scan` label has no effect. Gates poll every two minutes for up to 20 minutes
(with a 25-minute job budget). Public API limits still
fail closed; retry after the reported quota reset. A static scan does not replace human
authorization for credentialed integration.

Native Windows global deployment validation (separate test branch):
[run 42948740241](https://github.com/databricks/unity-gateway/actions/runs/42948740241)
passed public configure/reconfigure, standard-user read/execute and write denial,
provisioning-credential rejection, connector/tracing withdrawal, locked-file failure/retry,
and revert with unrelated policy/profile preservation. Live consuming-user OAuth, global
UI inference, and MCP calls/deduplication are not covered by this deployment test.

Windows Desktop MDM component tests also cover fresh setup and managed-to-unmanaged
refresh without workspace configuration, including the feature-disabled response. They
assert discovered Claude models, removal of obsolete managed connectors/tracing/hooks,
retained connectors for unrestricted managed configs, and preserved policy on fetch errors
or explicit Claude exclusion. This additional coverage is not a native Windows UI run.

## Smart Routing savings

Request-log tests check per-response endpoint prices against cumulative totals, including
sub-cent GLM costs, cache TTL splits, unrouted children and negative savings. Native
component tests cover completion ages, precise amounts, history retention through resume,
the 200-row limit without reducing totals, out-of-order completion timestamps, and
fresh history after clear. Missing older
history is labeled rather than reconstructed from totals. These are component checks,
not a live request-log demonstration.
Native startup checks verify resolved model aliases and an empty, complete request
history without rejecting additive snapshot metadata.
A full request log retains each distinct response in a bounded, scrollable pane.
Untimed rows cannot crowd out new responses; malformed zero-token history rows
mark the history incomplete without changing valid session totals.

Native savings component tests cover the on-demand `/smart-router usage` pane, its savings and
extra-cost colors, actual and baseline gateway cost totals, per-model costs and token
counts, and Claude's cached context figures without token-count requests. Session elapsed
uses the native start time across resume and clear; missing, invalid or future start times
are omitted. Missing, invalid or denied native context leaves savings available. The pane
shows both cost totals only while the estimate is reliable. Its labeled U button opens
Claude's built-in Usage screen even if closing the pane is denied. Direct `/usage`
keeps its original arguments and response when savings are available.
`test_smart_routing_savings.py` checks that grouped model costs sum to the same
actual total used for savings, including an unrouted child's unchanged baseline.
Fresh sessions open the pane before the first task and populate it after a response
is priced. Incomplete, expired and pending data keep the pane available without dollar
amounts. Unreadable controls produce an unavailable message that points to `/usage`;
denied or unplaced panes identify a panel-opening failure. A missing pricer opens no pane
and performs no pricing or writes. With the routing band hidden, mounting or redrawing
without an estimate reads no session controls.
The new command leaves routing controls unchanged and works in Auto mode. Clear closes the pane and
cannot show the previous session's total. Opening the command does not save or reprice
usage; missing or malformed breakdowns cannot display dollar amounts. Native placement and
keyboard navigation need separate TUI validation.
Routing-off launches retain native Usage; `/smart-router usage` reports that estimates are
not enabled and keeps the optional session link. These launches write no usage or metadata.
Native and file-based off toggles close an open pane, including after prices expire, and
suppress its routing content even if closing is denied. After an enabled launch, an off
turn retains baseline metadata but records no token usage; its usage command reports an
unavailable estimate. Re-enabling routing restores the pane on the next `/smart-router usage`,
with amounts only while its estimate is valid.
If closing is denied while opening native Usage, the pane keeps watching for routing
off after its estimate expires, even with the prompt hidden.
Denied-close cases cover native Usage navigation, unavailable and unplaced panes,
session end and routing toggles with an expired estimate and hidden prompt.
Clear and resume also complete while an optional pane close remains pending.
Launch options are checked against the native declared defaults.

Fixtures assert that savings amounts appear only in the requested Usage pane:
accepted estimates and legacy reader acknowledgements cannot show an amount above
the prompt, and routing confirmations and warnings remain visible. The shared web
publication keeps its expiry, session/activation identity, pending state and completed
background updates, with `compact:false` to suppress older terminal readers. Off/on,
resume, failed saves and clear still isolate the accounting. Ordinary tool-loop steps
save and price once at the turn boundary; background completions can trigger later
saves until the next main turn. `test_claude_statusline.py` covers older launchers
and per-session controls selected by the statusline payload. These component checks
use controlled responses and do not establish a live UI pass.

For the native custom-main journey, see
[Custom-model usage in CUJ7](e2e_cuj/README.md#custom-model-usage-in-cuj7).
`test_cuj_evidence.py` retains its report negative controls through the shared reader.
Its offline HTML and invalid UTF-8 cases verify that CUJ accounting diagnostics
retain non-JSON gateway errors alongside native usage without waiting for unfinished requests.
CUJ4 and CUJ7 share decision, routing-response and served-child correlation. Offline
checks reject missing routes and bad later responses or selections after an earlier success.
CUJ7 uses the existing native-retry reader for both parent and child inference.

`test_codex_savings.py` covers native response usage, cached input, hosted GPT base
cache-write pricing (including native `gpt-6.1-sol` aliases), unknown cache-write
suppression, missing served models with positive cache writes, reasoning output,
deduplication, routed/unrouted child attribution through both v2 activity and legacy
collaboration receipts, disabled turns, first-prompt baselines,
nested spawns, model changes while children run, extra cost, workspace/session isolation,
absent child events, cold-resume suppression, malformed snapshots, recovery after
collector startup failures, footer write failures and queue overflow, delayed controls
reads, missing/expired rates, and reuse of workspace prices across app-server launches with a
partial cache miss. Unpriced services are cached per workspace until expiry; failed fetches are not.
App-server and interactive prompt-route launches bound their wait for endpoint rates.
Controlled-clock checks cover both paths and multiple custom sources.
`test_claude_smart_routing_v2.py` also checks that rates arriving after the launch stops
waiting still populate both price caches and clear the temporary failure stamp.
Trickling rates can outlast socket timeouts; a separate launch bound keeps the app-server
wait bounded. Failed rate requests remain retryable. A rates outage keeps fresh cached
source prices without resetting their expiry; a successful query can replace them.
Early child events retain their original baseline, event time and
controls until native parentage and the hook receipt arrive, including errors while
routing is enabled, disabled or unknown. Cases cover nested model mismatches from
thread starts and settings received before a child turn and its late receipt.
Conflicting replay suppresses both the footer and usage report through repeated
receipts; matching replay retains exact costs. Synthetic compaction cases cover mixed and
compaction-only turns, matching and conflicting replays, failed turns and missing item completion.
The native compaction event ordering remains unverified. Unrouted children and session isolation
are also covered. Events carrying only metadata from unknown threads stay buffered
without hiding known totals in the footer or usage report; received usage still
requires attribution. Non-spawn activity and collaboration items are discarded before
queueing; repeated updates from an untracked thread cannot exhaust the deferred buffer.
Spawn, model and compaction metadata remain available for later accounting.
Buffer overflow preserves prior
savings when only disabled usage was lost. Losing model or parentage metadata, or an
enabled or unknown-state event, suppresses existing estimates. Pending session-start
requests survive either case, and fully observed work after disabled-usage-only overflow
remains priceable.
Asynchronous footer polls retry transient read-sharing errors
within their unchanged four-second deadline, preserve persistent permission errors, and still fail
invalid JSON immediately. Fresh-session checks use one polled snapshot for both identity and values.
Collector tests join their background worker before fixture teardown releases the shared locks.

`test_codex_savings.py` checks that hosted, custom-service and MPS sources use only their
own endpoint rates without metadata lookups, including equivalent response spellings. An empty or
omitted query answer hides an estimate; a rates outage, including HTTP 404, preserves fresh
cached prices. Old cached hosted-alias prices are ignored. Controlled fake HTTP responses cover these cases; they do not
establish live endpoint behavior.
Native GPT and Claude IDs with numeric dotted versions match their hosted prices while
custom namespaces, including numeric schemas and names, retain distinct prices and costs.
Native cost checks keep custom namespaces such as `glm-5.3.1-flash` separate from the
hosted service `system.ai.glm-5-3-1-flash`, even when their prices differ.
Older caches with ambiguous numeric keys are discarded before refreshing prices.
Unsplit cache writes take the source's own rate from its endpoint rates: the 1-hour rate when it
publishes one, otherwise the 5-minute rate. Native Codex Responses writes carry no TTL, so they
always bill at the 5-minute rate. Explicit TTL splits keep their per-TTL rates, and a source
without the rate for the class used leaves the estimate unavailable. These rules hold for hosted,
custom-service and MPS sources alike; no model name decides them.
`test_smart_routing_savings.py` and `test_codex_savings.py` cover this, including the CI
`codex_decoy` snapshot shape.

`test_codex_smart_routing_v2.py` covers launch lifecycle cases with explicit custom
`--model` and `-m` values in the asynchronous price refresh without adding them to
the foreground catalog lookup.

`test_codex_metadata.py` checks registered hook receipts, opt-in raw events,
preserved native subscriptions, colliding server-request IDs, invalid startup requests
and continued forwarding while accounting or its controls read stalls. Auto coverage retains
real served/baseline models and prices GPT cache writes while the TUI displays Auto,
including a delayed accounting worker. Routing-off cases cover each native subscription
while accounting is inactive.
`test_codex_statusline.py` checks savings/extra-cost colors, amounts and percentages,
including the main-model comparison label,
warning priority, toggles, expiry, wrong-thread suppression and a validation update
during rendering. These checks use controlled native events; they do not establish
live Codex savings or Windows rendering coverage.

`$smart-router usage` has component coverage through the native `ug_smart_router`
tool, including an Auto session with real model identities behind its display alias.
It reports completed turns while excluding only the requesting root turn, keeps
the footer suppressed during that turn, and leaves routing controls unchanged.
Tests cover exact cached pricing, per-response costs, bounded history with retained
totals, extra cost, wrong-root rejection, and disabled, pending, incomplete,
expired and cold-resumed accounting. A fresh report shows an empty state without
prices, then numeric costs after completion; pending children or incomplete usage
cannot produce that empty state. The report path makes no model or price-refresh
calls. A concurrency regression checks that on/off commands, including the required
off feedback, complete while a usage report is held pending, and that the report
does not undo the changed routing state. Collector tests cover report-only failures
without footer loss and successful reports after recovery. Failed saves suppress
otherwise-valid completed usage until persistence recovers; the interposer case
also completes the usage turn and checks that the footer returns. Root-only history
and worker cases run once because they do not exercise collaboration protocols.
A native Codex skill invocation with live model calls remains unverified.

CUJ4 runs the complete correlated parent/child file-task journey across the routing
presets for Claude and Codex, and uses Auto for both picker journeys. Only the current
default preset checks usage. Claude first opens an empty usage pane and verifies that the
command makes no inference request. After the child and parent complete, the pane must
show numeric actual/baseline costs, savings, request history and the native Usage button.
Request rows must name the routed models, and the report must show zero savings when
routing keeps the main model. The check reads the pane independently so transcript model
names cannot satisfy it. Codex invokes `$smart-router usage` before and after the tasks,
requiring new native tool results and a completed answer reproducing each report. The
first report has no dollar amounts; the second has costs, savings, requests and routed-model
usage. The command is model-mediated and excludes its current turn. Codex requires a footer
estimate only when routing changed a model.
Offline negative controls reject the old Claude
banner, quoted panes at a prompt, missing routed models, false savings for unchanged
models, incomplete reports and malformed amounts. The journey retains native ANSI
output, screens and model evidence per preset before exit. Live CI
remains required; these assertions do not establish a billing-reconciliation result.

Config tests preserve model blinding and legacy defaults,
and cover the Claude-only Auto savings preset and explicit-version precedence.
Launch tests check the reused token/model list, non-GPT aliases, dotted `system.ai`
service names, workspace-scoped per-launch prices, exit cleanup and durable per-session totals.
First-prompt and subagent-only launches clear inherited estimates from the child process
without putting them in settings that native model saves reapply, and restore the
parent's environment; routed launches receive a status-line receipt path.
Late price/validation results cannot
recreate removed launch files. Snapshot tests cover 30-day inactivity retention,
workspace isolation and write/cleanup failures. Windows read-denial cases preserve
the validation result reader's three-second deadline and persistent-failure signal.
These are component checks; they do not establish new live gateway or video evidence.

Native savings fixtures cover per-model Auto aliases, saved static-catalog baselines,
and changing the static main model away and back between requests. They also preserve
routing OFF across native toggles and rollback, version-aware baseline flags on resume,
and visible toggle confirmations and warnings over cached estimates. The malformed-count
component matrix runs the real pricer entry point in-process; separate subprocess cases
retain CLI and snapshot-preservation coverage. Native plugin checks use controlled responses,
not live model calls. Snapshot loading preserves totals within the 30-day inactivity window
and starts new accounting after expiry. Unreadable timestamps leave the snapshot untouched
and hide savings. Real native exit/resume fixtures cover recent and expired files, including
expiry after routing OFF. Pytest schedules every native mod test file as a separate case;
each native invocation retains its 30-second deadline and full timeout diagnostics.
The savings fixture also covers a routed child's first response finishing OFF, followed
by snapshot restoration and native resume on a different model. It excludes the OFF
usage and prevents attribution from leaking into another session. Launch component
tests inject optional price-worker construction/start failures and verify preserved
cache bytes and fallback telemetry. Snapshot checks distinguish durable pending work
from malformed pending counts and incomplete pricing.
The returned-usage matrix exercises the shared token validator; stored-snapshot
cases cover rejection without overwriting saved totals. Clear, same-session resume,
and cross-session resume each retain pending-save and pending-price coverage.

## CUJ2 request matching

CUJ2 greeting and first-prompt routing checks correlate the exact tool-capable task
request before following a successful retry. Session-title traffic repeating the
marker cannot satisfy model/provider checks. The shared matcher has component
coverage in `test_cuj_evidence.py`; a live CUJ run is still required.
Copilot's CUJ2 MPS, CUJ3 catalog and CUJ9 model-source file tasks accept the native `thinking.block_binding` rejection
only when the retry removes that field alone and reaches a nonempty HTTP 200. Component
checks reject missing/failed retries and changes to the model, task, tools, effort or budget;
the file answer, native model and existing provider/model assertions remain required.
The same component cases exercise CUJ9's task matcher and reject retries from another context;
interleaved system/metadata contexts cannot replace the task's verified retry.

`test_managed_resolve.py` and `test_published_agent_config.py` cover `ug configure` (without
`--global`) with agent native settings pass-through (`agent_native_config`): new Claude values
override legacy values without mutating input; Codex defaults and requirements reach separate
system files through the real writer; refresh, withdrawal, revert, reserved gateway keys, null
values, failed privileged writes, and MDM/user/platform exclusions are checked with the privileged
filesystem boundary replaced. Live validation on a clean Linux host is separate.

Desktop custom-service aliases have component coverage for static and schema sources,
neutral/GPT/Claude-like names, literal brackets and Unicode, reconfigure, allowlist order
and duplicates, raw fallback when alias support is absent, and macOS/Windows MDM output.
CUJ3 checks numeric custom-service IDs in the complete generated Desktop profile while
retaining legacy CLI catalog/picker expectations. Shared CLI alias behavior remains covered
separately. New native custom-service GUI coverage
has not been executed; installed-CLI ordinary/streamed inference is a separate journey.

Custom Desktop alias ordering coverage includes a static list with a duplicate Claude-named
custom service before and after a different schema first advertises support. Every duplicate
must use the same numeric ID without changing selected models or their order.
Schema-only capability coverage also selects a single Claude-named custom service through a
static list, including both MDM formats. An unselected sibling can advertise support without
being added to the allowlist; absent support still preserves raw IDs.

## TLS connection recovery

Offline transport checks cover provider-listing GET recovery through the shared retry helper
and independent catalog GET recovery from SSL EOF, including response reads. HTTP rejections,
invalid catalog responses, and other catalog transport errors still fail.
`test_gateway_proxy.py` covers bounded connect retries, unchanged forwarded credentials,
post-send failures, and Gemini keepalives through a failed connection attempt.
`test_mcp_web_search.py` exercises real urllib request framing with controlled socket boundaries:
TLS/refused-connect recovery sends one POST, while write/read EOF, resets, certificate failures,
and HTTP errors never replay it. Proxy selection/bypass and restored response timeouts remain
covered; `test_mcp_web_search_concurrency.py` retains dispatch/cancellation coverage.
These checks do not establish live staging recovery or native MCP proxy retry coverage.

Codex Desktop model-service component coverage exercises the existing subscription relay,
static/schema catalogs, preservation of managed authentication, tracing and reconfigure/revert.
Failed schema refreshes preserve the installed relay, catalog and authentication settings;
token, discovery and validation failures are followed by a successful retry.
Native-settings coverage also checks that a Desktop schema relay keeps configured requirements
without adding a provider lock that would override subscription authentication.
Reconfigure replaces the earlier credential-export setting; the separate exporter and its
capability probe have been removed. No live Desktop inference is claimed by these checks.

macOS Cowork local-command component cases cover window loss after a validated receipt during
a recorded VM reinstall, both immediately and while waiting for rendered output. Original-task
reopen is bounded to once without command replay; invalid output, inference, unrelated errors
and repeated loss still fail. Native macOS verification is outstanding.

Desktop startup/cleanup follow-up component coverage checks delayed sidebar transitions under
startup deadlines, separate warm-up completion time, snapshot polling before relaunch,
bounded setup-only relaunch without replaying functional work, fail-closed UI retries with
rotated/unreadable/oversized evidence, legitimate missing-log recovery, and correlated
failed-check quarantine handling at finalization. Missing shutdown markers after healthy stops,
passed-check crashes and cleanup/evidence
failures remain fatal. PAT tests cover safe phase diagnostics, the parent timeout budget, and
DNS-only creation retries; quarantine/workflow contracts distinguish unavailable lists from
valid empty lists and bound independent cleanup steps. These Linux component checks do not
establish native macOS recovery or identify the observed PAT timeout's network cause.

## Cloud Sandbox launcher

`tests/test_cloud.py` is component coverage for `ug cloud` and does not establish live inference.
`tests/test_cloud_saved.py` covers `ucode.cloud_saved` on its own: the in-Sandbox bookmark
writer, its native-title handling, process-bound Codex discovery, concurrent attempts, and its
workspace client's use of the mounted credential. Terminal tests cover attempt and boot identity,
parent exit and a real tmux pane closing after its agent exits.
On Linux hosts with tmux, a real terminal test closes the input pipe, reattaches to the same
process, and verifies the screen, input, and agent exit code. The launcher tests also cover
reopening a saved conversation after exit, rejecting extra arguments on live reattach, and
refusing to relaunch on a failed terminal probe and failing closed when a terminal vanished
without an exit record. A new shortcut that is dropped with its deleted Sandbox restores the one it
replaced. If tmux, python3 (3.6 or newer), terminfo for screen-256color, or a home directory
of 36 characters or fewer is unavailable, fresh launches warn and use the original `script`
terminal. Exact claimed resumes instead refuse to launch, and competing tmux launches cannot
replace the winner's attempt. If an assigned terminal's records cannot be written, it refuses
the launch rather than risking a duplicate writer. When used, the fallback records its exit so a later resume can reopen the transcript.
An unknown client TERM is replaced by xterm-256color.
The session picker tests cover discovery from an empty client cache, stale and invalid
metadata, legacy cache scoping, duplicate IDs across Sandboxes, partial SSH failures, live
Claude Code and Codex titles, renames, title redaction, duplicate titles, directory filters,
cancellation and a terminal exiting during selection. The real terminal test also discovers
the detached session without a local record and transfers a connected client while another
terminal stays attached. Search matches a full title that display clips, an unreachable
Sandbox offers the local shortcut instead of blocking it, and bare resume orders shortcuts by
their real launch times, falling back to file time. Bare resume falls back to the latest local shortcut only on an empty
list, never on cancellation or a failed lookup.
The saved-session tests also cover one listing per conversation across terminals, one terminal
per Sandbox generation and conversation, restart races (a lost start waits; quota, permission and
other refusals remain errors even when another start succeeds), exact Codex IDs kept by the
printed shortcut, a missing project directory, a bookmark
client bound to the mounted credential under conflicting ambient settings, and a bounded listing
whose timed-out CLI workers do not hold process exit. Explicit live resumes point to the picker,
while failed saved-shortcut lookups preserve the underlying error.
Saved session coverage includes cancellation without starting compute, restarting a selected
Sandbox, exact conversation IDs for both agents, missing history, reused Sandbox names,
title redaction, workspace access errors, concurrent exports, cleanup after confirmed deletion,
live session deduplication and capability detection. Terminal wrapper checks cover start and exit writes without changing agent hooks.
It checks that new interactive sessions request persistent homes by default, that
`--ephemeral` and `UG_CLOUD_EPHEMERAL=1` opt out, that one-off tasks use
ephemeral storage, and that custom images preserve the same storage policy and idle timeout.
Every create posts an explicit `persistence_enabled` (checked on the real request body, including
headless launches). A service refusal of persistent storage for an ineligible workspace is
matched on the service's own eligibility messages or its error code plus a persistence mention: the launch retries once as ephemeral with a
visible warning, while other create errors (unknown field, transient eligibility check, timeouts)
never fall back and an `--ephemeral` request is never retried. A timed-out or interrupted ephemeral
retry reconciles and deletes a created Sandbox. The storage notice retains the selected ug version
and gives the deletion command. `--ephemeral` is refused with `--id` and `resume` on the command line
and ignored from `UG_CLOUD_EPHEMERAL`. A PENDING Sandbox is waited on until Running with no remote
command beforehand; the sleep and each status poll are bounded by the startup deadline. Status-poll
failures are tolerated twice, the third consecutive one surfaces, and a success resets the count.
The stopped, timeout and poll-failure cleanup tests run headless (`-p hi`) only. Resume finds the Claude transcript under a custom
`CLAUDE_CONFIG_DIR`.
The session picker tests cover discovery from an empty client cache, stale and invalid
metadata, legacy cache scoping, duplicate IDs across Sandboxes, partial SSH failures, live
Claude Code and Codex titles, renames, title redaction, duplicate titles, directory filters,
cancellation and a terminal exiting during selection. The real terminal test also discovers
the detached session without a local record and transfers a connected client while another
terminal stays attached. Search matches a full title that display clips, an unreachable
Sandbox offers the local shortcut instead of blocking it, and bare resume orders shortcuts by
their real launch times, falling back to file time. Bare resume falls back to the latest local shortcut only on an empty
list, never on cancellation or a failed lookup.
It drives a fake Databricks CLI, OpenSSH argv and remote ug in-process. The transport test
simulates OpenSSH joining argv with spaces and runs the remote command through a shell, so quoting
of prompts with spaces, quotes, `$` and newlines is checked by behavior. Covered: lifecycle (headless
Sandboxes created by a run are deleted on success, failure, Ctrl-C and SIGTERM/SIGHUP; reused
Sandboxes are never deleted; interactive setup failures before handoff delete only what the run
created); create timeouts reconciled by unique name; quota and redacted create errors; the Databricks
CLI version gate; SSH settings from `ssh -G` (ProxyCommand, host-key alias and strict checking kept,
host-key changes explained); remote auth repair limited to unconfigured Sandboxes; quiet remote
startup and the compatibility path for older images; resume scope and pointers (forks do not
overwrite them); normalized workspace comparisons in saved state and hints; and the option boundary
around `--` and nested-launch flags. Regressions cover a single complete timing summary for bare
`ug cloud` and shell tunnel failures remaining on stderr. `test_claude_launch_settings.py` covers
headless auto defaults with the bypass-availability flag, BOM-prefixed permission settings, and
unreadable native settings. `tests/cloud_live.py` is the opt-in live driver, and `tests/cloud_integration/` the opt-in live pytest
suite (see its README). Neither is run by the unit suite; these cases do not establish live Sandbox or
native Claude behavior.

`test_codex_routing.py` covers throttle-only route-selection retries, fallback without
retry for other HTTP statuses, and a fake-clock check that HTTP retries receive only
the timeout left after earlier attempts and backoff. These are component checks.
Revision capability coverage checks the new preset grid and routed effort read from the launch revision record. Record tests cover round trips, empty and missing records, scoped fallback, and write failures. An unknown selector keeps the legacy effort answer, a session's explicit effort off beats a capable revision for both agents, and a non-capable revision's hook output carries no effort field.
`test_attachment_context_routing.py` covers the attachment payload's revision gate, the exported-off, session-control-off and unreadable-controls privacy opt-outs on the Claude and Codex spawn hooks, the legacy no-selector opt-in, and the resolver's time coming out of the join budget.
`test_smart_routing_config.py` covers the retired flag's notices, each shown once per notice kind (opt-out or retired) through a state-dir marker.
`test_cowork_plugin.py` covers the Cowork attachment opt-out persisting across a routing-off rewrite and a revert removing it.


Tail focus adds fixed `tail-v1` as another single final-window alternative. The
accepted public getter clips showed exact `p.u=e=>"assets/async/"+e+"."+({`, while
prior accepted member-source facts showed `})[e]+".css",`. Neither established the
complete getter, target map association, JS suffix or filename. `tail-v1` reuses
the existing full-entry unique HEAD probe numerically, without reading a getter
window first. Only after unchanged candidate/key/member-span/old ambiguity/read/
LAST-slot/current-map gates does it verify that exact31B prefix at the HEAD and
add ONE literal `})[e]` matching pass over the ENTIRE suffix after its opener.
All earlier occurrences count; none are skipped to choose a later/nearest hit.

Each raw5B token gets at most7 scalar checks against immediate exact `+".css"`:
full match is known_css_shape, first mismatch OTHER, boundary while still matching
unclassified. Complete inventory/classification and EXACTLY ONE OTHER are required.
Only then test opener_end<=key_span_start and key_span_end<=candidate_start. An
early OTHER plus a later one stays ambiguous; a unique pre-key OTHER refuses.
Ordering is numeric eligibility/provenance only, never map membership. CSS
exclusion is lexical, not proof of a CSS resolver or correct getter closure;
comments/strings/nesting/shadowing and unrelated later lookups can mimic shapes.
Exact CSS-shaped exclusion can itself omit relevant source. Alternate quotes/
whitespace become OTHER; escaped/spaced/other-index/hoisted/static/literal/ternary
forms can be omitted. No body/brace/string/value/filename parser or .js selector.
Cached immutable Rspack9e2b13c9bbd4242fd6cfcff5a67543c2f89ebca8 generator references
cited above document variants, not pinned compiler/options or this query's
universality. Source version/options and actual current lookup counts stay unknown
until later approved collection; no query of an actual archive was performed here.

Only this new mode emits `runtime_symbol_key_getter_tail_capture` root/source and
source `runtime_symbol_key_getter_tail_observations`. Root selection marks key,
member and getter contexts not_requested BEFORE the sole funded read. Fixed64
capture fields reuse44 HEAD/base fields without redefining HEAD spans, adding20
prefix/lookup metadata fields. New unperformed match counts/verification/scan and
classification completeness/order are null, known work0; HEAD defaults unchanged.
Root work counts aggregate actual attempts; root candidate/work-range spans stay
null without a surviving unique entry, while source work ranges retain numeric
provenance. No entry identity survives global ambiguity. Captured observations
keep HEAD/key/member/prefix spans numeric with literal containment booleans;
lookup_candidate_in_context must be true. All binding/mapping/definition flags
stay false and status unresolved; no semantic closer or filename claim.

Work is explicit: at most31 prefix byte checks, one suffix matcher span M<=entry
N, and at most7 actual continuation checks per RAW token. Raw=CSS+OTHER+unclassified;
matcher span and manual inspections are separate metrics. Original HEAD checks
remain<=68*HEAD raw. Tail policy matcher spans N+M<=2N, not one traversal; each
pass stays inside the same existing256MiB map. O(1) new counters/spans, no source
copy/candidate bag/alias rescan/new open/map/parse/I/O; no heap/RSS/walltime promise.
A unique5B token gets the SAME balanced32KiB runtime/16 combined slots, <=16KiB
padding/side, entry/map clipping and strict UTF8 once. No fallback/retry/shift/
reopen/second read; unused budget funds nothing else. Old entry-prefix32KiB is
separate. Later ambiguity discards only new provisional/identity/candidate spans,
retains spent work/read and never probes another candidate. All other caps/gates
and old TWO-stage meanings remain unchanged.

Omitted/explicit key-v1, member-v1 AND getter-v1 entire reports/serialized bytes
remain EXACT, with no added prefix/lookup check or field in existing modes. Prior
RPC/module/loader/prefix/broad/member arrays, counts, priorities and coverage stay
exact. Native changes are ONLY the two existing quoted policy VALUES getter-v1
to tail-v1; restoring values recovers whole prior AST/bytes. All47 assertions,
baseline/prompts/sends/commands/settings/guards/deadlines and seven remaining
protected hashes remain exact. The ONLY old test migration renames
`test_runtime_focus_both_native_callers_explicitly_select_one_getter_report` to
`test_runtime_focus_both_native_callers_explicitly_select_one_getter_tail_report`
and changes its expected policy literal, preserving every assertion/body. Other484
executed component cases/source remain unchanged; no485-byte-prefix claim.
New real canonical fixtures cover complete early-hit/CSS/OTHER/order classification,
raw work bounds/partial/UTF8/privacy/aliases/global/shared budgets, one real open/
map/parse and strict refusals. These observations do not establish native acceptance.


`span-v1` adds an explicit ALL-OTHER-span alternative to the final runtime window.
Only this mode enables private `collect_other_span=True` on the existing tail
probe; its default stays False. Same HEAD/prefix/suffix matcher/classifier and
all entry/key-length/ALLmember-length/read/monotonic/slot/map guards remain.
Dedicated O(1) min/max offsets include EVERY already-classified OTHER token in
the existing loop. No new grammar/.js filter/matching pass/data-byte check/source
copy/candidate bag/alias rescan/I/O/parse. Numeric endpoint arithmetic is added
new-mode work bounded by OTHER count; original byte-work metrics keep meaning.

Complete suffix classification precedes any complete span. OTHER0 or unclassified
means no excerpt. Nonempty L=max_end-min_start<=32768 funds ONE context containing
ENTIRE span/all tokens; L>32768 retains exact numeric endpoints/length/fitfalse,
fixed lookup_other_span_limit and read0. No subset/first/nearest/count clamp.
Actual current ALL-OTHER width remains UNKNOWN until future approved collection;
wide metadata-only refusal is legitimate. KnownCSS/OTHER are still lexical,
including comments/strings/nesting/shadowing/omissions; no semantic closer/map/
filename/target predicate/runtime/readiness claim.

Key ordering is INFORMATIONAL ONLY in this version: key_span_before_other_span
records opener_end<=key_start && key_end<=min_OTHER_start. Early/between-key OTHER
stays in fullspan/context if all fit, never filtered. All existing modes preserve
strict behavior. Inherited unique lookup_candidate_span/order keep complete
exact1OTHER+oldorder semantics; OTHER2 leaves them null even on fullspan capture.
A unique pre-key OTHER has oldorderfalse/candidateNULL and may be observed by new
span mode. getter_candidate_span remains HEAD; inherited ambiguous means ENTRY
ownership. New lookup_other_span fields never relabel those legacy fields.

New family runtime_symbol_key_getter_other_span_capture(root/source) and source
observations use context_focus=span-v1. Root marker labels key/member/getter/tail
not_requested BEFORE any funded final read. Fixed70 capture fields reuse64 exact
meanings plus span start/end/bytes/within_limit/key relation/complete. Unperformed
new unknowns null; complete may be true for empty set with null endpoints. Source
observation has actual OTHER count/all-span bounds/fullspan containment; legacy
unique-candidate containment is null when absent, HEAD/key/member booleans literal.
Status unresolved and lexical/binding/mapping/definitions flags remain false.

SAME total runtime32KiB/16 combined slots/<=16KiB padding/side/old-prefix separate
32KiB. Balanced padding around fullspan, entry/map clipping retaining all tokens,
strict UTF8 once, no rebalance/shift/retry/fallback/secondread/reopen. Later global
entry ambiguity discards only new provisional/identity/unique+all-span/order
endpoints, retains actual work/read and never probes another entry. No cap raise,
heap/RSS/walltime guarantee or semantic filtering. HEAD+suffix matcher spans<=2N,
manual checks remain HEAD<=68*raw/prefix<=31/CSS<=7*raw, numeric updates separate.

ENTIRE omitted/explicitkey/member/getter/tail reports AND serialized bytes remain
EXACT; no span fields/aggregation/query in old modes. Prior RPC/module/loader/
prefix/broad/member arrays, counts/priority/coverage/TWOstage counters unchanged.
Native edits ONLY two existing quoted policy VALUES tail-v1->span-v1 (same7chars,
no formatting). Restore values =>whole prior AST/bytes, all47 native assertion
bodies/outsidevalue bytes/baseline/prompts/commands/settings/guards/deadlines exact;
remaining7 protected hashes exact. ONE old caller-contract test rename from
...one_getter_tail_report to ...one_getter_span_report plus expected literal ONLY,
all assertions/body retained; other567 current executed cases/source exact.
No568-byte-prefix claim. New canonical multi/early/32767-32768-32769/UTF8/budget/
global/privacy/caps/noextraIO cases plus entire existing-selection compatibility
verify observation policy; no native acceptance claim follows.


`pair-v1` explicitly changes resource accounting: at most16 serialized RECORDS
per source, but up to17 physical context SEGMENTS on the sole pair source.
A single structured entry group consumes1 record slot and contains2 excerpts;
this is NOT the unchanged16-excerpt contract. Current15prior(14RPC+1module)+pair
is16records/17segments. Globally at most1pair; unchanged16sources imply worst-case
256records/257segments, not256segments. Old modes retain their original caps and
entire reports/bytes. Native static policy now changes only span-v1->pair-v1.

The final focus intentionally allows TWO distinct funded read/decode attempts,
<=16384B EACH and actual sum<=32768B, not one window and not retry/fallback.
Only pair-v1 has new family runtime_symbol_key_getter_other_pair_capture(root/
source) and source observations. Explicit mode marker declares earlier focuses
not_requested plus segment/attempt limits and pair_entry_group_exception_v1.
Fixed88capture fields=70 preserved meanings+18pair/accounting fields; fixed2
numeric work rows have no payload. captured_count counts GROUPS(0/1), while
pair_captured_segment_count is0/2; attempts/decodes/actualbytes and exported
records-vs-segments are separate. Root sums actual source counts, never treats
per-source17 as a global limit. No hidden two-context grouping.

Same unique validated entry/currentmap and old key+ALLmember LENGTH/read0/
monotonic/LASTrecordslot/index guards and priorities. Reuse current HEAD/prefix/
suffix classifier/minmax; require EXACT2OTHER, complete classification and
fullspan>32768. Other counts or a narrow span refuse; no subset/firstnearest or
span-mode fallback. Two5B token intervals derive NUMERICALLY from extrema; they
have no semantic role. Each gets independent balanced16KiB context (8189before,
8190after5Btoken), entry/map clipped, no rebalance/borrowing/shift. Both windows
must be disjoint and include complete tokens; gap is NOT context-covered. No
new grammar/.js filter/matcher/data-byte check/IO/parse/alias rescan/body/filename
parser or execution. Legacy70 meanings retain wide fullspan fitFALSE, unique
spans/orderNULL, HEAD unchanged and inherited ambiguous ENTRY ownership only.
Key ordering remains informational; all flags unresolved/unverified/false.

StrictUTF8 once per segment. Counters increment BEFORE each attempt. Failfirst
means no second payload read; failsecond discards first decoded text and entire
group. Neither exports a partial context/entry identity; actual bytes/attempts/
decodes retained. Only both success commits1group/2segments. Later global entry
ambiguity clears ONLY new group/identity/spans, retains work/read and never
reads another pair or reopens an earlier map. Unused bytes do not fund retries
or another focus. Shared runtime32KiB/old TWOstage meanings/old-prefix separate
32KiB stay exact; two fixed buffers/metadata change object cardinality, no hard
heap/RSS/walltime claim.

ENTIRE omitted/explicitkey/member/getter/tail/span reports AND serialized bytes
remain exact, no pair fields/planning/work in old modes. Native edits ONLY the
two existing quoted span-v1->pair-v1 VALUES (both7chars/no formatting); reverting
values recovers whole old AST/bytes/all47 native assertions/outsidevalues and
remaining7protected hashes. One caller-contract ...one_getter_span_report to
...one_getter_pair_report rename and expected literal only; all assertions/body
retained, other635 current cases/source exact, no636-byte-prefix claim. Existing
protected reader/workflow/assertion changes outside7 remain scope blockers.

New canonical cases cover explicit16records/17segments, both funded attempts,
first/second UTF8 failures/all-or-nothing export, per-segment clips/gap/count/wide
requirements, budgets/global/refusal/privacy/realmap caps/noextraIO. They do not
establish semantic closers, target map/filename/runtime/branch/readiness or native
acceptance. Actual client pair source remains unobserved until later approval.


### Current inline-table lexical observation (`map-v1`)

The native packaged-plugin observer explicitly selects `map-v1`. This mode adds
new parsing and mapped-source inspection work: after the existing complete HEAD
and suffix inventories, an exact `+".js"` continuation is counted as a separate
subset of the original OTHER matches. The complete subset must contain exactly
one occurrence before any key-order test. The original 70 fields retain their
OTHER counts, full-span limits, exact-one nulls and entry-ambiguity meanings.

A new finite lexer validates the entire interval between the verified inline
prefix and that unique JS-shaped tail. Its supported subset contains numeric or
plain quoted ASCII data keys and plain quoted ASCII string values, separated by
colons, commas, optional trailing comma and ASCII whitespace. It refuses comments,
nested values, expressions, escapes, Unicode, computed/spread/method keys and
`__proto__`. The new work is capped at 256 KiB, with one cached source-byte load
per visited byte and at most `64 * (loaded + 1)` manual byte checks. Additional
JS-continuation checks are separate and bounded by six times the existing raw
lookup count. This is additional lexical parsing, not an unchanged single pass.

Quoted key bodies are limited to 64 bytes, value bodies to 128, and maximal
whitespace runs to 64. Numeric tokens are limited to 32 bytes and decimal
exponents to two digits with absolute value at most 32, before arithmetic.
Exact bounded rational normalization accepts only nonnegative integer values
through `2^53 - 1`; no float, JavaScript or general number-to-string evaluator is
used. Equivalent numeric target keys, including `5.25659e5` and `525659.0`, count
as duplicate target properties and refuse the proof. Quoted `"525659"` matches;
quoted `"0525659"` and `"5.25659e5"` remain distinct string keys. Unsupported or
precision-sensitive forms refuse the entire validation. Every value byte is
consumed; target-looking text inside values cannot establish a property.

Only complete supported validation with exactly one semantic target property,
whose raw key span equals the existing key span including quotes, permits one
fresh key-focused context. The whole raw value token must fit that context; the
lexer emits no parsed value and never reuses a historical value. This mode uses
the existing single read site: at most one funded strict UTF-8 attempt and 32 KiB,
16 records and 16 physical excerpts per source, 256 per report. The pair-only
17-excerpt exception and two-read policy remain exclusive to `pair-v1`. Earlier
observations keep their priority, and the old entry-prefix budget stays separate.

The fixed root/source capture has 107 fields, including nine fixed lexer limits.
The new marker and family describe only a local literal association. The outer
comment/string state, JavaScript scope, getter identity, runtime binding, mapping,
filename and native readiness remain unresolved; all legacy binding flags stay
false. Partial scans and unsupported syntax are scoped refusals, not absence or
invalid-client claims. Later global ambiguity discards only the new context and
provenance while retaining actual work and read counts.

Reference: immutable Rspack `9e2b13c9bbd4242fd6cfcff5a67543c2f89ebca8`,
`utils.rs` 167–268, `get_chunk_filename.rs` 371–401 and 460–485, and
`module_chunk_loading_with_loading.ejs`. These sources support chunk-ID map and
loader patterns but currently hoist multi-entry maps. The actual pinned compiler,
options and mode are unknown; observed inline syntax grounds this narrow subset,
not a universal format claim. Synthetic canonical component coverage validates
this policy; no native acceptance is established. Entire reports and serialized
bytes for omitted/explicit `key-v1`, `member-v1`, `getter-v1`, `tail-v1`, `span-v1`
and `pair-v1` must remain exact, with no new lexer work in those modes.


### Conditional candidate entry prefix (`file-v1`)

The native observer explicitly selects `file-v1`. It reuses the complete local
HEAD/prefix/JS-subset/table proof, then derives a conditional candidate from the
fresh value token. Only nonempty lowercase ASCII hex through 128 bytes is
supported. Owner paths must pass a bounded ASCII segment check. The accepted
`../` import literal and the ASAR-relative directory model remain explicit
conditional premises: the current import site, runtime URL namespace, outer
JavaScript scope, getter identity, binding and readiness are not established.
No opaque value or application hash is hardcoded; unsupported forms refuse.

This mode adds mapped-value inspection, bounded string construction and two
metadata lookup passes. Before constructing a candidate or entering either new
entry lookup loop, it obtains `J = len(validated_packed_js_entries)` without a
counting pass and computes prospective ASCII path length `P`. Existing limits
`J <= 262144` and `P <= 4096` remain. The report-wide comparison-work reservation
is `W = J * (P + 2)`, capped at 8,388,608 abstract units. It bounds full path
comparison work plus both endpoint comparisons per entry. These units are not
CPU instructions, wall time, RSS, memory bytes or source-byte checks. An unfunded
preflight constructs no path, visits no metadata entries and reads no context;
already spent proof, value and owner checks remain reported.

A funded preflight reserves all `W` before concatenation and never refunds it,
even when the candidate is missing or later ambiguous. Prospective inputs,
reservations and actual visits/comparisons have separate counters. Root remaining
budget is mirrored into source captures without duplicating source reservations.
The first complete pass requires one exact full path; the second requires one
logical packed-JS owner of its physical range. Aliases, missing/excluded entries,
empty entries or any target range outside the existing mapped prefix refuse.
There is no directory listing, extra open/map/ASAR parse, target import or fallback.

Only then does the original shared read site fund one contiguous candidate-entry
prefix through 32 KiB, clipped to that entry. It uses one strict UTF-8 attempt,
16 records and 16 physical contexts per source, 256 per report. There is no earlier
key window, retry, second focus, redistribution or reopening. The pair-only
17-context exception stays exclusive to `pair-v1`; the entry-prefix budget and
old two-stage runtime counter keep their meanings. Later global ambiguity removes
only the new context and provenance while retaining spent work and reservations.

The new root/source capture has 155 fields, including 11 candidate limits. A file
observation has 59 metadata fields plus its context. It uses `table_owner_entry`
and `candidate_entry`, with explicit context/provenance roles; key, HEAD and table
coordinates always describe the owner. Literal containment and candidate-prefix
truncation are reported honestly. All legacy binding flags stay false and status
unresolved: this observes a lexical conditional candidate, not actual mapping,
filename execution, target-branch selection or native acceptance.

Reference: cached immutable Rspack `9e2b13c9bbd4242fd6cfcff5a67543c2f89ebca8`,
`get_chunk_filename.rs` 371–401 and 460–485, `utils.rs` 167–218, and
`module_chunk_loading_with_loading.ejs`. The reference currently hoists maps and
supports other forms; the pinned compiler/options are unknown. The supported
subset is grounded in the accepted literal shapes and refuses other syntax.
Synthetic canonical coverage validates the new resource and observation contract.
Entire reports and serialized bytes for omitted/explicit `key-v1`, `member-v1`,
`getter-v1`, `tail-v1`, `span-v1`, `pair-v1` and `map-v1` remain exact, with no new
file-stage work or fields in those modes.


### Same-fd candidate range (`read-v1`)

The native observer explicitly selects `read-v1`. This mode adds one non-prefix
source-I/O region on the same already-open archive descriptor. The original
256 MiB prefix mapping, discovery, parsing and linear scan limits stay unchanged.
The candidate must lie wholly outside that source's mapped prefix and its entire
nonempty range must fit the opened raw file. Mapped and straddling candidates
refuse; `file-v1` retains its original out-of-prefix refusal.

The complete owner HEAD/prefix/suffix/unique-JS-shape/flat-table proof, fresh
lowercase-hex value validation, exact conditional path and all range owners remain
required. The report-wide `W = J * (P + 2)` comparison reservation still precedes
construction/lookup and never refunds. Current import base, archive URL namespace,
outer scope, getter identity and runtime binding remain conditional and unproved.
No application hash, opaque value, path, offset or size is hardcoded.

The new context pipeline reserves `N = min(candidate_size, 32768)` and latches one
attempt before added descriptor calls. Initial/opened and before/after same-fd
snapshots use distinct time roles. Initial path/opened identity compares device,
inode, size and nanosecond mtime, then common integer `st_birthtime_ns` when both
have it, or ctime only when both lack birthtime. Mixed availability, nonintegers
and booleans refuse. Both same-fd pre/post checks retain device, inode, size,
mtime and metadata ctime against the opened fd baseline. Added maxima remain two
`fstat` calls, one seek, one `os.read`, and one strict UTF-8 decode. Compatible
checks count five actual field equalities each, at most 15, plus three regular
checks; incomparable initial time fields count four equalities and one regular
check. Two optional-field attribute queries and fixed presence/type checks are
separate scalar work, not paired-field comparisons, source bytes or CPU metrics. No descriptor, host path, device/inode or time values
are serialized. Endpoint checks do not establish atomic immutable content.

Post-stat runs after every returned buffer, including short reads and EOF; stat
failure or source change takes precedence over short-read refusal. Only an exact
read and matching post-snapshot permit decoding. Errors, short/invalid UTF-8 and
later global ambiguity export no partial text or new provenance. Spent bytes,
call counts and full `N`/`W` reservations remain; there is no retry, reopening,
second focus, cursor restoration, earlier key window or budget redistribution.
The new branch returns before the unchanged old mapped read site.

Prefix `bytes_scanned`, additional API-requested bytes, returned bytes and decoder
input are distinct. Returned bytes are charged even when discarded. Decoder
examination has only a submitted-byte upper bound; internal checks are unmeasured.
Call counts describe Python API invocations, not exact kernel calls, physical I/O,
CPU or RSS. Allocation adds one bounded bytes object and its decoded string.
The original shared 32 KiB runtime limit and last free record still apply:
16 records and 16 physical contexts per source, 256 per report. The pair-only
17-context exception remains exclusive to `pair-v1`.

The new capture has 187 fields, including 14 range limits, 11 candidate limits and
nine lexer limits. An observation has 91 metadata fields plus its single context;
the explicit selection marker has 31 fields. The snapshot-kind value is
`initial_common_birthtime_else_ctime_fd_ctime_v2`; the schema keys and limits are
unchanged. `candidate_full_range_mapped` stays
false on successful outside-prefix reads; separate raw-fit/snapshot flags describe
eligibility. Owner key, HEAD, table and member coordinates retain their roles;
containment against the candidate window is literal. All legacy binding flags
stay false and status unresolved. No target branch, live filename, mapping,
readiness or native acceptance follows from this diagnostic.

Synthetic coverage uses real archives, maps, descriptors and primary observers,
with labeled fault injection only at the OS boundary. Cases cover full-cap sparse
and small partial maps, identity changes, short/EOF/errors, UTF-8, guards, aliases,
reservations, record priority, later ambiguity and privacy. New parameter IDs are
short semantic ASCII names; all component IDs plus pytest stage suffixes must
stay below Windows's 32,767-character environment-value limit. The three earlier
UTF-8 test IDs, payloads and assertions remain exact. Entire reports and serialized
bytes for all nine previous invocations, including omitted/explicit `key-v1`
through `file-v1`, remain unchanged with no new old-mode I/O or query work.
