"""Provider registry.

To add an agent backend: create ``cockpit/providers/<name>.py``, subclass
:class:`~cockpit.providers.base.Provider`, decorate it with ``@register``, and import
it below. See ``docs/adding-a-provider.md``.
"""

from __future__ import annotations

from cockpit.providers.base import (
    Capability,
    ForkResult,
    NotSupportedError,
    Provider,
    ProviderError,
    ProviderSettings,
)

_REGISTRY: dict[str, type[Provider]] = {}


def register(cls: type[Provider]) -> type[Provider]:
    """Class decorator that makes a provider known to cockpit."""
    _REGISTRY[cls.name] = cls
    return cls


def registered_names() -> list[str]:
    return list(_REGISTRY)


def provider_class(name: str) -> type[Provider] | None:
    return _REGISTRY.get(name)


def build(name: str, settings: ProviderSettings | None = None) -> Provider:
    backend_type = settings.type if settings and settings.type else name
    cls = _REGISTRY.get(backend_type)
    if cls is None:
        known = ", ".join(sorted(_REGISTRY)) or "(none)"
        raise ProviderError(f"Unknown provider '{backend_type}'. Known providers: {known}.")
    return cls(settings, name=name)


# Registration side effects. Keep imports at the bottom: provider modules import
# from this package.
from cockpit.providers import antigravity as _antigravity  # noqa: E402,F401
from cockpit.providers import claude as _claude  # noqa: E402,F401
from cockpit.providers import codex as _codex  # noqa: E402,F401
from cockpit.providers import copilot as _copilot  # noqa: E402,F401

__all__ = [
    "Capability",
    "ForkResult",
    "NotSupportedError",
    "Provider",
    "ProviderError",
    "ProviderSettings",
    "build",
    "provider_class",
    "register",
    "registered_names",
]
