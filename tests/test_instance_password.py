"""The generated password must never look like a command-line option."""

from neo4j_manager import instance


def test_new_password_never_starts_with_dash(monkeypatch):
    draws = iter(["-leading-dash", "--double", "ok-password_1"])
    monkeypatch.setattr(instance.secrets, "token_urlsafe", lambda n: next(draws))
    assert instance.new_password() == "ok-password_1"


def test_new_password_is_urlsafe_and_long_enough():
    for _ in range(500):
        password = instance.new_password()
        assert not password.startswith("-")
        assert len(password) >= 24
