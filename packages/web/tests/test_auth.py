"""Tests for backend/auth.py: password hashing and signed session tokens."""

from __future__ import annotations

from backend.auth import (
    create_session_token,
    hash_password,
    verify_password,
    verify_session_token,
)


class TestPasswordHashing:
    def test_correct_password_verifies(self):
        h = hash_password("correct horse battery staple")
        assert verify_password("correct horse battery staple", h) is True

    def test_wrong_password_fails(self):
        h = hash_password("correct horse battery staple")
        assert verify_password("wrong password", h) is False

    def test_hash_is_not_the_plaintext(self):
        assert hash_password("secret") != "secret"

    def test_same_password_hashes_differently_each_time(self):
        # bcrypt salts per-call — two hashes of the same password must differ,
        # otherwise a leaked hash table would reveal shared passwords.
        assert hash_password("secret") != hash_password("secret")


class TestSessionTokens:
    def test_round_trips_the_user_id(self):
        token = create_session_token("user-123", secret="s3cr3t")
        assert verify_session_token(token, secret="s3cr3t") == "user-123"

    def test_wrong_secret_is_rejected(self):
        token = create_session_token("user-123", secret="s3cr3t")
        assert verify_session_token(token, secret="different-secret") is None

    def test_tampered_token_is_rejected(self):
        token = create_session_token("user-123", secret="s3cr3t")
        # Flip a character in the middle of the payload segment, not the
        # token's last character — the last char of a base64url signature can
        # occasionally decode to the same bytes when flipped (padding-bit
        # alignment), making that specific mutation flaky.
        mid = len(token) // 2
        tampered = token[:mid] + ("a" if token[mid] != "a" else "b") + token[mid + 1 :]
        assert verify_session_token(tampered, secret="s3cr3t") is None

    def test_garbage_token_is_rejected(self):
        assert verify_session_token("not-a-real-token", secret="s3cr3t") is None

    def test_expired_token_is_rejected(self, monkeypatch):
        import backend.auth as auth_mod

        monkeypatch.setattr(auth_mod, "SESSION_MAX_AGE_SECONDS", 0)
        token = create_session_token("user-123", secret="s3cr3t")

        import time

        time.sleep(1.1)
        assert verify_session_token(token, secret="s3cr3t") is None
