"""Stored LinkedIn credentials for auto-login.

The password is DPAPI-encrypted (or plain text on systems without DPAPI)
in secrets.yaml on this machine and is only ever typed into LinkedIn's own
login form. It is never returned by the dashboard API (only a masked email
is exposed). Delete the file (or use the Remove button in Settings) to
disable auto-login."""
from pathlib import Path

from core import secretstore

ROOT = Path(__file__).resolve().parent.parent
SECRETS_PATH = ROOT / "secrets.yaml"
USER_KEY = "email"
PASS_KEY = "password"


def load_secrets() -> dict | None:
    return secretstore.load_secrets(SECRETS_PATH, USER_KEY, PASS_KEY)


def configured() -> bool:
    return load_secrets() is not None


def save_secrets(email: str, password: str):
    secretstore.save_secrets(
        SECRETS_PATH, USER_KEY, PASS_KEY, email, password,
        note="Only ever typed into linkedin.com's own login form.")


def clear_secrets():
    secretstore.clear_secrets(SECRETS_PATH)


def masked_email() -> str:
    return secretstore.masked_user(SECRETS_PATH, USER_KEY, PASS_KEY)
