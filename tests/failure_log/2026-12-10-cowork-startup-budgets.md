- date: 2026-12-10
- test: macOS Cowork VM startup and PR time budget
- kind: test bug
- PR: #2273

Native run 48465298412 spent nearly five minutes preparing the first VM image,
then hit a guest connection timeout. The shared 600-second startup limit cut the
second launch short. Allow 1,500 seconds across the same five launch attempts,
with no retry of functional tasks. The regression covers cold preparation followed
by four launch failures/recoveries while retaining deadline/exhaustion checks.

Run 48465301713 completed GPT functional checks in 577.712 seconds but failed the
old 480-second PR budget. Add the bounded startup/warm-up allowance per launch to
the existing runtime limits, recording the calculation separately from historical
calibration samples. Over-budget checks and functional assertions remain blocking.
