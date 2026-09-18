import pytest

from hearth import pii
from hearth.pii import Redactor, SafeText, scan


def kinds(text):
    return [f.kind for f in scan(text)]


def redact(text, **kw):
    return Redactor(**kw).redact(text).text


# --- validators -----------------------------------------------------------------------------

def test_luhn():
    assert pii.luhn_ok("4111 1111 1111 1111")
    assert not pii.luhn_ok("4111 1111 1111 1112")
    assert not pii.luhn_ok("0000 0000 0000 0000")  # single repeated digit


def test_iban():
    assert pii.iban_ok("GB82 WEST 1234 5698 7654 32")
    assert pii.iban_ok("DE89370400440532013000")
    assert not pii.iban_ok("GB82 WEST 1234 5698 7654 33")


def test_verhoeff():
    assert pii.verhoeff_ok("2363")  # textbook example: 236 + check digit 3
    assert not pii.verhoeff_ok("2364")


# --- detectors: things that MUST be caught --------------------------------------------------

@pytest.mark.parametrize("text, kind", [
    ("mail me at Jane.Doe+work@example.co.uk today", "EMAIL"),
    ("call +1 (415) 555-0134 tonight", "PHONE"),
    ("call 415-555-0134", "PHONE"),
    ("whatsapp +91 98765 43210", "PHONE"),
    ("+442071838750", "PHONE"),
    ("card 4111-1111-1111-1111 exp 12/29", "CARD"),
    ("amex 3782 822463 10005", "CARD"),
    ("IBAN: GB82 WEST 1234 5698 7654 32", "IBAN"),
    ("ssn 123-45-6789", "SSN"),
    ("SSN: 123456789", "SSN"),
    ("server at 192.168.1.20", "IP"),
    ("v6 2001:db8::8a2e:370:7334 up", "IP"),
    ("key sk-ant-api03-abcdefghijklmnopqrstuvwx", "SECRET"),
    ("OPENAI sk-proj-abcdefghijklmnopqrstuvwxyz0123", "SECRET"),
    ("AKIAIOSFODNN7EXAMPLE", "SECRET"),
    ("token ghp_" + "a" * 36, "SECRET"),
    ("jwt eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N", "SECRET"),
    ("https://admin:hunter2@db.example.com/x", "SECRET"),
    ("wifi password: CorrectHorse42", "SECRET"),
    ("PIN = 4821", "SECRET"),
    ("-----BEGIN RSA PRIVATE KEY-----\nMIIE\n-----END RSA PRIVATE KEY-----", "PRIVATE_KEY"),
    ("my passport number: K1234567", "GOV_ID"),
    ("Driver's license D1234-5678", "GOV_ID"),
    ("PAN ABCPE1234F", "PAN"),
    ("aadhaar 2345 6789 0124", "AADHAAR"),
    ("eth 0x52908400098527886E0F7030069857D2E4169EE7", "CRYPTO"),
    ("btc bc1qar0srrr7xfkvy5l643lydnw9re59gtzzwf5mdq", "CRYPTO"),
    ("btc 1BvBMSEYstWetqTFn5Au4m4GFg7xJaNVN2", "CRYPTO"),
])
def test_detects(text, kind):
    assert kind in kinds(text)


def test_aadhaar_requires_valid_checksum():
    assert "AADHAAR" in kinds("2345 6789 0124")
    assert "AADHAAR" not in kinds("2345 6789 0125")


# --- detectors: look-alikes that must NOT be caught -----------------------------------------

@pytest.mark.parametrize("text", [
    "meeting on 2026-09-17 at 14:30",
    "due 17/09/2026",
    "order #1234567890123",
    "timestamp 1758100000",
    "version 3.14.3 released",
    "times 12:30:45 and 08:15",
    "call me in 10 minutes",
    "room 404, floor 3",
    "total $1,234.56",
    "card ending 1111",
    "4111 1111 1111 1112",
    "the password is in the vault",
    "a passport photo",
    "email me later",
    "ISBN 978-3-16-148410-0",
    "zip 94107-1234",
    "ratio 16:9",
])
def test_ignores_lookalikes(text):
    assert kinds(text) == []


