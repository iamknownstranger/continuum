"""Provider plugins: the layer that makes one spec run on any substrate."""

from .base import (
    Capabilities,
    Channel,
    ExecResult,
    Handle,
    Provider,
    ProviderError,
    ProviderNotFound,
    Resolution,
    SnapshotCapable,
)
from .reconcile import Action, Plan, apply, destroy, plan
from .registry import available, discover, get_provider, register

__all__ = [
    "Action",
    "Capabilities",
    "Channel",
    "ExecResult",
    "Handle",
    "Plan",
    "Provider",
    "ProviderError",
    "ProviderNotFound",
    "Resolution",
    "SnapshotCapable",
    "apply",
    "available",
    "destroy",
    "discover",
    "get_provider",
    "plan",
    "register",
]
