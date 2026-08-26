"""The Continuum control plane: sessions, attach, leases, model gateway."""

from .gateway import (
    BUILTIN_BACKENDS,
    AnthropicBackend,
    Backend,
    Completion,
    EchoBackend,
    ModelGateway,
    OpenAICompatibleBackend,
    UnknownRole,
)
from .runner import SessionRunner
from .service import ControlPlane, SessionNotFound

__all__ = [
    "BUILTIN_BACKENDS",
    "AnthropicBackend",
    "Backend",
    "Completion",
    "ControlPlane",
    "EchoBackend",
    "ModelGateway",
    "OpenAICompatibleBackend",
    "SessionNotFound",
    "SessionRunner",
    "UnknownRole",
]


def create_app(*args, **kwargs):
    """Lazy re-export so importing the package does not require FastAPI."""
    from .app import create_app as _create_app

    return _create_app(*args, **kwargs)
