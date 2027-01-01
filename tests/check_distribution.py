"""Build a clean sdist + wheel; audit exact members and run installed public CLI.

CI uses the committed Git tree, not a potentially dirty/editable checkout.
--source is for an independently prepared clean source snapshot.
"""
import argparse
import io
import importlib.util
import hashlib
import json
from pathlib import Path, PurePosixPath
import shutil
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import zipfile

ROOT = Path(__file__).resolve().parents[1]
MODULES = {
    "crypto_advisor/__init__.py", "crypto_advisor/__main__.py", "crypto_advisor/cli.py",
    "crypto_advisor/contracts.py", "crypto_advisor/market_tools.py", "crypto_advisor/evidence.py",
    "crypto_advisor/data_quality.py",
    "crypto_advisor/model_adapter.py", "crypto_advisor/research_demo.py",
    "crypto_advisor/agents.py", "crypto_advisor/agent_schema.py",
    "crypto_advisor/provider.py", "crypto_advisor/provider_budget.py", "crypto_advisor/evaluation.py",
    "crypto_advisor/shadow.py", "crypto_advisor/shadow_history.py", "crypto_advisor/shadow_demo.py",
    "crypto_advisor/forward.py", "crypto_advisor/forward_market.py", "crypto_advisor/forward_account.py",
    "crypto_advisor/forward_demo.py",
    "crypto_advisor/scheduler.py", "crypto_advisor/scheduler_demo.py",
    "crypto_advisor/portfolio_fixture.py", "crypto_advisor/persistent_research.py", "crypto_advisor/persistent_demo.py",
    "crypto_advisor/account_readonly.py", "crypto_advisor/account_ledger.py",
    "crypto_advisor/personal_research.py", "crypto_advisor/account_calibration.py",
    "crypto_advisor/account_validation.py",
    "crypto_advisor/public_quotes.py",
    "crypto_advisor/readiness.py",
    "crypto_advisor/evidence_validation.py", "crypto_advisor/evidence_journal.py",
    "crypto_advisor/shadow_collection.py", "crypto_advisor/shadow_acceptance.py", "crypto_advisor/checkpoint_custody.py",
    "crypto_advisor/deployment.py",
    "advisor/__init__.py", "advisor/account.py", "advisor/client.py", "advisor/config.py",
    "advisor/demo.py", "advisor/errors.py", "advisor/history.py", "advisor/market.py",
    "advisor/notifications.py", "advisor/public_cli.py", "advisor/risk.py", "advisor/snapshot.py",
    "datasource/__init__.py", "datasource/base.py", "datasource/okx_source.py",
    "datasource/yfinance_source.py", "fetch_price.py", "indicators.py", "signal_generator.py",
}
EGG = {"PKG-INFO", "SOURCES.txt", "dependency_links.txt", "entry_points.txt",
       "requires.txt", "top_level.txt"}
DIST = {"METADATA", "WHEEL", "RECORD", "entry_points.txt", "top_level.txt", "licenses/LICENSE"}


def exact(actual, expected, label):
    if actual != expected:
        raise AssertionError(f"{label} manifest mismatch: {len(actual-expected)} unexpected, "
                             f"{len(expected-actual)} missing files")


def run(args, cwd):
    return subprocess.run([str(arg) for arg in args], cwd=cwd, check=True, capture_output=True).stdout


