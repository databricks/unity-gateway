- date: 2026-12-18
- test: `tests/test_cloud.py::test_saved_picker_restarts_only_the_selected_conversation`
- kind: change detector
- PR: #2491

Reopening a saved conversation now names the terminal that belongs to its Sandbox generation,
agent and native conversation ID, so two computers contend for one tmux session. The test looked
for the bookmark's own terminal ID in the launch command, and now looks for the conversation's
terminal.
