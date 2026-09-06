"""User configuration loading."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from cockpit.providers import ProviderSettings, registered_names

CONFIG_PATH = Path(os.environ.get("COCKPIT_CONFIG", "~/.config/cockpit/config.toml")).expanduser()


def _load_toml(path: Path) -> dict:
    try:
        import tomllib
    except ModuleNotFoundError:  # pragma: no cover - py3.10 and older
        import tomli as tomllib  # type: ignore[no-redef]
    try:
        with open(path, "rb") as f:
            return tomllib.load(f)
    except Exception:
        return {}


@dataclass
class Config:
    #: provider names in display order; empty means "every registered provider"
    providers: list[str] = field(default_factory=list)
    settings: dict[str, ProviderSettings] = field(default_factory=dict)

    def settings_for(self, name: str) -> ProviderSettings:
        return self.settings.get(name, ProviderSettings())

    def order(self) -> list[str]:
        return self.providers or sorted(registered_names())

    @classmethod
    def load(cls, path: Path | None = None) -> Config:
        path = path or CONFIG_PATH
        if not path.exists():
            return cls()
        data = _load_toml(path)

        raw = data.get("providers", {})
        # `providers = ["copilot", "claude"]` selects and orders; `[providers.x]` configures.
        if isinstance(raw, list):
            names, tables = [str(n) for n in raw], {}
        else:
            tables = {k: v for k, v in raw.items() if isinstance(v, dict)}
            names = [str(n) for n in raw.get("enabled", [])] if "enabled" in raw else list(tables)

        settings: dict[str, ProviderSettings] = {}
        for name, table in tables.items():
            state_dir = table.get("state_dir")
            settings[name] = ProviderSettings(
                enabled=bool(table.get("enabled", True)),
                state_dir=Path(state_dir).expanduser() if state_dir else None,
                resume_args=list(table.get("resume_args", [])),
            )

        # Backwards compatibility: top-level `copilot_args` predates the provider layer.
        legacy = data.get("copilot_args")
        if legacy:
            existing = settings.get("copilot", ProviderSettings())
            if not existing.resume_args:
                existing.resume_args = list(legacy)
            settings["copilot"] = existing

        return cls(providers=names, settings=settings)


@lru_cache(maxsize=1)
def get_config() -> Config:
    return Config.load()
