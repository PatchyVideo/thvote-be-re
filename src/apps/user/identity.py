"""Identity-provider rules shared by the user module.

Single home for:
- ``IdentityProvider``: the closed set of authentication sources stored in
  ``user_identity.provider`` (mirrored by a CHECK constraint on the table).
- ``normalize_subject``: how a raw identifier becomes the canonical
  ``subject`` string used for uniqueness and lookup.
- ``vote_eligible_providers``: which providers' verified identities grant a
  vote token (configurable; see spec §4 / §11).

Adding a provider = add an enum member here + widen the CHECK constraint in
a migration.  Nothing else in the codebase should branch on provider names.
"""

from __future__ import annotations

import re
from enum import StrEnum

from src.common.config import get_settings


class IdentityProvider(StrEnum):
    EMAIL = "email"
    PHONE = "phone"
    QQ = "qq"
    THBWIKI = "thbwiki"


PROVIDER_VALUES: tuple[str, ...] = tuple(p.value for p in IdentityProvider)
_MAINLAND_PHONE = re.compile(r"1[3-9][0-9]{9}")


def normalize_subject(provider: IdentityProvider, raw: str) -> str:
    """Return the canonical subject for *raw* under *provider*.

    - email: trimmed + lower-cased (the legacy Rust gateway lower-cased too).
    - phone: mainland China mobile number, with optional +86, stored as 11 digits.
    - qq / thbwiki: opaque provider-issued ids, kept verbatim.

    Raises ``ValueError`` on an empty subject so a blank never reaches the
    unique constraint.
    """
    if provider is IdentityProvider.PHONE:
        subject = raw.strip().removeprefix("+86").strip()
        if not _MAINLAND_PHONE.fullmatch(subject):
            raise ValueError("invalid mainland mobile phone number")
    elif provider is IdentityProvider.EMAIL:
        subject = raw.strip()
        subject = subject.lower()
    else:
        subject = raw
    if not subject:
        raise ValueError(f"empty subject for provider {provider.value}")
    return subject


def subject_lookup_forms(provider: str, canonical: str) -> tuple[str, ...]:
    """Also find historical identities stored with the documented +86 prefix."""
    if provider == IdentityProvider.PHONE and _MAINLAND_PHONE.fullmatch(canonical):
        return (canonical, f"+86{canonical}", f"+86 {canonical}")
    return (canonical,)


def vote_eligible_providers() -> set[IdentityProvider]:
    """Providers whose verified identity grants a vote token.

    Read from ``settings.vote_eligible_providers`` (default email + phone,
    matching the legacy Rust rule).  Unknown names are ignored so a typo in
    Nacos narrows eligibility instead of crashing login.
    """
    configured = get_settings().vote_eligible_providers
    result: set[IdentityProvider] = set()
    for name in configured:
        try:
            result.add(IdentityProvider(name.strip().lower()))
        except ValueError:
            continue
    return result
