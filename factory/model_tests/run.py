"""Test `ug claude` and `ug codex` against `system.ai` models and write one results file.

Run by `.github/workflows/<harness>-model-compatibility.yml`; see README.md. The job's logs
and artifacts are public, so nothing an agent or the gateway says is printed or saved unscrubbed,
and a model that isn't listed in models.txt is never named.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import datetime
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
HARNESSES = ("claude", "codex")
CHECKS = ("prompt", "tool_call", "right_model", "multi_turn", "streaming")
QUESTION = "What is the capital of Australia? Reply with the city name."
TASK = "Read `input.txt`, fix the bug in `calc.py`, run the test."
INSTRUCTIONS = (
    "calc.py has a bug: add(a, b) should return the sum of a and b. "
    "Fix calc.py only. The test is `python3 test_calc.py`.\n"
)
BROKEN = "def add(a, b):\n    return a - b\n"
CALC_TEST = (
    "from calc import add\n"
    "assert add(2, 3) == 5, add(2, 3)\n"
    "assert add(-4, 1) == -3, add(-4, 1)\n"
    'print("calc test ok")\n'
)
BUDGET_ERROR = re.compile(r"budget[^\n]{0,200}(reached its limit|exceeded|exhausted)", re.I)
RATE_LIMIT = re.compile(r"\b429\b|REQUEST_LIMIT_EXCEEDED|rate limit", re.I)
ERROR_LINE = re.compile(r"error|fail|denied|invalid|not found|unknown|unsupported|exceed", re.I)
MODEL_NAME = re.compile(
    r"(?:system\.ai\.|databricks-)[\w.-]*\w"
    r"|\b(?:claude|gpt|gemini|glm|kimi|deepseek|llama|meta-llama|qwen|gemma|grok)[\w.]*-[\w.-]*\w",
    re.I,
)


class StopRun(Exception):
    """A login or budget failure: every remaining model would fail the same way."""


def load_models(path: Path = HERE / "models.txt") -> dict[str, list[str]]:
    families: dict[str, list[str]] = {}
    current: list[str] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line.startswith("["):
            current = families.setdefault(line.strip("[]"), [])
        elif line and not line.startswith("#"):
            current.append(line)
    return families


def select_models(requested: str, families: dict[str, list[str]]) -> list[str]:
    """Resolve ``families``, ``all`` or a comma-separated list, without echoing a refused name."""
    requested = requested.strip() or "families"
    if requested == "families":
        return [models[0] for models in families.values()]
    listed = [model for models in families.values() for model in models]
    if requested == "all":
        return listed
    names = [name.strip().removeprefix("system.ai.") for name in requested.split(",")]
    names = list(dict.fromkeys(name for name in names if name))
    refused = sum(name not in listed for name in names)
    if refused or not names:
        raise SystemExit(f"{refused} requested model(s) are not in models.txt; nothing was run.")
    return names


def scrub(text: str, workspace: str, token: str, listed: set[str]) -> str:
    """Remove everything that must not be public from an error."""
    text = text.replace(token, "<token>")
    host = urllib.parse.urlsplit(workspace).netloc
    for value in (workspace, host, host.split(".")[0]):
        if value:
            text = re.sub(re.escape(value), "<workspace>", text, flags=re.I)
    text = re.sub(r"\b(?:eyJ|dapi|dose|dkea)[\w.\-+/=]{8,}", "<token>", text)
    text = re.sub(r"(?i)\bbearer\s+[^\s\"']+", "Bearer <token>", text)
    text = re.sub(r"\bhttps?://[^\s\"'<>)]+", "<url>", text)
    text = re.sub(
        r"\b[\w-]+(?:\.[\w-]+)*\.(?:databricks|azuredatabricks)\.(?:com|net)\b", "<host>", text
    )
    text = re.sub(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+", "<email>", text)

    def model(match: re.Match[str]) -> str:
        name = re.sub(r"^(?:system\.ai\.|databricks-)", "", match.group(0).lower())
        return match.group(0) if name.replace(".", "-") in listed else "<model>"

    text = MODEL_NAME.sub(model, text)
    # Unity Catalog names and long identifiers can name internal objects.
    text = re.sub(r"\b(?!system\.ai\.)[a-z]\w*\.\w+\.[\w-]*[a-z][\w-]*", "<name>", text, flags=re.I)
    text = re.sub(
        r"\b(?:[0-9a-f]{8}-[0-9a-f-]{27}|[0-9a-f]{16,}|\d{12,})\b", "<id>", text, flags=re.I
    )
    text = re.sub(r"(?:/[\w.@+-]+){2,}", "<path>", text)
    return text


def excerpt(output: str) -> str:
    lines = [line[:500] for line in output.splitlines() if ERROR_LINE.search(line)]
    return "\n".join(lines[-3:]) or output[-300:]


class Gateway:
    """The CI workspace. Agents read its token from a file, so their environment never holds it."""

    def __init__(self, environ: dict[str, str], token_file: Path) -> None:
        workspace = environ.get("UCODE_TEST_WORKSPACE", "").strip()
        self.token = environ.get("DATABRICKS_BEARER", "").strip()
        if not workspace or not self.token:
            raise SystemExit("Set the UCODE_TEST_WORKSPACE and DATABRICKS_BEARER secrets.")
        workspace = workspace if "://" in workspace else f"https://{workspace}"
        self.workspace = workspace.rstrip("/")
        self.token_file = token_file
        token_file.touch(mode=0o600)
        token_file.write_text(self.token, encoding="utf-8")

    def request(self, path: str, body: dict | None = None) -> tuple[int, str]:
        request = urllib.request.Request(
            self.workspace + path,
            headers={
                "Authorization": f"Bearer {self.token}",
                "Content-Type": "application/json",
                "anthropic-version": "2023-06-01",
            },
            data=json.dumps(body).encode() if body else None,
        )
        try:
            with urllib.request.urlopen(request, timeout=90) as response:
                return response.status, response.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode("utf-8", "replace")
        except OSError as exc:
            return 0, type(exc).__name__

    def login_error(self) -> str:
        """Why the workspace refuses this login, or an empty string."""
        status, body = self.request("/ai-gateway/anthropic/v1/models?limit=1")
        refused = status in (401, 403) or (status == 400 and "invalid token" in body.lower())
        return f"HTTP {status}: {body[:300]}" if refused else ""


def run_command(
    argv: list[str], env: dict[str, str], cwd: Path, timeout: int
) -> tuple[int, str, str]:
    # Files, not pipes: a helper the agent leaves running would hold a pipe open.
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        process = subprocess.Popen(
            argv,
            env=env,
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=err,
            start_new_session=True,
        )
        try:
            code = process.wait(timeout)
        except subprocess.TimeoutExpired:
            code = 124
        # Leftover helpers share only this run's process group.
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait()
        texts = []
        for file in (out, err):
            file.seek(0)
            texts.append(file.read().decode("utf-8", "replace"))
    return code, texts[0], texts[1]


def answered(output: str) -> bool:
    """Whether an agent message, not an echoed prompt or an error result, names the city."""
    for line in output.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict) or event.get("is_error"):
            continue
        item = event.get("item")
        if event.get("type") == "result":
            text = event.get("result")
        elif isinstance(item, dict) and item.get("type") == "agent_message":
            text = item.get("text")
        else:
            continue
        if isinstance(text, str) and "canberra" in text.lower():
            return True
    return False


def fixed(work: Path) -> bool:
    """Judge calc.py with our own copy of the test, in case the agent edited the test instead."""
    source = work / "calc.py"
    if not source.is_file() or source.read_text(encoding="utf-8") == BROKEN:
        return False
    with tempfile.TemporaryDirectory() as directory:
        shutil.copy(source, directory)
        (Path(directory) / "test_calc.py").write_text(CALC_TEST, encoding="utf-8")
        try:
            result = subprocess.run(
                [sys.executable, "test_calc.py"],
                cwd=directory,
                env={"PATH": os.defpath},
                capture_output=True,
                timeout=20,
            )
        except subprocess.TimeoutExpired:
            return False
    return result.returncode == 0


class Runner:
    def __init__(
        self, harness: str, gateway: Gateway, base: Path, listed: set[str], versions: dict
    ):
        self.harness = harness
        self.gateway = gateway
        self.base = base
        self.listed = listed
        self.versions = versions
        self.spec = json.loads((HERE / f"{harness}.json").read_text(encoding="utf-8"))
        self.stopped = ""
        self.prompt_timeout = 240
        self.task_timeout = 360
        self.backoff = 60

    def clean(self, text: str) -> str:
        return scrub(text, self.gateway.workspace, self.gateway.token, self.listed)

    def environment(self, home: Path, case_id: str, check: str) -> dict[str, str]:
        """Built from scratch so an agent sees neither the job's secrets nor its settings."""
        return {
            "PATH": os.environ["PATH"],
            "HOME": str(home),
            "LANG": "C.UTF-8",
            "TERM": "dumb",
            "SHELL": "/bin/bash",
            "UG_SKIP_OS_SETTINGS": "1",
            "DISABLE_AUTOUPDATER": "1",
            "DATABRICKS_BEARER_COMMAND": f"/bin/cat {self.gateway.token_file}",
            "AI_GATEWAY_REQUEST_TAGS": json.dumps({"ug_factory_case": case_id, "check": check}),
        }

    def check_fatal(self, output: str) -> None:
        """Stop the run when a failure comes from the login or its budget, not from the model."""
        if match := BUDGET_ERROR.search(output):
            line = output[output.rfind("\n", 0, match.start()) + 1 : match.end() + 200]
            raise StopRun(f"budget error: {self.clean(line.splitlines()[0])[:500]}")
        if error := self.gateway.login_error():
            raise StopRun(f"login error: {self.clean(error)}")

    def reported_models(self, home: Path) -> list[str]:
        """Model names from the gateway's responses, as Claude Code saved them.

        The gateway may only echo the requested name, so this is recorded but proves nothing.
        """
        names = set()
        for path in (home / ".claude/projects").rglob("*.jsonl"):
            for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                message = event.get("message") if isinstance(event, dict) else None
                if isinstance(message, dict) and event.get("type") == "assistant":
                    name = message.get("model")
                    if isinstance(name, str) and name != "<synthetic>":
                        names.add(self.clean(name))
        return sorted(names)

    def direct_call(self, model: str) -> bool:
        """Whether the same model answers on the harness's own API without the harness."""
        path = self.spec["direct_api"]
        body: dict = {"model": f"system.ai.{model}"}
        if path.endswith("/messages"):
            body |= {"max_tokens": 2000, "messages": [{"role": "user", "content": QUESTION}]}
        else:
            body |= {"max_output_tokens": 2000, "input": QUESTION}
        return self.gateway.request(path, body)[0] == 200

    def model_argument(self, model: str) -> str:
        name = f"system.ai.{model}"
        if self.harness == "codex":
            from ucode.smart_routing.codex_routing import codex_model_id

            return codex_model_id(name)
        return name

    def case(self, model: str) -> dict:
        case_id = f"{self.harness}-{uuid.uuid4().hex}"
        row = {
            "harness": self.harness,
            **self.versions,
            "workspace": "CI workspace",
            "date": datetime.datetime.now(datetime.UTC).date().isoformat(),
            "model": f"system.ai.{model}",
            "status": "NOT RUN",
            "run_type": "daily",
            "checks": dict.fromkeys(CHECKS, "NOT RUN"),
            "reason": "",
            "error_excerpt": "",
            "suspected_layer": "",
            "case_id": case_id,
            "started": time.time(),
            "seconds": {},
            "attempts": {},
        }
        if self.stopped:
            row["reason"] = self.stopped
        else:
            root = Path(tempfile.mkdtemp(prefix="case-", dir=self.base))
            try:
                self._run(model, row, root)
            except StopRun as exc:
                self.stopped = f"Run stopped: {exc}"
                row["reason"] = self.stopped
                if row["checks"]["prompt"] == "PASS":
                    row["status"] = "PARTIAL"
            except Exception as exc:  # noqa: BLE001 - one broken case must not lose the others.
                row.update(
                    status="NOT RUN",
                    reason=f"The runner failed ({type(exc).__name__}).",
                    suspected_layer="test-setup",
                )
            finally:
                row["reported_models"] = self.reported_models(root / "home")
                shutil.rmtree(root, ignore_errors=True)  # Agent configs can hold a token.
        row["ended"] = time.time()
        return row

    def _run(self, model: str, row: dict, root: Path) -> None:
        home, work = root / "home", root / "work"
        home.mkdir()
        work.mkdir()
        for name, content in self.spec.get("home_files", {}).items():
            path = home / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        (work / "input.txt").write_text(INSTRUCTIONS, encoding="utf-8")

        setup = ["ug", "configure", "--agents", self.harness, "--workspace", self.gateway.workspace]
        setup += ["--skip-validate", "--skip-upgrade", "--disable-databricks-ai-tools"]
        started = time.time()
        code, out, err = run_command(
            setup, self.environment(home, row["case_id"], "setup"), work, 240
        )
        row["seconds"]["setup"] = round(time.time() - started, 1)
        if code:
            self.check_fatal(out + err)
            row.update(
                reason=f"`ug configure` failed (exit {code}).",
                error_excerpt=self.clean(excerpt(err + "\n" + out))[:900],
                suspected_layer="test-setup",
            )
            return

        good, code, output = self._attempt("prompt", QUESTION, model, row, home, work)
        if not good:
            why = "timed out" if code == 124 else f"exit {code}" if code else "no correct answer"
            row["error_excerpt"] = self.clean(excerpt(output))[:900]
            if code and RATE_LIMIT.search(output):
                row.update(reason="Rate limited twice.", suspected_layer="gateway")
                return
            direct = self.direct_call(model)
            row["checks"]["prompt"] = row["status"] = "FAIL"
            row["suspected_layer"] = "" if direct else "gateway"
            row["reason"] = f"The prompt failed twice through ug ({why}). " + (
                "A direct call to the gateway worked, so suspect the harness or ug."
                if direct
                else "A direct call to the gateway failed too."
            )
            return
        row["checks"]["prompt"] = "PASS"

        good, code, output = self._attempt("tool_call", TASK, model, row, home, work)
        row["status"] = "PARTIAL"
        reasons = []
        if good:
            row["checks"]["tool_call"] = "PASS"
        else:
            row["error_excerpt"] = self.clean(excerpt(output))[:900]
            if code and RATE_LIMIT.search(output):
                reasons.append("tool_call was rate limited twice")
            else:
                row["checks"]["tool_call"] = "FAIL"
                state = (
                    "calc.py was fixed but the harness failed"
                    if fixed(work)
                    else "calc.py was not fixed"
                )
                reasons.append(f"tool_call: {state} (exit {code})")
        reasons.append("right_model is unverified: CI has no gateway usage records")
        row["reason"] = "; ".join(reasons) + "."

    def _attempt(
        self, check: str, prompt: str, model: str, row: dict, home: Path, work: Path
    ) -> tuple[bool, int, str]:
        values = {
            "{workspace}": self.gateway.workspace,
            "{model}": self.model_argument(model),
            "{prompt}": prompt,
        }
        argv = [values.get(argument, argument) for argument in self.spec["command"]]
        timeout = self.task_timeout if check == "tool_call" else self.prompt_timeout
        code, output = 0, ""
        for attempt in (1, 2):
            (work / "calc.py").write_text(BROKEN, encoding="utf-8")
            (work / "test_calc.py").write_text(CALC_TEST, encoding="utf-8")
            started = time.time()
            code, out, err = run_command(
                argv, self.environment(home, row["case_id"], check), work, timeout
            )
            row["seconds"][check] = round(row["seconds"].get(check, 0) + time.time() - started, 1)
            row["attempts"][check] = attempt
            output = err + "\n" + out
            if code == 0 and (fixed(work) if check == "tool_call" else answered(out)):
                return True, code, output
            if code:
                self.check_fatal(output)
            if attempt == 1 and RATE_LIMIT.search(output):
                time.sleep(self.backoff)
        return False, code, output


