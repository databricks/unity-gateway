"""Exercise native task preparation in an isolated home without Desktop or patches."""

import json
import os
import re
import subprocess
import sys
from pathlib import Path


def test_macos_file_fixture_uses_a_short_value_without_revealing_it(tmp_path):
    scripts = Path(__file__).parents[1] / "scripts/cowork-inference/macos"
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import json, runpy, sys; from pathlib import Path; "
            "sys.path.insert(0, sys.argv[1]); "
            "tasks = runpy.run_path(str(Path(sys.argv[1]) / 'tasks.py')); "
            "task = tasks['prepare_task']('file', None); "
            "print(json.dumps({'task': task, 'contents': Path(task['expectedFile']).read_text()}))",
            str(scripts),
        ],
        env={**os.environ, "HOME": str(tmp_path), "USERPROFILE": str(tmp_path)},
        cwd=tmp_path,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    prepared = json.loads(result.stdout)
    task = prepared["task"]
    assert re.fullmatch(r"[0-9a-f]{6}", task["expected"])
    assert prepared["contents"] == task["expected"]
    assert task["expected"] not in task["prompt"]
    assert task["expectedFile"] in task["prompt"]
    assert Path(task["expectedFile"]).parent == Path(task["folder"])
    assert Path(task["folder"]).is_relative_to(tmp_path)
