"""Public keys trusted to sign update manifests (project plan, stage 8Д).

Baked into the build. ``app/updater.py`` (stage 8Д.1) checks every
``version.json`` it downloads against these keys before acting on it - see
``shared/update_manifest.py`` for why the signature matters at all
(breaking into the VPS gets you the .exe and its SHA256; it does not get
you the private key, which never leaves the developer's machine).

Each entry is a base64-encoded raw Ed25519 public key, 32 bytes, exactly
as printed by ``client/gen_release_key.py``.

Why a *tuple of keys* and not one key: rotating a single hard-coded key
would mean visiting every installed machine by hand, because a build that
trusts only the old key can never be talked into accepting anything signed
by the new one. With a list, rotation is two ordinary releases - first one
whose list holds both the old and the new key, then, once that release has
propagated, one whose list holds only the new key. That path has to exist
before it's needed, since the moment you need it (a leaked key) is exactly
the moment you cannot ship a special one-off build.

Key filled in 2026-07-28. The private half lives only at
``%USERPROFILE%\.kddesk\release_key.pem`` on the developer's machine, with
backups kept outside that machine. Losing the private key means every
installed copy of KDDesk stops updating automatically, forever - there is
no recovery for that short of visiting each machine by hand.
"""

TRUSTED_RELEASE_PUBLIC_KEYS: tuple[str, ...] = ("VmtNVPpPyrLV0Nklckk4p+vNm9OVpBjfJgYJJboXlYE=",)
