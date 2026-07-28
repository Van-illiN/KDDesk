from app.session_password import _ALPHABET, _LENGTH, generate_session_password

_AMBIGUOUS_CHARS = set("0O1lI")


def test_generated_password_has_the_expected_length() -> None:
    assert len(generate_session_password()) == _LENGTH


def test_generated_password_uses_only_the_defined_alphabet() -> None:
    password = generate_session_password()
    assert all(char in _ALPHABET for char in password)


def test_alphabet_excludes_visually_ambiguous_characters() -> None:
    assert not (_AMBIGUOUS_CHARS & set(_ALPHABET))


def test_two_generated_passwords_differ() -> None:
    # Not a proof of randomness, but catches an accidentally-deterministic
    # implementation (e.g. a fixed seed or a non-random fallback).
    assert generate_session_password() != generate_session_password()
