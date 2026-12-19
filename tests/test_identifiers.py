import random

from reconciliation.dataset.identifiers import (
    FICTIONAL_BANK,
    iban_valid,
    luhn_valid,
    random_iban,
    random_siren,
    rib_key,
    vat_id,
)


def test_reference_iban_from_the_french_banking_federation() -> None:
    assert rib_key("30006", "00001", "12345678901") == "89"
    assert iban_valid("FR76 3000 6000 0112 3456 7890 189")
    assert not iban_valid("FR76 3000 6000 0112 3456 7890 188")


def test_vat_id_key() -> None:
    assert vat_id("000000000") == "FR12000000000"
    assert vat_id("123456782") == f"FR{(12 + 3 * (123456782 % 97)) % 97:02d}123456782"


def test_random_identifiers_are_valid() -> None:
    rng = random.Random(1)
    for _ in range(500):
        siren = random_siren(rng)
        assert len(siren) == 9
        assert luhn_valid(siren)
        iban = random_iban(rng)
        assert len(iban) == 27
        assert iban[4:9] == FICTIONAL_BANK
        assert iban_valid(iban)
