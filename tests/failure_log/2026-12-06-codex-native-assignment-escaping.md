- date: 2026-12-06
- test: `tests/integration/test_ug_codex_v2_routing.py::test_ug_codex_native_v2_plain_assignment_routing[split]`
- kind: test bug
- PR: #2174

Main run 47659497506, job 146113673735, failed the exact assignment-prefix assertion
on Codex 0.171.0. The retained native transcript shows the parent writing four
backslashes in a JavaScript template literal, producing two in the child message
where the requested assignment contains one. The child read the file and completed;
the mismatch was already present in the generated tool call, before UG routing.

The prompt now supplies the assignment as a JSON string literal, with instructions
to use it without another escaping pass. Saved-model, split-model and managed-model
variants share this prompt. Exact assignment, routing request/response correlation,
child model/completion and user-setting preservation assertions remain unchanged.
This is a prompt correction, not a guarantee that a model always follows instructions.
