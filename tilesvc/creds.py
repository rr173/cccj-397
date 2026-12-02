"""Read credentials issued by a replica for one browsing session.

A replica signs a *read credential* for a browsing session.  The credential
names the version the session is pinned to and expires at an absolute time
measured on the injected clock.

Credential verification has two stages:

1. **Local** - every replica holds a signing key, so a credential's
   signature can be checked offline.  This is what lets a replica that has
   been temporarily disconnected from the management service keep serving
   readers holding still-valid credentials.
2. **Authoritative** - when connected, the replica also asks the management
   service whether the credential is revoked / its issuer vetoed.  The
   management service is the only place that decides revocation, so a
   disconnected replica can only ever serve until its readers' credentials
   expire - exactly the guarantee the retraction completion rule relies on.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
from dataclasses import dataclass


@dataclass(frozen=True)
class Credential:
    credential_id: str
    session_id: str
    version_id: int
    issued_by: str  # replica id
    issued_at: float
    expires_at: float
    # opaque signature so a forged / tampered credential can be rejected
    signature: str = ""

    def expired(self, now: float) -> bool:
        return now >= self.expires_at


def _sign(
    secret: bytes,
    credential_id: str,
    session_id: str,
    version_id: int,
    issued_by: str,
    issued_at: float,
    expires_at: float,
) -> str:
    msg = (
        f"{credential_id}|{session_id}|{version_id}|{issued_by}|"
        f"{issued_at!r}|{expires_at!r}"
    ).encode()
    return hmac.new(secret, msg, hashlib.sha256).hexdigest()


def make_credential(
    secret: bytes,
    session_id: str,
    version_id: int,
    issued_by: str,
    issued_at: float,
    ttl: float,
    credential_id: str | None = None,
) -> Credential:
    credential_id = credential_id or new_credential_id()
    expires_at = issued_at + ttl
    sig = _sign(
        secret, credential_id, session_id, version_id, issued_by, issued_at, expires_at
    )
    return Credential(
        credential_id=credential_id,
        session_id=session_id,
        version_id=version_id,
        issued_by=issued_by,
        issued_at=issued_at,
        expires_at=expires_at,
        signature=sig,
    )


def credential_signature_valid(secret: bytes, cred: Credential) -> bool:
    expected = _sign(
        secret,
        cred.credential_id,
        cred.session_id,
        cred.version_id,
        cred.issued_by,
        cred.issued_at,
        cred.expires_at,
    )
    return hmac.compare_digest(expected, cred.signature)


def new_session_id() -> str:
    return "s-" + secrets.token_hex(6)


def new_credential_id() -> str:
    return "c-" + secrets.token_hex(6)
