"""Resolving secret *references* into values, as late as possible.

The spec and lockfile only ever hold references (``env://GH_TOKEN``). Values are
fetched here, at the moment an environment is realised, and handed straight to
the provider.

Resolved values must never reach the journal. Nothing in this module returns
anything the event schema accepts, and :func:`redact` exists for the one place
that legitimately needs to *mention* a secret in an event: masking it.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote, urlparse

from .spec import SecretRef


class SecretError(RuntimeError):
    """A secret reference could not be resolved."""


@dataclass(frozen=True)
class ResolvedSecret:
    name: str
    value: str

    def __repr__(self) -> str:  # pragma: no cover - defensive
        return f"ResolvedSecret(name={self.name!r}, value='***')"


def resolve_one(ref: SecretRef, *, root: Path | None = None) -> ResolvedSecret:
    """Resolve a single reference.

    Supported schemes: ``env://VAR``, ``file://path``, ``keyring://service/key``.
    ``vault://`` is accepted by the spec but not implemented here; it raises a
    clear error rather than silently yielding an empty secret.
    """
    parsed = urlparse(ref.from_)
    scheme = parsed.scheme

    if scheme == "env":
        var = parsed.netloc or parsed.path.lstrip("/")
        value = os.environ.get(var)
        if value is None:
            raise SecretError(f"secret {ref.name!r}: environment variable {var!r} is not set")
        return ResolvedSecret(ref.name, value)

    if scheme == "file":
        raw = f"{parsed.netloc}{parsed.path}" if parsed.netloc else parsed.path
        path = Path(unquote(raw)).expanduser()
        if not path.is_absolute() and root is not None:
            path = root / path
        if not path.exists():
            raise SecretError(f"secret {ref.name!r}: no file at {path}")
        return ResolvedSecret(ref.name, path.read_text().strip())

    if scheme == "keyring":
        try:
            import keyring  # type: ignore[import-not-found]
        except ImportError as exc:
            raise SecretError(
                f"secret {ref.name!r} uses keyring://, but the 'keyring' package is not installed"
            ) from exc
        service = parsed.netloc
        key = parsed.path.lstrip("/")
        value = keyring.get_password(service, key)
        if value is None:
            raise SecretError(f"secret {ref.name!r}: keyring has no {key!r} for {service!r}")
        return ResolvedSecret(ref.name, value)

    if scheme == "vault":
        raise SecretError(
            f"secret {ref.name!r}: vault:// references are not implemented in this build"
        )

    raise SecretError(f"secret {ref.name!r}: unknown scheme {scheme!r}")


def resolve(refs: list[SecretRef], *, root: Path | None = None) -> dict[str, str]:
    """Resolve every reference, reporting *all* failures at once.

    Failing one at a time turns first-run setup into a guessing game, so this
    collects the lot and raises with the full list.
    """
    values: dict[str, str] = {}
    problems: list[str] = []
    for ref in refs:
        try:
            resolved = resolve_one(ref, root=root)
        except SecretError as exc:
            problems.append(str(exc))
        else:
            values[resolved.name] = resolved.value
    if problems:
        raise SecretError("could not resolve secrets:\n  - " + "\n  - ".join(problems))
    return values


def redact(text: str, secrets: dict[str, str]) -> str:
    """Mask any secret value appearing in ``text``.

    Applied to anything an agent produces before it reaches the journal: agents
    do echo their environment back at you, and the journal is replayed to
    phones.
    """
    for name, value in secrets.items():
        if value and value in text:
            text = text.replace(value, f"***{name}***")
    return text
