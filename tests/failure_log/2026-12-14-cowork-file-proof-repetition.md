- date: 2026-12-14
- test: macOS Cowork Hosted GPT file-read capability
- kind: provider response / adapter defect
- PR: #2391

In run 49211695066, the model read `file-proof-b4f9265e461b` correctly but answered
`file-proof-b4f9265e461b9265e461b`. Its reported 19 output tokens exceed the 13-16 of passing
answers, so the provider generated the repeated suffix rather than a stream replaying a chunk.
Proof values are now three hyphen-separated four-character hex groups on macOS and Windows,
keeping the same 48 random bits. The exact-answer, Read and model checks are unchanged. This
reduces the copying burden; it cannot guarantee that a model reproduces a value exactly.
