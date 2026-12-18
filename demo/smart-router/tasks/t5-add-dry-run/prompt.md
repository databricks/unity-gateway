Add `--dry-run` to `tinyledger export` so an operator can preview an export
before writing it.

With `--dry-run`, return exit code 0 and print exactly one line to stdout:

```text
would write <N> records to <PATH>
```

End the line with a newline. `<N>` is the number of records the normal export
would write after applying the same filters. `<PATH>` is the exact string
supplied to `--output`, without resolving or rewriting it. Print nothing to
stderr on success. This must work with both `--format csv` and `--format json`,
including zero matching records.

Dry-run must not create or change the destination, create its parent
directories, or leave temporary export files. Normal exports must keep their
current behavior. Add regression tests for the new option and run the full
project test suite.
