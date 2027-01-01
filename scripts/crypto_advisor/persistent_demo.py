"""Deterministic V2.5b synthetic portfolio trajectory in an ephemeral database."""
from pathlib import Path
from tempfile import TemporaryDirectory

from .persistent_research import ResearchScheduler
from .scheduler import CONFIG_NAME, HOUR


def persistent_demo():
    with TemporaryDirectory(prefix="advisor-research-") as tmp:
        directory = Path(tmp).resolve()
        config = directory / CONFIG_NAME
        config.write_text("{}", encoding="utf-8")
        config.chmod(0o600)
        start = 1800000000
        start -= start % (6 * HOUR)
        now = start
        clock = lambda: now
        store = ResearchScheduler(directory, create=True, clock=clock)
        for offset in range(4):
            now = start + offset * HOUR
            store.run_once()
        restarted = ResearchScheduler(directory, clock=clock)
        restarted.run_once()
        return restarted.history()
