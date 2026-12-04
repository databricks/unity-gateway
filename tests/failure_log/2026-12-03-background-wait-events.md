- date: 2026-12-03
- test: `native_claude/mod_tests/background-wait.test.ts`
- kind: test bug
- PR: #2037

The new component fixture omitted native event result fields (`turnId`,
`sessionId`, and a text chunk's `index`). Claude rejected those fixture responses
before exercising the policy. The fixture now supplies the native fields; the
inactivity and cleanup assertions are unchanged.

The append fixture also uses the native harness's absent transcript sink instead
of trying to replace an immutable append event with a mocked answer.
