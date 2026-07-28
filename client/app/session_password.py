"""Generates a random session password for a host to hand out to
strangers (project plan, stage 8Ж) - replaces manual typing. A hand-picked
password is exactly the kind of secret humans choose badly (short,
reused, guessable); after stage 8Е.2 the host is the only side that ever
needs to originate one at all - the controller only ever types/pastes
whatever this side displays.
"""

import secrets

# Alphanumeric minus visually ambiguous characters - a password read off a
# screen or dictated over a voice call shouldn't depend on telling apart
# 0/O, 1/l/I. 26 lower + 26 upper + 10 digits = 62, minus these 5 = 57.
_ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
# log2(57) ~= 5.8332 bits/char. Target floor is ~50 bits of entropy
# (comfortably beyond offline GPU/ASIC brute-force reach even after the
# scrypt hardening in verification.py) - ceil(50 / 5.8332) = 9 characters,
# giving 9 * 5.8332 ~= 52.5 bits actual.
_LENGTH = 9


def generate_session_password() -> str:
    return "".join(secrets.choice(_ALPHABET) for _ in range(_LENGTH))
