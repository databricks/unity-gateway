- date: 2026-12-02
- test: `smart-router-debug.test.ts` pending-checkpoint restart and pending-result follow-up cases
- kind: caught regression
- PR: #1982

After a failed pending-result checkpoint, retry could deliver an answer before saving its revision. If the acknowledgment checkpoint also failed, a restart could reuse that revision for different content. Delivery now requires a durable pending checkpoint. A follow-up entered while saving is pending stays in the input without starting another request.

The native component cases failed before the production fix. They verify that failed checkpointing cannot deliver a result, restart retries preserve the accepted content, and a held follow-up is retained without extra inference.
