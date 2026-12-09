"""Verified account phone numbers and exact admin lookup."""
import re
import unicodedata


def normalize_phone(value: str | None) -> str | None:
    if not isinstance(value, str):
        return None
    number = re.sub(r"[\s().-]+", "", unicodedata.normalize("NFKC", value))
    if number.startswith("00"):
        number = number[2:]
    number = number.removeprefix("+")
    return f"+{number}" if re.fullmatch(r"[1-9][0-9]{6,14}", number) else None


def phone_candidates(value: str | None) -> list[str]:
    """Stored forms a typed phone number may match.

    Operators type mainland numbers without a country code, while accounts
    keep the verified E.164 form, so a bare mainland mobile also tries +86.
    """
    if not isinstance(value, str):
        return []
    digits = re.sub(r"[\s().-]+", "", unicodedata.normalize("NFKC", value))
    found = [f"+86{digits}"] if re.fullmatch(r"1[3-9][0-9]{9}", digits) else []
    number = normalize_phone(value)
    return found + [number] if number and number not in found else found


def verified_phone(claims: dict) -> str | None:
    if claims.get("phone_number_verified") is True:
        return normalize_phone(claims.get("phone_number"))
    return None
