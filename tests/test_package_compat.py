"""Offline compatibility checks for the new public and legacy entrypoints."""
import io
import json
from contextlib import redirect_stdout, redirect_stderr
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch

import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from crypto_advisor.cli import main as new_main
from advisor_review import main as old_main
from advisor.history import History


def invoke(main, argv, encoding="utf-8"):
    buffer = io.BytesIO()
    stream = io.TextIOWrapper(buffer, encoding=encoding, errors="strict", write_through=True)
    with redirect_stdout(stream):
        code = main(argv)
    raw = buffer.getvalue()
    stream.detach()
    return code, raw, json.loads(raw.decode(encoding))


@pytest.mark.parametrize("encoding", ["utf-8", "cp1252"])
def test_demo_json_equal(encoding):
    with patch("advisor_review.Client", side_effect=AssertionError("no account access")), \
         patch("advisor.client.Client", side_effect=AssertionError("no account access")), \
         patch("urllib.request.urlopen", side_effect=AssertionError("no network")), \
         patch("advisor.market.OKXSource.fetch", side_effect=AssertionError("no market access")):
        old = invoke(old_main, ["--demo"], encoding)
        new = invoke(new_main, ["--demo"], encoding)
    assert new == old
    assert new[0] == 0


@pytest.mark.parametrize("encoding", ["utf-8", "cp1252"])
@pytest.mark.parametrize("failure", [None, "empty", "stale"])
def test_market_json_equal_and_exit_codes(encoding, failure):
    now = pd.Timestamp("2026-01-01T12:00:00Z")

    def fetch(symbol, interval, period):
        freq = {"15m": "15min", "1h": "1h", "4h": "4h"}[interval]
        end = now.floor(freq) - pd.Timedelta(freq)
        if interval == "4h" and failure == "stale":
            end -= pd.Timedelta(days=3)
        count = 0 if interval == "4h" and failure == "empty" else 100
        idx = pd.date_range(end=end, periods=count, freq=freq)
        close = [100 + i * .1 + (-1)**i for i in range(count)]
        return pd.DataFrame({"Open": close, "High": close, "Low": close,
                             "Close": close, "Volume": [1]*count}, index=idx)

    argv = ["--market", "--symbol", "BTC-USDT", "--market-type", "SWAP"]
    with patch("advisor.market.pd.Timestamp.now", return_value=now), \
         patch("advisor.market.OKXSource.fetch", side_effect=fetch), \
         patch("urllib.request.urlopen", side_effect=AssertionError("no network")):
        old = invoke(old_main, argv, encoding)
        new = invoke(new_main, argv, encoding)
    assert new == old
    code, raw, result = new
    assert code == (2 if failure else 0)
    assert result["complete"] is (failure is None)
    assert result["instrument"] == "BTC-USDT-SWAP"
    assert set(result["frames"]) == ({"15m", "1h"} if failure else {"15m", "1h", "4h"})
    assert bool(result["errors"]) is bool(failure)
    assert any(ord(ch) > 127 for ch in json.dumps(result, ensure_ascii=False))
    if encoding == "cp1252":
        assert raw.isascii() and b"\\u" in raw
    else:
        assert not raw.isascii()


@pytest.mark.parametrize("main", [old_main, new_main])
@pytest.mark.parametrize("exc", [ValueError("SENSITIVE_FIXTURE"), OSError("SENSITIVE_FIXTURE")])
def test_market_errors_are_redacted(main, exc):
    with patch("advisor.market.analyze", side_effect=exc), redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
        assert main(["--market"]) == 2
    assert not out.getvalue()
    assert "Advisor stopped:" in err.getvalue()
    assert "SENSITIVE_FIXTURE" not in err.getvalue()


@pytest.mark.parametrize("main", [old_main, new_main])
def test_invalid_json_output_is_redacted(main):
    with patch("advisor.market.analyze", return_value={"complete": True, "value": float("nan")}), \
         redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
        assert main(["--market"]) == 2
    assert not out.getvalue()
    assert "Advisor stopped:" in err.getvalue()
    assert "nan" not in err.getvalue().lower()


