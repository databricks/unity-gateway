"""Keep the MDM scripts' configure options in sync with the real CLI parser."""

import re
from pathlib import Path

import pytest
from typer.main import get_command

from ucode.cli import app

MDM = Path(__file__).parent.parent / "scripts" / "mdm"


def _configure_flags(name, text):
    text = text.replace("\\\n", " ").replace("`\n", " ")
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
    return flags


@pytest.mark.parametrize(
    "name", ["linux-provision.sh", "macos-provision.sh", "windows-provision.ps1"]
)
def test_configure_parser_accepts_provision_script_flags(name):
    flags = _configure_flags(name, (MDM / name).read_text())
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


def test_powershell_continuation_flags_are_extracted():
    name = "windows-provision.ps1"
    text = (
        (MDM / name)
        .read_text()
        .replace(" --skip-installs", " `\n  --continued-flag --skip-installs")
    )
    assert "--continued-flag" in _configure_flags(name, text)
