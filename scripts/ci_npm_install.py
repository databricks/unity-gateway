"""Classify npm DNS errors and retry safe CI dependency installs."""

import re
import subprocess
import sys
import time
from pathlib import Path


def _load_popen():
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
    try:
        from ucode.os_compatibility.subprocess_cross_os import popen
    finally:
        sys.path.pop(0)
    return popen


popen = _load_popen()
DNS_RETRY_DELAYS_SECONDS = (2, 4)


def is_dns_error(output):
    return any(
        re.fullmatch(r"npm (?:error|ERR!) code (?:ENOTFOUND|EAI_AGAIN)\s*", line)
        for line in output.splitlines()
    )


def install(command):
    for attempt in range(len(DNS_RETRY_DELAYS_SECONDS) + 1):
        dns_error = False
        with popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True) as process:
            assert process.stdout is not None
            for line in process.stdout:
                print(line, end="", flush=True)
                if is_dns_error(line):
                    dns_error = True
            status = process.wait()
        if status == 0:
            return 0
        if attempt == len(DNS_RETRY_DELAYS_SECONDS) or not dns_error:
            return status
        print(
            f"npm DNS lookup failed; retrying install (attempt {attempt + 2}/{len(DNS_RETRY_DELAYS_SECONDS) + 1})",
            flush=True,
        )
        time.sleep(DNS_RETRY_DELAYS_SECONDS[attempt])


if __name__ == "__main__":
    sys.stdout.reconfigure(errors="replace")
    sys.exit(install(sys.argv[1:]))
