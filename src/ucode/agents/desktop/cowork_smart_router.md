---
name: smart-router
description: Control Smart Router and inspect routing decisions for this Cowork task.
disable-model-invocation: true
---

Use `/smart-router on`, `/smart-router off` or `/smart-router status` in a Cowork task configured with Unity Gateway Smart Routing.
The native command changes this task only. The parent model and other tasks keep their settings.
No feedback is required. Existing children can finish. Off supersedes earlier Smart Router
Orchestrator instructions: stop automatic delegation and continue in the parent unless the user
explicitly requests a child. On restores routing and orchestration for subsequent work.

If the native command is unavailable, explain that the plugin must be refreshed with
`ug configure smart-router install cowork` and Claude Desktop restarted. Do not substitute Claude Code
CLI controls or change workspace settings from this skill.

Use `/smart-router logs` to view this task's routing decisions and failed model-list checks.
Use `/smart-router logs --id <ID>` for one entry's model, prompt preview, timing and rationale.
History remains available after `/smart-router off`. This reads local history without inference
or authentication. Results use Markdown tables and detail fields in the conversation.
