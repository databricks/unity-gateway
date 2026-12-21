"""Keep the MDM scripts' configure options in sync with the real CLI parser."""

import re
from pathlib import Path

import pytest
from typer.main import get_command

from ucode.cli import app

MDM = Path(__file__).parent.parent / "scripts" / "mdm"


@pytest.mark.parametrize(
    "name", ["linux-provision.sh", "macos-provision.sh", "windows-provision.ps1"]
)
def test_configure_parser_accepts_provision_script_flags(name):
    text = (MDM / name).read_text().replace("\\\n", " ")
    lines = [line for line in text.splitlines() if not line.lstrip().startswith("#")]
    calls = [line for line in lines if re.search(r"\bconfigure\s+--", line)]
    assert len(calls) == 1
    call = calls[0]
    if name.endswith(".ps1"):
        assert "@override" in call
        overrides = [line for line in lines if re.search(r"return\s+@\('--", line)]
    else:
        assert '${override[@]+"${override[@]}"}' in call
        overrides = [line for line in lines if re.search(r"override=\(--", line)]
    assert overrides
    flags = re.findall(r"--[a-z][a-z0-9-]*", "\n".join([call, *overrides]))
    assert flags

    command = get_command(app).commands["configure"]
    options = {option: param for param in command.params for option in getattr(param, "opts", [])}
    args = []
    for flag in flags:
        args.append(flag)
        param = options.get(flag)
        if param is not None and not param.is_flag:
            args.extend(["value"] * param.nargs)
    with command.make_context("configure", args) as context:
        assert not context.args