def test_email_wins_over_phone_digits():
    assert kinds("reach 4155550134@txt.example.com") == ["EMAIL"]


# --- redaction ------------------------------------------------------------------------------

def test_redaction_numbers_repeated_values_consistently():
    text = "Sam (sam@x.com) cc Ana (ana@x.com); reply to SAM@x.com"
    assert redact(text) == "Sam ([EMAIL_1]) cc Ana ([EMAIL_2]); reply to [EMAIL_1]"


def test_phone_numbering_ignores_formatting():
    out = redact("+1 415 555 0134 or +1-415-555-0134")
    assert out == "[PHONE_1] or [PHONE_1]"


def test_redaction_keeps_surrounding_text_and_reports_kinds():
    safe = Redactor().redact("Pay 4111 1111 1111 1111, call 415-555-0134.")
    assert safe.text == "Pay [CARD_1], call [PHONE_1]."
    assert safe.kinds == {"CARD", "PHONE"}


def test_secret_value_only_is_redacted():
    assert redact("password: hunter2 please") == "password: [SECRET_1] please"


@pytest.mark.parametrize("text", [
    "password: hunter2, card 4111 1111 1111 1111, mail a@b.io, ip 10.0.0.1",
    "passport: K1234567 and +44 20 7183 8750",
])
def test_redaction_is_idempotent(text):
    once = redact(text)
    assert redact(once) == once
    assert scan(once) == []


def test_clean_text_is_unchanged():
    text = "Planning a trip to Lisbon with Sam in October."
    safe = Redactor().redact(text)
    assert safe.text == text and safe.kinds == frozenset()


def test_hard_identifier():
    r = Redactor()
    assert r.has_hard_identifier("ssn 123-45-6789")
    assert not r.has_hard_identifier("mail a@b.io, call 415-555-0134")


# --- deny terms -----------------------------------------------------------------------------

def test_deny_terms_block_redaction():
    r = Redactor(deny_terms=["therapy", "Project Falcon"])
    with pytest.raises(pii.DeniedContent):
        r.redact("Notes from THERAPY session")
    with pytest.raises(pii.DeniedContent):
        r.redact("status of project falcon")
    assert r.redact("physiotherapy appointment").text == "physiotherapy appointment"
    assert r.denied_term("Project Falconry") is None


def test_empty_deny_terms_ignored():
    r = Redactor(deny_terms=["", "  "])
    assert r.denied_term("anything") is None


def test_deny_error_does_not_echo_term():
    with pytest.raises(pii.DeniedContent) as e:
        Redactor(deny_terms=["secretproject"]).redact("about secretproject")
    assert "secretproject" not in str(e.value)


# --- SafeText -------------------------------------------------------------------------------

def test_safetext_cannot_be_constructed_directly():
    with pytest.raises(TypeError):
        SafeText("raw")
    with pytest.raises(TypeError):
        SafeText("raw", _mint=object())


def test_safetext_concatenation():
    r = Redactor()
    joined = r.redact("a@b.io ") + r.redact("call 415-555-0134")
    assert isinstance(joined, SafeText)
    assert joined.kinds == {"EMAIL", "PHONE"}
    with pytest.raises(TypeError):
        r.redact("x") + "raw"


@pytest.mark.parametrize("text", [
    "call 9876543210 tonight", "whatsapp 919876543210", "landline 09876543210",
    "numbers: 7012345678, 8123456789",
])
def test_bare_indian_mobiles_are_phones(text):
    assert "PHONE" in kinds(text)
    assert not any(ch.isdigit() for ch in redact(text).replace("_1", "").replace("_2", ""))


@pytest.mark.parametrize("text", [
    "timestamp 1758100000", "order 5123456789", "id 98765432101234", "pin code 560001",
    "@98765432101234 congrats",
])
def test_indian_mobile_rule_spares_lookalikes(text):
    assert "PHONE" not in kinds(text)
