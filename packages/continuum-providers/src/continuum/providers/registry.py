"""Provider discovery by entry point.

Providers are found through the ``continuum.providers`` entry point group, so a
third party ships one as an ordinary pip package and it appears in
``continuum providers`` with no change to Continuum itself. The built-in
``local`` and ``docker`` providers are registered exactly the same way as an
external one would be -- there is no privileged path.
"""

from __future__ import annotations

from importlib.metadata import entry_points
from typing import TYPE_CHECKING

from .base import Provider, ProviderError, ProviderNotFound

if TYPE_CHECKING:  # pragma: no cover
    pass

ENTRY_POINT_GROUP = "continuum.providers"

_cache: dict[str, type[Provider]] | None = None
_manual: dict[str, type[Provider]] = {}


def register(name: str, cls: type[Provider]) -> None:
    """Register a provider in-process, for tests and embedding."""
    _manual[name] = cls
    if _cache is not None:
        _cache[name] = cls


def discover(*, refresh: bool = False) -> dict[str, type[Provider]]:
    """All known provider classes, keyed by name."""
    global _cache
    if _cache is not None and not refresh:
        return dict(_cache)

    found: dict[str, type[Provider]] = {}
    for ep in entry_points(group=ENTRY_POINT_GROUP):
        try:
            loaded = ep.load()
        except Exception as exc:  # a broken third-party plugin must not be fatal
            raise ProviderError(
                f"provider entry point {ep.name!r} failed to load: {exc}"
            ) from exc
        if not (isinstance(loaded, type) and issubclass(loaded, Provider)):
            raise ProviderError(
                f"provider entry point {ep.name!r} is not a Provider subclass"
            )
        found[ep.name] = loaded

    found.update(_manual)
    _cache = found
    return dict(found)


def get_provider(name: str, **kwargs: object) -> Provider:
    """Instantiate the provider registered as ``name``."""
    providers = discover()
    cls = providers.get(name)
    if cls is None:
        available = ", ".join(sorted(providers)) or "none"
        raise ProviderNotFound(f"unknown provider {name!r}; available: {available}")
    return cls(**kwargs)  # type: ignore[arg-type]


def available() -> list[str]:
    return sorted(discover())
