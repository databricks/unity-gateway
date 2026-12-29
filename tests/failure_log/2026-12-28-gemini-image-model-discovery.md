- date: 2026-12-28
- test: `tests/test_e2e.py::TestGeminiLaunch::test_launch_gemini_per_model[system.ai.gemini-3-1-flash-image]`
- kind: caught regression
- PR: #2710

Gemini CLI exited 0 with "Invalid stream: The model returned an empty response or malformed tool
call." Discovery grouped models by family name, so it offered an image-generation model to coding
agents. Discovery now leaves image and embedding models out, so the case is no longer generated.
