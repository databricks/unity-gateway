- date: 2026-12-15
- test: `tests/test_smart_router_logs_cli.py::test_cowork_markdown_output_uses_utf8_and_a_portable_heading`
- kind: caught regression
- PR: #2406

Cowork Markdown output inherited the process encoding and began with a heading marker that Desktop displayed literally. The reader now emits UTF-8 and uses a bold title for Cowork. [PR](https://github.com/databricks/unity-gateway/pull/2406)
