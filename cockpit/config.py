"""User configuration loading."""

from __future__ import annotations

import fnmatch
import os
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from cockpit.providers import ProviderError, ProviderSettings, registered_names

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
    #: provider instance names in display order; empty means "every registered provider"
    providers: list[str] = field(default_factory=list)
    settings: dict[str, ProviderSettings] = field(default_factory=dict)
    #: named groups of provider instance names (e.g. personal = ["claude-personal", "agy-personal"])
    scopes: dict[str, list[str]] = field(default_factory=dict)
    #: glob patterns matched against session cwd to hide noise (e.g. smoke tests)
    exclude_cwd: list[str] = field(default_factory=list)

    def settings_for(self, name: str) -> ProviderSettings:
        return self.settings.get(name, ProviderSettings())

    def order(self) -> list[str]:
        return self.providers or sorted(registered_names())

    def known_provider_names(self) -> set[str]:
        return set(self.providers) | set(self.settings) | set(registered_names())

    def is_excluded_cwd(self, cwd: str) -> bool:
        if not cwd or not self.exclude_cwd:
            return False
        for pattern in self.exclude_cwd:
            expanded = os.path.expanduser(pattern)
            if fnmatch.fnmatch(cwd, expanded):
                return True
        return False

    def expand_selection(
        self,
        providers: list[str] | None = None,
        scopes: list[str] | None = None,
    ) -> list[str] | None:
        """Resolve ``-p/--provider`` and ``-s/--scope`` into a flat provider list.

        Returns None when neither is supplied (meaning "all configured providers").
        Raises :class:`ProviderError` on an unknown scope name rather than guessing.
        """
        if not providers and not scopes:
            return None

        selected: list[str] = []
        seen: set[str] = set()

        def add(name: str) -> None:
            if name not in seen:
                seen.add(name)
                selected.append(name)

        for scope in scopes or []:
            if scope not in self.scopes:
                known = ", ".join(sorted(self.scopes)) or "(none configured)"
                raise ProviderError(f"Unknown scope '{scope}'. Configured scopes: {known}.")
            for name in self.scopes[scope]:
                add(name)

        for name in providers or []:
            add(name)

        return selected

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
            if "enabled" in raw:
                names = [str(n) for n in raw.get("enabled", [])]
            elif "order" in data and isinstance(data["order"], list):
                names = [str(n) for n in data["order"]]
            else:
                names = list(tables)

        settings: dict[str, ProviderSettings] = {}
        for name, table in tables.items():
            state_dir = table.get("state_dir")
            settings[name] = ProviderSettings(
                enabled=bool(table.get("enabled", True)),
                type=str(table["type"]) if table.get("type") else None,
                label=str(table["label"]) if table.get("label") else None,
                binary=str(table["binary"]) if table.get("binary") else None,
                state_dir=Path(state_dir).expanduser() if state_dir else None,
                resume_args=list(table.get("resume_args", [])),
                profile=str(table["profile"]) if table.get("profile") else None,
            )

        raw_scopes = data.get("scopes", {})
        scopes: dict[str, list[str]] = {}
        if isinstance(raw_scopes, dict):
            for scope_name, members in raw_scopes.items():
                if isinstance(members, list):
                    scopes[str(scope_name)] = [str(m) for m in members]

        raw_exclude = data.get("exclude_cwd", [])
        exclude_cwd = [str(p) for p in raw_exclude] if isinstance(raw_exclude, list) else []

        # Backwards compatibility: top-level `copilot_args` predates the provider layer.
        legacy = data.get("copilot_args")
        if legacy:
            existing = settings.get("copilot", ProviderSettings())
            if not existing.resume_args:
                existing.resume_args = list(legacy)
            settings["copilot"] = existing

        return cls(providers=names, settings=settings, scopes=scopes, exclude_cwd=exclude_cwd)


@lru_cache(maxsize=1)
def get_config() -> Config:
    return Config.load()
