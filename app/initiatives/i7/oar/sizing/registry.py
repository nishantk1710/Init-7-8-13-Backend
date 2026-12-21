"""Which sizer answers for a method name.

A method name is the value of ``I7_OAR_SIZING_METHOD``. A name with no sizer yet (``oar_model`` until Phase 3) is
refused loudly rather than quietly answered by another method: a switch that silently does something else is worse than
one that is not there.
"""

from __future__ import annotations

from typing import Callable, Type

from app.initiatives.i7.oar.sizing.base import OarSizer


class UnknownSizingMethod(ValueError):
    """The method name is not one the policy allows."""


class SizerNotAvailable(NotImplementedError):
    """The method is allowed but no sizer is registered for it (yet)."""


ALLOWED_METHODS = ("similarity", "oar_statistic", "oar_model")

_SIZERS: dict[str, Type[OarSizer]] = {}


def register(method: str) -> Callable[[Type[OarSizer]], Type[OarSizer]]:
    """Class decorator: make ``cls`` the sizer for ``method``."""

    def decorate(cls: Type[OarSizer]) -> Type[OarSizer]:
        if method not in ALLOWED_METHODS:
            raise UnknownSizingMethod(f"{method!r} is not a sizing method; expected one of {ALLOWED_METHODS}")
        if method in _SIZERS and _SIZERS[method] is not cls:
            raise ValueError(f"a sizer is already registered for {method!r}")
        cls.method = method
        _SIZERS[method] = cls
        return cls

    return decorate


def registered_methods() -> tuple[str, ...]:
    return tuple(method for method in ALLOWED_METHODS if method in _SIZERS)


def sizer_for(method: str) -> OarSizer:
    """A new sizer for ``method``."""
    if method not in ALLOWED_METHODS:
        raise UnknownSizingMethod(f"{method!r} is not a sizing method; expected one of {ALLOWED_METHODS}")
    try:
        return _SIZERS[method]()
    except KeyError:
        raise SizerNotAvailable(f"no sizer is registered for {method!r} yet") from None


def sizer_for_policy(policy) -> OarSizer:
    """The sizer the policy's ``oar_sizing.method`` names."""
    return sizer_for(policy.oar_sizing.method)


def similarity_run_needed(policy) -> bool:
    """Whether the pipeline's ``oar`` stage (the donor-material search) has any use under this policy.

    ``similarity`` sizes from it. Under an own-usage method it is still read for two things: the shadow comparison
    (``I7_OAR_SIZING_SHADOW``) and the labelled donor reference on a criticality review row
    (``I7_OAR_DONOR_FALLBACK_ENABLED``). With none of the three the stage is skipped: it is the slowest in the pipeline and
    nothing would read its result.
    """
    sizing = policy.oar_sizing
    return sizing.method == "similarity" or sizing.shadow or sizing.donor_fallback_enabled