@pytest.mark.parametrize("entry", [["-m", "crypto_advisor"], ["advisor_review.py"]])
def test_closed_stdout_pipe_exit_two(entry):
    with subprocess.Popen([sys.executable, *entry, "--demo"], cwd=ROOT / "scripts",
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
        proc.stdout.close()
        err = proc.stderr.read()
        assert proc.wait(timeout=20) == 2
    assert b"Advisor stopped:" in err
    assert b"Traceback" not in err and b"Exception ignored" not in err


@pytest.mark.parametrize("argv", [[], ["--demo", "--market"], ["--account"], ["--trade"], ["--output", "x"], ["--market", "--symbol", "https://invalid"]])
def test_public_packaged_cli_rejects_private_and_trade_options(argv):
    with pytest.raises(SystemExit) as error:
        new_main(argv)
    assert error.value.code == 2


def test_module_subprocess():
    result = subprocess.run([sys.executable, "-m", "crypto_advisor", "--demo"],
                            cwd=ROOT / "scripts", capture_output=True, check=True)
    assert json.loads(result.stdout)["mode"] == "synthetic_example"
    for argv in ([], ["--demo", "--market"]):
        result = subprocess.run([sys.executable, "-m", "crypto_advisor", *argv],
                                cwd=ROOT / "scripts", capture_output=True)
        assert result.returncode == 2


@pytest.mark.parametrize("installed", [True, False])
def test_history_implicit_repo_fails_closed(tmp_path, installed):
    module = (tmp_path / "site-packages" / "advisor" / "history.py" if installed
              else tmp_path / "scripts" / "advisor" / "history.py")
    db = tmp_path / "private.db"
    with patch("advisor.history.__file__", str(module)):
        with pytest.raises(ValueError, match="Explicit trusted repository"):
            History(db, "fixture", "simulated")
    assert not db.exists()


def test_old_skill_metadata_stable():
    path = ROOT / "skills" / "py_btc_signals" / "SKILL.md"
    assert "name: py_btc_signals" in path.read_text(encoding="utf-8").split("---")[1]


@pytest.mark.parametrize("encoding", ["utf-8", "cp1252"])
def test_research_demo_encoding(encoding):
    from crypto_advisor.research_demo import demo_report
    with patch("httpx.Client", side_effect=AssertionError("no network")), \
         patch("urllib.request.urlopen", side_effect=AssertionError("no network")):
        code, raw, report = invoke(new_main, ["--research-demo"], encoding)
    assert code == 0 and raw.isascii()
    assert report == demo_report()
    assert report["risk_increase_authorized"] is False


def test_research_demo_closed_stdout_pipe():
    with subprocess.Popen([sys.executable, "-m", "crypto_advisor", "--research-demo"],
                          cwd=ROOT / "scripts", stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
        proc.stdout.close()
        err = proc.stderr.read()
        assert proc.wait(timeout=20) == 2
    assert b"Advisor stopped:" in err
    assert b"Traceback" not in err and b"Exception ignored" not in err


@pytest.mark.parametrize("error", [ValueError("SENSITIVE_FIXTURE"), OSError("SENSITIVE_FIXTURE")])
def test_research_demo_error_redacted(error):
    with patch("crypto_advisor.research_demo.demo_report", side_effect=error), \
         redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
        assert new_main(["--research-demo"]) == 2
    assert not out.getvalue() and "Advisor stopped:" in err.getvalue()
    assert "SENSITIVE_FIXTURE" not in err.getvalue()


@pytest.mark.parametrize("encoding", ["utf-8", "cp1252"])
def test_evaluation_demo_encoding(encoding):
    with patch("httpx.AsyncClient", side_effect=AssertionError("no network")), \
         patch("urllib.request.urlopen", side_effect=AssertionError("no network")):
        code, raw, report = invoke(new_main, ["--evaluation-demo"], encoding)
    assert code == 0 and raw.isascii()
    assert report["evaluation_version"] == "2.2c.2"
    assert report["paired_cases"] == 5 and not report["investment_performance_measured"]
    for mode in ("single", "team"):
        assert report["aggregate"][mode]["cost_usd"] == "0"
        assert report["aggregate"][mode]["external_model_calls"] == 0