def check(source, workspace):
    clean = workspace / "source"
    if source:
        # Explicitly prepared public-only snapshot; CI always uses git archive.
        shutil.copytree(source, clean)
    else:
        clean.mkdir()
        archive = run(["git", "archive", "--format=zip", "HEAD"], ROOT)
        with zipfile.ZipFile(io.BytesIO(archive)) as z:
            z.extractall(clean)
    with (clean / "pyproject.toml").open("rb") as f:
        version = tomllib.load(f)["project"]["version"]
    stem = f"crypto_investment_advisor-{version}"
    dist = workspace / "dist"
    subprocess.run([sys.executable, "-m", "build", "--outdir", str(dist)], cwd=clean, check=True)
    wheel, = dist.glob("*.whl")
    sdist, = dist.glob("*.tar.gz")
    with zipfile.ZipFile(wheel) as z:
        members = [i.filename for i in z.infolist() if not i.is_dir()]
        assert len(members) == len(set(members))
        exact(set(members), MODULES | {f"{stem}.dist-info/{p}" for p in DIST}, "wheel")
    with tarfile.open(sdist) as t:
        members = []
        for member in t.getmembers():
            path = PurePosixPath(member.name)
            assert path.parts[0] == stem and ".." not in path.parts
            assert member.isfile() or member.isdir()
            if member.isfile():
                members.append(str(PurePosixPath(*path.parts[1:])))
        assert len(members) == len(set(members))
        expected = {"LICENSE", "MANIFEST.in", "PKG-INFO", "pyproject.toml", "readme.md", "setup.cfg"}
        expected |= {"scripts/" + p for p in MODULES}
        expected |= {"scripts/crypto_investment_advisor.egg-info/" + p for p in EGG}
        exact(set(members), expected, "sdist")
    print("Wheel and sdist exact file allowlists passed.", flush=True)

    # No editable install, inherited site-packages or source-relative working directory.
    # Prepare public dependency wheels, then exercise the real offline installer.
    wheelhouse = workspace / "wheelhouse"
    wheelhouse.mkdir(mode=0o700)
    subprocess.run([sys.executable, "-m", "pip", "download", "--only-binary=:all:",
                    "--dest", str(wheelhouse), str(wheel)], check=True)
    local_wheel = wheelhouse / wheel.name
    shutil.copyfile(wheel, local_wheel)
    private_root = workspace / "deployment-root"
    private_root.mkdir(mode=0o700)
    args = [sys.executable, "-I", ROOT / "deploy/install.py", "--root", private_root,
            "--wheel", local_wheel, "--wheelhouse", wheelhouse, "--sha256",
            hashlib.sha256(local_wheel.read_bytes()).hexdigest()]
    if sys.platform == "win32":
        args.append("--windows-acl-acknowledged")
        wrapper=["powershell","-NoProfile","-ExecutionPolicy","Bypass","-File",
                 ROOT/"deploy/install.ps1","-Root",private_root,"-Wheel",local_wheel,
                 "-Wheelhouse",wheelhouse,"-Sha256",hashlib.sha256(local_wheel.read_bytes()).hexdigest().upper(),
                 "-WindowsAclAcknowledged"]
    else:
        wrapper=["sh",ROOT/"deploy/install.sh",*args[3:]]
    # Public synthetic wheelhouse only: expose a bounded installer error
    # category to CI instead of the intentionally redacted CLI exit status.
    spec=importlib.util.spec_from_file_location("deployment_installer",ROOT/"deploy/install.py")
    installer=importlib.util.module_from_spec(spec);spec.loader.exec_module(installer)
    installer.preflight(private_root,local_wheel,wheelhouse,hashlib.sha256(local_wheel.read_bytes()).hexdigest(),
                        windows_acl_acknowledged=sys.platform=="win32")

    assert run(args, workspace).strip() == b"preflight_ok"
    assert run(wrapper, workspace).strip() == b"preflight_ok"
    assert run([*args, "--apply"], workspace).strip() == b"installed_offline"
    installed = private_root / "runtime"
    scripts = installed / ("Scripts" if sys.platform == "win32" else "bin")
    python = scripts / ("python.exe" if sys.platform == "win32" else "python")
    console = scripts / ("crypto-advisor.exe" if sys.platform == "win32" else "crypto-advisor")
    outside = workspace / "outside"
    outside.mkdir()
    legacy = run([sys.executable, clean / "scripts/advisor_review.py", "--demo"], outside)
    module = run([python, "-I", "-m", "crypto_advisor", "--demo"], outside)
    command = run([console, "--demo"], outside)
    assert json.loads(legacy) == json.loads(module) == json.loads(command)
    assert legacy == module == command
    probe = """
import importlib.util
import io
import hashlib
from contextlib import redirect_stdout
from pathlib import Path
import sys
from crypto_advisor.cli import main
with redirect_stdout(io.StringIO()):
    assert main(["--demo"]) == 0
    assert main(["--research-demo"]) == 0
    assert main(["--agent-demo", "single"]) == 0
    assert main(["--agent-demo", "team"]) == 0
    assert main(["--evaluation-demo"]) == 0
    assert main(["--shadow-demo"]) == 0
    assert main(["--scheduler-demo"]) == 0
    assert main(["--persistent-research-demo"]) == 0
assert "advisor.client" not in sys.modules and "httpx" not in sys.modules and "advisor.market" not in sys.modules
with redirect_stdout(io.StringIO()):
    assert main(["--forward-demo"]) == 0
assert "advisor.client" not in sys.modules and "advisor.market" not in sys.modules
assert "crypto_advisor.forward_account" not in sys.modules
assert "crypto_advisor.account_readonly" not in sys.modules and "crypto_advisor.account_ledger" not in sys.modules
assert "crypto_advisor.personal_research" not in sys.modules and "crypto_advisor.account_calibration" not in sys.modules
assert "crypto_advisor.account_validation" not in sys.modules
assert "crypto_advisor.public_quotes" not in sys.modules and "crypto_advisor.readiness" not in sys.modules
assert "crypto_advisor.evidence_validation" not in sys.modules and "crypto_advisor.evidence_journal" not in sys.modules
assert all(x not in sys.modules for x in ("crypto_advisor.shadow_collection","crypto_advisor.shadow_acceptance","crypto_advisor.checkpoint_custody","crypto_advisor.deployment"))
import crypto_advisor, advisor, datasource
for package in (crypto_advisor, advisor, datasource):
    assert Path(package.__file__).resolve().is_relative_to(Path(sys.prefix).resolve())
for name in ("advisor_review", "advisor_history", "okx_live_trade", "paper_trade", "backtest"):
    assert importlib.util.find_spec(name) is None
from advisor.history import History
db = Path("test-fixture.db")
try:
    History(db, "fixture", "simulated")
except ValueError as exc:
    assert "Explicit trusted repository" in str(exc)
else:
    raise AssertionError("Installed history inferred a repository")
assert not db.exists()
"""
    run([python, "-I", "-c", probe], outside)
    # A --target-style directory must not infer the whole drive/root as the
    # private protection root. Import the actual wheel from a flat target.
    flat = workspace / "flat-install"
    with zipfile.ZipFile(wheel) as z:
        z.extractall(flat)
    flat_probe = """
import json, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from crypto_advisor import scheduler
from crypto_advisor.cli import main
assert Path(scheduler.__file__).resolve().is_relative_to(Path(sys.argv[1]).resolve())
assert main(["--scheduler-demo"]) == 0
inside = Path(sys.argv[1]).resolve() / "private"
inside.mkdir(mode=0o700)
config = inside / scheduler.CONFIG_NAME
config.write_text("{}", encoding="utf-8")
config.chmod(0o600)
assert main(["--scheduler-init", str(inside)]) == 2
assert not (inside / scheduler.DB_NAME).exists()
from crypto_advisor import persistent_research
assert main(["--persistent-research-init", str(inside)]) == 2
assert not (inside / persistent_research.DB_NAME).exists()
outside = Path(sys.argv[2]).resolve() / "private"
outside.mkdir(mode=0o700)
config = outside / scheduler.CONFIG_NAME
config.write_text("{}", encoding="utf-8")
config.chmod(0o600)
assert main(["--scheduler-init", str(outside)]) == 0
assert main(["--scheduler-tick", str(outside)]) == 0
assert main(["--persistent-research-init", str(outside)]) == 0
assert main(["--persistent-research-tick", str(outside)]) == 0
assert main(["--persistent-research-history", str(outside)]) == 0
from crypto_advisor.account_ledger import AccountLedger, DB_NAME as ACCOUNT_DB
from crypto_advisor.account_readonly import OKXReadOnly
try:
    AccountLedger(inside, create=True)
except ValueError:
    pass
else:
    raise AssertionError("Account store permitted package path")
assert not (inside / ACCOUNT_DB).exists()
store = AccountLedger(outside, create=True)
assert store.history()["total_records"] == 0
from crypto_advisor.personal_research import research_archive
from crypto_advisor.account_calibration import calibration_report
from crypto_advisor.account_validation import validate_archive
from crypto_advisor.research_demo import demo_ledger
from crypto_advisor.public_quotes import collect_quotes
from crypto_advisor.readiness import inspect_mode
from crypto_advisor.evidence_validation import validate_evidence
from crypto_advisor.evidence_journal import EvidenceJournal
from crypto_advisor.shadow_collection import collect_readonly
from crypto_advisor.shadow_acceptance import verify_hour
from crypto_advisor.checkpoint_custody import CheckpointVault
from crypto_advisor.deployment import initialize, capture_hour
for operation in (lambda: initialize(outside), lambda: capture_hour(outside,previous_ms=0),
                  lambda: collect_readonly(key=b"x"*32,previous_ms=0),
                  lambda: verify_hour({},evidence_trust={},trust={},at_ms=0),
                  lambda: CheckpointVault(outside,scope_tag="x",origin="fixture",trust={},expected_checkpoint="x"),
                  lambda: validate_evidence({}, trust={}, now_ms=0),
                  lambda: EvidenceJournal(outside, scope_tag="x", origin="fixture", trust={}, expected_checkpoint="x"),
                  lambda: research_archive(store, demo_ledger()), lambda: calibration_report(store),
                  lambda: validate_archive(store, demo_ledger(), []),
                  lambda: collect_quotes(), lambda: inspect_mode(key=b"x"*32)):
    try:
        operation()
    except ValueError:
        pass
    else:
        raise AssertionError("Default local archive consent bypass")
try:
    OKXReadOnly()
except ValueError:
    pass
else:
    raise AssertionError("Default private account authorization bypass")
"""
    run([python, "-I", "-c", flat_probe, flat, outside], outside)
    print("Isolated installed wheel: both entrypoints match legacy demo byte-for-byte; "
          "import and privacy checks passed.", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, help="Independently prepared clean public source snapshot")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="advisor-dist-") as tmp:
        check(args.source, Path(tmp))
