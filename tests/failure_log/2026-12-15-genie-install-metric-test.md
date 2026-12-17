- date: 2026-12-15
- test: `tests/test_genie_launch.py::test_genie_installs_when_accepted`
- kind: test bug
- PR: #2414

The new assertion unpacked a metrics observation as three fields instead of four. It now reads the recorder's actual observation shape.
