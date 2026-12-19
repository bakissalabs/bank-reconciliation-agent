"""Checksum-valid French identifiers: SIREN, intra-EU VAT number, IBAN.

The numbers are random. Any match with a real company or account is a coincidence.
"""

from __future__ import annotations

import random


def luhn_valid(digits: str) -> bool:
    """Luhn check, as used by SIREN and SIRET."""
    total = 0
    for i, char in enumerate(reversed(digits)):
        n = int(char)
        if i % 2 == 1:
            n *= 2
            if n > 9:
                n -= 9
        total += n
    return total % 10 == 0


def random_siren(rng: random.Random) -> str:
    """Return a 9-digit SIREN that passes the Luhn check."""
    body = f"{rng.randrange(10**7, 10**8):08d}"
    for last in range(10):
        candidate = body + str(last)
        if luhn_valid(candidate):
            return candidate
    raise AssertionError("one Luhn digit always exists")


def vat_id(siren: str) -> str:
    """French VAT number: FR, a 2-digit key, then the SIREN."""
    key = (12 + 3 * (int(siren) % 97)) % 97
    return f"FR{key:02d}{siren}"


def rib_key(bank: str, branch: str, account: str) -> str:
    """The 2-digit key of a French RIB, for a numeric account number."""
    return f"{97 - ((89 * int(bank) + 15 * int(branch) + 3 * int(account)) % 97):02d}"


def iban_check_digits(country: str, bban: str) -> str:
    """ISO 13616 check digits (mod 97-10)."""
    rearranged = bban + country + "00"
    numeric = "".join(str(int(c, 36)) for c in rearranged)
    return f"{98 - int(numeric) % 97:02d}"


def iban_valid(iban: str) -> bool:
    """Mod 97 check over the whole IBAN."""
    compact = iban.replace(" ", "")
    rearranged = compact[4:] + compact[:4]
    return int("".join(str(int(c, 36)) for c in rearranged)) % 97 == 1


# 99999 is not an assigned French bank code, so the accounts cannot be real.
FICTIONAL_BANK = "99999"


def random_iban(rng: random.Random) -> str:
    """A French IBAN on a fictional bank code, with valid RIB key and check digits."""
    branch = f"{rng.randrange(1, 10**5):05d}"
    account = f"{rng.randrange(10**10, 10**11):011d}"
    bban = FICTIONAL_BANK + branch + account + rib_key(FICTIONAL_BANK, branch, account)
    return "FR" + iban_check_digits("FR", bban) + bban
