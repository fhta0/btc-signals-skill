from dataclasses import dataclass, field
import os

HOSTS = frozenset({"www.okx.com", "openapi.okx.com", "us.okx.com", "eea.okx.com"})


@dataclass(frozen=True, repr=False)
class Config:
    api_key: str = field(repr=False)
    secret_key: str = field(repr=False)
    passphrase: str = field(repr=False)
    host: str
    demo: bool = False

    def __post_init__(self):
        if self.host not in HOSTS:
            raise ValueError("OKX_API_HOST must be a supported official regional hostname.")
        if not all(x and x.strip() and not any(c in x for c in "\r\n") for x in
                   (self.api_key, self.secret_key, self.passphrase)):
            raise ValueError("Missing or invalid OKX credentials.")

    @classmethod
    def from_env(cls):
        names = ("OKX_API_KEY", "OKX_API_SECRET", "OKX_API_PASSPHRASE", "OKX_API_HOST")
        missing = [name for name in names if not os.environ.get(name, "").strip()]
        if missing:
            raise ValueError("Missing local environment variables: " + ", ".join(missing))
        demo = os.environ.get("OKX_DEMO", "0")
        if demo not in ("0", "1"):
            raise ValueError("OKX_DEMO must be 0 or 1.")
        return cls(*(os.environ[n] for n in names), demo=demo == "1")
