"""Settings from environment variables, optionally loaded from a git-ignored .env file at the repo root."""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
CONFIG_DIR = REPO_ROOT / "config"


def load_dotenv(path: Path = REPO_ROOT / ".env") -> None:
    """Set KEY=VALUE lines from .env into os.environ without overriding variables already set."""
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


@dataclass(frozen=True)
class Settings:
    server: str
    user: str
    password_file: Path
    output_dir: Path

    @classmethod
    def from_env(cls) -> "Settings":
        load_dotenv()
        missing = [k for k in ("WIMS_SERVER", "WIMS_USER", "WIMS_PASSWORD_FILE") if not os.environ.get(k)]
        if missing:
            raise RuntimeError(f"Set {', '.join(missing)} in .env (see .env.example).")
        default_out = Path.home() / "OneDrive - Azuria" / "Documents" / "Process Energy Analyst"
        return cls(
            server=os.environ["WIMS_SERVER"],
            user=os.environ["WIMS_USER"],
            password_file=Path(os.environ["WIMS_PASSWORD_FILE"]),
            output_dir=Path(os.environ.get("ENERGY_OUTPUT_DIR") or default_out),
        )


def load_toml(name: str) -> dict:
    with open(CONFIG_DIR / name, "rb") as fh:
        return tomllib.load(fh)
