"""Public synthetic demo; temporary private database is deleted on exit."""
import json
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory

from .scheduler import Config, CONFIG_NAME, Scheduler


def scheduler_demo():
    with TemporaryDirectory(prefix="advisor-scheduler-") as tmp:
        directory = Path(tmp).resolve()
        config = directory / CONFIG_NAME
        config.write_text(json.dumps(asdict(Config())), encoding="utf-8")
        config.chmod(0o600)
        clock = lambda: 1800000000
        store = Scheduler(directory, create=True, clock=clock)
        first = store.run_once()
        second = Scheduler(directory, clock=clock).run_once()
        assert first == second
        return second
