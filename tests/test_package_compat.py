"""No-account regression for the new public CLI and preserved legacy entrypoint."""
import io
import json
from contextlib import redirect_stdout
from pathlib import Path
import sys
from unittest.mock import patch
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from crypto_advisor.cli import main as new_main
from advisor_review import main as old_main


def test_demo_json_equal():
    with patch("advisor.client.Client", side_effect=AssertionError("no account access")), redirect_stdout(io.StringIO()) as old:
        assert old_main(["--demo"]) == 0
    with patch("advisor.client.Client", side_effect=AssertionError("no account access")), redirect_stdout(io.StringIO()) as new:
        assert new_main(["--demo"]) == 0
    assert json.loads(new.getvalue()) == json.loads(old.getvalue())


def test_public_packaged_cli_rejects_private_and_trade_options():
    for argv in (["--account"], ["--trade"], ["--market", "--symbol", "https://invalid"]):
        with pytest.raises(SystemExit) as error:
            new_main(argv)
        assert error.value.code == 2


def test_old_skill_metadata_stable():
    path = ROOT / "skills" / "py_btc_signals" / "SKILL.md"
    assert "name: py_btc_signals" in path.read_text(encoding="utf-8").split("---")[1]
