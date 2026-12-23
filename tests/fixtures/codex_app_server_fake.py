"""Stand-in for `codex app-server --stdio` that misbehaves on request.

Usage: python codex_app_server_fake.py MODE

The working directory is the Codex home ug passes. `inventory.json` there lists the hooks the
fake reports; trust writes update `trust.json`, which `config/read` reports as the user layer's
`hooks.state`; every received line is appended to
`requests.jsonl`, so tests assert the real wire exchange.
"""

import json
import signal
import sys
from pathlib import Path

MODE = sys.argv[1]
HOME = Path.cwd()
TRUST = HOME / "trust.json"


def send(message):
    sys.stdout.write(message if isinstance(message, str) else json.dumps(message) + "\n")
    sys.stdout.flush()


def hooks():
    trust = json.loads(TRUST.read_text()) if TRUST.exists() else {}
    listed = json.loads((HOME / "inventory.json").read_text())
    for hook in listed:
        trusted = trust.get(hook["key"], {}).get("trusted_hash")
        hook["trustStatus"] = "trusted" if trusted == hook["currentHash"] else "untrusted"
    return listed


def trust_records():
    return json.loads(TRUST.read_text()) if TRUST.exists() else {}


def user_config_layer():
    trust = trust_records()
    return {
        "name": {"type": "user", "file": str(HOME / "config.toml")},
        "config": {"hooks": {"state": trust}},
        "version": json.dumps(trust, sort_keys=True),
    }


def result(request):
    method, params = request["method"], request.get("params", {})
    if method == "initialize":
        home = "elsewhere" if MODE == "other_home" else str(HOME)
        return {"codexHome": home, "userAgent": "fake"}
    if method == "hooks/list":
        return {"data": [{"cwd": params["cwds"][0], "hooks": hooks(), "errors": []}]}
    if method == "config/read":
        return {"layers": [user_config_layer()]}
    if method == "config/value/write":
        trust = trust_records()
        if params["mergeStrategy"] == "replace":
            if params["expectedVersion"] != user_config_layer()["version"]:
                raise AssertionError("stale expectedVersion")
            trust = params["value"]
        else:
            trust.update(params["value"])
        TRUST.write_text(json.dumps(trust))
        return {"status": "ok"}
    raise AssertionError(f"unexpected method {method}")


def main():
    if MODE == "ignore_sigterm":
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    if MODE == "exit_immediately":
        return
    for line in sys.stdin:
        with (HOME / "requests.jsonl").open("a") as log:
            log.write(line)
        request = json.loads(line)
        if "id" not in request:
            continue
        if MODE == "exit_before_answering":
            return
        if MODE == "exit_after_initialize" and request["method"] != "initialize":
            # Exit only once ug's next request has arrived, so ug sees end of output rather than
            # racing a closed pipe on its write.
            return
        if MODE in ("silent", "ignore_sigterm"):
            continue
        if MODE == "malformed":
            send("{not json\n")
            continue
        if MODE == "non_object":
            send("[]\n")
            continue
        if MODE == "error":
            send({"id": request["id"], "error": {"code": -32601, "message": "unsupported"}})
            continue
        response = {"id": request["id"], "result": result(request)}
        if MODE == "oversized":
            response["result"]["padding"] = "x" * 1_048_576
        # Real app-servers interleave notifications; ug must skip to its own response id.
        send({"method": "configWarning", "params": {"summary": "noise"}})
        send(response)


main()
