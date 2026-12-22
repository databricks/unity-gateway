import json
import os
import re
import subprocess
import sys
from pathlib import Path


def test_file_prompt_identifies_the_selected_file_without_exposing_its_contents(tmp_path):
    scripts = Path(__file__).resolve().parents[1] / "scripts/cowork-inference/macos"
    home = tmp_path / "home with spaces"
    home.mkdir()
    code = (
        "import json, sys; "
        "from types import SimpleNamespace; "
        "sys.path.insert(0, sys.argv[1]); "
        "import tasks; "
        "print(json.dumps(tasks.prepare_task('file', SimpleNamespace())))"
    )
    result = subprocess.run(
        [sys.executable, "-c", code, str(scripts)],
        cwd=tmp_path,
        env={**os.environ, "HOME": str(home), "USERPROFILE": str(home)},
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    task = json.loads(result.stdout)
    assert task["expectedFile"] in task["prompt"]
    assert task["expected"] not in task["prompt"]
    assert Path(task["expectedFile"]).read_text() == task["expected"]
    assert Path(task["expectedFile"]).parent == Path(task["folder"])
    assert re.fullmatch(r"[0-9a-f]{6}", task["expected"])
    assert Path(task["folder"]).is_relative_to(home)