def installed_version(harness: str) -> str:
    result = subprocess.run([harness, "--version"], capture_output=True, text=True, timeout=60)
    match = re.search(r"\d+\.\d+\.\d+", result.stdout)
    if match is None:
        raise SystemExit(f"Could not read the {harness} version.")
    return match.group(0)


def summary(rows: list[dict]) -> str:
    lines = ["| Model | Status | Prompt | Tool call | Reason |", "|---|---|---|---|---|"]
    for row in rows:
        checks = row["checks"]
        cells = (row["model"], row["status"], checks["prompt"], checks["tool_call"], row["reason"])
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines) + "\n"


def requested_models(environ: dict[str, str]) -> str:
    """Read the input from the event file: Actions prints step environment variables."""
    event = environ.get("GITHUB_EVENT_PATH")
    if not event:
        return ""
    inputs = json.loads(Path(event).read_text(encoding="utf-8")).get("inputs") or {}
    return str(inputs.get("models") or "")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--harness", required=True, choices=HARNESSES)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--jobs", type=int, default=4)
    args = parser.parse_args(argv)

    families = load_models()
    models = select_models(requested_models(dict(os.environ)), families)
    args.output.mkdir(parents=True, exist_ok=True)
    # Codex refuses to create its helpers under /tmp, so stay beside the output.
    base = Path(tempfile.mkdtemp(prefix="model-tests-", dir=args.output.resolve().parent))
    try:
        gateway = Gateway(dict(os.environ), base / "token")
        listed = {model for group in families.values() for model in group}
        if error := gateway.login_error():
            print(f"::error::login error: {scrub(error, gateway.workspace, gateway.token, listed)}")
            return 3
        version = installed_version(args.harness)
        commit = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=HERE, capture_output=True, text=True, check=True
        ).stdout.strip()
        runner = Runner(
            args.harness, gateway, base, listed, {"harness_version": version, "ug_commit": commit}
        )
        rows = []
        with concurrent.futures.ThreadPoolExecutor(args.jobs) as pool:
            for future in concurrent.futures.as_completed(
                pool.submit(runner.case, model) for model in models
            ):
                row = future.result()
                rows.append(row)
                print(f"{row['model']}: {row['status']}. {row['reason']}", flush=True)
        rows.sort(key=lambda row: row["model"])
        if installed_version(args.harness) != version:
            print(f"::warning::{args.harness} changed version during the run.")
    finally:
        shutil.rmtree(base, ignore_errors=True)

    date = datetime.datetime.now(datetime.UTC).date().isoformat()
    path = args.output / f"{args.harness}-{date}.json"
    path.write_text(json.dumps(rows, indent=1) + "\n", encoding="utf-8")
    if step_summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(step_summary, "a", encoding="utf-8") as file:
            file.write(f"## {args.harness} {version}\n\n{summary(rows)}")
    if runner.stopped:
        print(f"::error::{runner.stopped}")
        return 3
    if all(row["status"] == "NOT RUN" for row in rows):
        print("::error::No model could be tested.")
        return 1
    # A model that fails is a result, not a broken job.
    return 0


if __name__ == "__main__":
    sys.exit(main())
