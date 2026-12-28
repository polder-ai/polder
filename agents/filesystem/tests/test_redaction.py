"""Redaction tests. All strings are synthetic — never a real secret.

The false-POSITIVE tests matter more than the true positives: a missed secret
exposes one value, while an over-eager detector silently shreds legitimate
documentation across thousands of files and trains everyone to ignore ******.

The known-false-negative tests are deliberate. They pin the LIMITS of content
redaction as a reviewable contract, so nobody reads this suite as a promise
that the corpus is clean.

Many fixtures are Dutch on purpose (keys such as ``wachtwoord``, ``sleutel``,
``pincode``, and ``toegangscode``, and Dutch prose sentences): the default key
and separator patterns cover Dutch documentation as well, and these cases keep
that coverage from regressing.
"""

import json
import time

import pytest

from polder_agent_filesystem.config import ParserExtensionConfig, ParsersConfig, RedactionConfig
from polder_agent_filesystem.processor.parser_registry import extract_text
from polder_agent_filesystem.processor.redaction import redact_text, redact_value


@pytest.fixture
def cfg() -> RedactionConfig:
    return RedactionConfig()


# --- Tier 1: key-aware ------------------------------------------------------


@pytest.mark.parametrize(
    "key",
    [
        "password",
        "Password",
        "wachtwoord",  # Dutch: covered by the default patterns
        "pwd",
        "pw",
        "secret",
        "apiKey",
        "api_key",
        "token",
        "credential",
        "passphrase",
        "clientSecret",
        "connectionString",
        "privateKey",
        "community",
        "sleutel",  # Dutch
    ],
)
def test_strong_key_redacts_regardless_of_value(key, cfg):
    """The value is never inspected: plaintext and base64 must fare alike."""
    for value in ["hunter2", "aG9yc2ViYXR0ZXJ5c3RhcGxl", "x" * 40]:
        out, hit = redact_value(key, value, cfg)
        assert hit, f"{key}={value!r} not redacted"
        assert out == "******", f"{key}={value!r} not redacted"


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("Key", "4"),  # a product-key ID column, not a secret
        ("password", ""),  # empty
        ("password", "${DB_PASS}"),  # env placeholder, not the secret itself
        ("password", "true"),
        ("apiKey", "550e8400-e29b-41d4-a716-446655440000"),  # a GUID identifier
    ],
)
def test_benign_values_are_left_alone(key, value, cfg):
    out, hit = redact_value(key, value, cfg)
    assert not hit
    assert out == value


@pytest.mark.parametrize(
    "key",
    [
        "author",  # contains 'auth'
        "certification",  # contains 'cert'
        "Secretariat",  # contains 'secret'... but as an ordinary word
        "keyboard",  # contains 'key'
        "monkeys",
    ],
)
def test_words_that_merely_contain_a_trigger_are_not_redacted(key, cfg):
    """These are common file names and column headers in real document
    collections. Shredding them is a worse outcome than missing a secret."""
    out, hit = redact_value(key, "ordinary documentation value", cfg)
    assert not hit, f"{key!r} false-positived"
    assert out == "ordinary documentation value"


def test_secretariat_is_not_redacted_even_with_a_long_value(cfg):
    # File names such as 'Rack_10_North_ExecutiveSecretariat.docx' are common.
    out, hit = redact_value("ExecutiveSecretariat", "Rack 10 North", cfg)
    assert not hit
    assert out == "Rack 10 North"


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("pincode", "8812"),
        ("PinCode", "8812"),
        ("pin_code", "0000"),
        ("pin-code", "4471"),
        ("toegangscode", "4471"),
        ("Toegangscode", "4471-9926"),
        ("pin", "8812"),
        ("PIN", "8812"),
        ("pincodes", "8812"),
    ],
)
def test_pin_keys_redact_all_digit_values(key, value, cfg):
    """A PIN or door code IS a number, so the benign all-digits rule that spares
    an ID column under other keys must not spare it here (issue #1)."""
    out, hit = redact_value(key, value, cfg)
    assert hit, f"{key}={value!r} not redacted"
    assert out == "******"


def test_pin_keys_still_spare_placeholders(cfg):
    out, hit = redact_value("pincode", "${DOOR_PIN}", cfg)
    assert not hit
    assert out == "${DOOR_PIN}"


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("pincode_length", "6"),  # describes a code, does not hold one
        ("toegangscode_id", "42"),
        ("PinCodeHint", "1234"),
        ("pin", "7"),  # a GPIO pin number, below min_pin_len
        ("spin", "1500"),  # 'pin' inside a word
        ("gpioPin", "1234"),
    ],
)
def test_numeric_keys_are_anchored_and_need_min_pin_len_digits(key, value, cfg):
    out, hit = redact_value(key, value, cfg)
    assert not hit, f"{key}={value!r} false-positived"
    assert out == value


# --- Tier 2: value-shape ----------------------------------------------------


def test_pem_private_key_block_is_removed(cfg):
    text = (
        "For the AS2 link:\n"
        "-----BEGIN RSA PRIVATE KEY-----\n"  # gitleaks:allow (synthetic test key)
        "MIIEowIBAAKCAQEAxyz123nepdata\nabcd\n"
        "-----END RSA PRIVATE KEY-----\n"
        "Then restart."
    )
    out, hits = redact_text(text, cfg)
    assert hits >= 1
    assert "BEGIN RSA PRIVATE KEY" not in out
    assert "MIIEowIBAAKCAQEAxyz123nepdata" not in out
    assert "Then restart." in out  # context survives


def test_jwt_is_removed(cfg):
    text = (
        "Authorization: Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9."
        "eyJzdWIiOiIxMjM0NTY3ODkwIn0.dBjftJeZ4CVPmB92K27uhbUJU1p1r-nepdata"
    )
    out, hits = redact_text(text, cfg)
    assert hits >= 1
    assert "eyJhbGciOiJIUzI1NiIs" not in out


def test_connection_string_password_redacted_label_kept(cfg):
    text = "Server=db01;Database=orders;User Id=svc;Password=Summer2024!;"
    out, hits = redact_text(text, cfg)
    assert hits >= 1
    assert "Summer2024!" not in out
    assert "Password=" in out  # label survives -> still classifiable
    assert "Server=db01" in out


def test_url_embedded_credentials_redacted(cfg):
    text = "Connect via https://svc:Pa55w0rdX@gateway.example.test/api"
    out, hits = redact_text(text, cfg)
    assert hits >= 1
    assert "Pa55w0rdX" not in out
    assert "gateway.example.test" in out


@pytest.mark.parametrize(
    ("line", "secret"),
    [
        ("password: hunter2xyz", "hunter2xyz"),
        ("Password = Summer2024!", "Summer2024!"),
        ("wachtwoord: Summer2024!", "Summer2024!"),  # Dutch label
        ("Wachtwoord = Summer2024!", "Summer2024!"),  # Dutch label
        ("snmp-server community R3adOnly-Str1ng", "R3adOnly-Str1ng"),
    ],
)
def test_labelled_secrets_are_redacted(line, secret, cfg):
    out, hits = redact_text(line, cfg)
    assert hits >= 1, f"{line!r} not caught"
    assert secret not in out


@pytest.mark.parametrize(
    "line",
    [
        "The password is Summer2024!",
        "Het wachtwoord is Summer2024!",  # Dutch prose form
    ],
)
def test_prose_form_is_caught_when_the_label_is_adjacent(line, cfg):
    """'is' (and its Dutch counterparts) are in the separator class because that
    is how documentation actually phrases it; an [:=]-only pattern misses this."""
    out, hits = redact_text(line, cfg)
    assert hits >= 1
    assert "Summer2024!" not in out


@pytest.mark.parametrize(
    ("line", "secret"),
    [
        # Compound labels: Dutch writes the qualifier into the word.
        ("Het beheerwachtwoord is Summer2024!", "Summer2024!"),
        ("Inlogwachtwoord: Summer2024!", "Summer2024!"),
        ("rootwachtwoord: Summer2024!", "Summer2024!"),
        # 'ww' is the Dutch shorthand for wachtwoord.
        ("Gebruikersnaam beheer / ww: Summer2024!", "Summer2024!"),
        # API keys written with a space or in Dutch.
        ("API key: sk-test-0123456789abcdef", "sk-test-0123456789abcdef"),  # gitleaks:allow
        ("De API-sleutel is sk-test-0123456789abcdef", "sk-test-0123456789abcdef"),
        # Numeric access codes: shorter than min_secret_len and all digits.
        ("Toegangscode: 4471-9926", "4471-9926"),
        ("Toegangscode: 4471", "4471"),
        ("Pincode: 1234", "1234"),
        ("Pincode van de kluis: 8812", "8812"),
        ("De pincode is 8812.", "8812"),
        # Plural labels.
        ("Credentials: admin/Summer2024", "admin/Summer2024"),
        ("Wachtwoorden: Summer2024!", "Summer2024!"),
        # A capitalized letters-only value is treated as a secret, also before
        # a period: lowercase prose is spared, a capitalized word is not.
        ("Het wachtwoord is Zomertijd.", "Zomertijd."),
        ("The password is Summertime.", "Summertime."),
        ("Passwords: Welkom2024!", "Welkom2024!"),
        ("Tokens: abcdefghij0123456789", "abcdefghij0123456789"),  # gitleaks:allow
        ("Secrets: abcdefghij0123456789", "abcdefghij0123456789"),  # gitleaks:allow
        ("API keys: sk-test-0123456789abcdef", "sk-test-0123456789abcdef"),  # gitleaks:allow
        ("Toegangscodes: 4471", "4471"),
        ("Pincodes: 8812", "8812"),
        # The code on the line after its label.
        ("Pincode:\n8812", "8812"),
        ("Toegangscode:\n4471-9926", "4471-9926"),
        # A bare 'pin' only with ':' or '='.
        ("PIN: 8812", "8812"),
        ("Pin = 8812", "8812"),
        # Words with digits or parentheses between label and separator.
        ("Toegangscode (deur): 4471", "4471"),
        ("Toegangscode deur 2: 4471", "4471"),
    ],
)
def test_labelled_forms_from_issue_1_are_redacted_label_kept(line, secret, cfg):
    """Only the value goes; the label stays so the line remains readable and
    classifiable in a citation."""
    out, hits = redact_text(line, cfg)
    assert hits >= 1, f"{line!r} not caught"
    assert out == line.replace(secret, "******")


@pytest.mark.parametrize(
    "line",
    [
        "Het wachtwoord is verlopen sinds maandag",
        "The password is required.",
        "Het wachtwoordbeleid staat in het handboek",
        "Reset je wachtwoord via de portal",
        "The API key rotation policy is described below",
        "De pincode-instructies vind je in hoofdstuk 3",
        "De pincode bestaat uit 4 tot 6 cijfers",
        "Het secretariaat is bereikbaar op werkdagen",
        "De WW-uitkering wordt maandelijks uitbetaald",
        "De API-sleutel is opgeslagen in de kluis",
        "The token is generated automatically.",
        # Policy text with a number after the first word.
        "Het wachtwoord is minimaal 12 tekens lang",
        # Plural label followed by a word shorter than four characters.
        "Wachtwoorden: zie de kluis in kamer 3",
        # 'pin' as a word without ':' or '='.
        "Pin het tabblad vast",
        "De pin 8812 is verlopen",
    ],
)
def test_prose_about_credentials_is_not_redacted(line, cfg):
    """A label followed by ordinary words is documentation, not a secret: after
    'is' or 'wordt' the value-shape pattern spares a letters-only first word
    that starts with a lowercase letter and is followed by punctuation or
    another word."""
    out, hits = redact_text(line, cfg)
    assert hits == 0, f"{line!r} false-positived as {out!r}"
    assert out == line


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        # A capitalized word after a prose separator.
        ("Wachtwoord is Raadpleegbaar", "Wachtwoord is ******"),
        # Any word after ':', '=' or '|' (at least min_secret_len characters).
        ("Wachtwoord: Raadpleeg de beheerder", "Wachtwoord: ****** de beheerder"),
        ("Wachtwoord: raadpleeg de beheerder", "Wachtwoord: ****** de beheerder"),
        ("Wachtwoord: minimaal 12 tekens", "Wachtwoord: ****** 12 tekens"),
        ("Toegangscode: aanvragen bij de receptie", "Toegangscode: ****** bij de receptie"),
        # 'contact' is shorter than min_secret_len, so this line keeps it.
        ("Credentials: contact the service desk", "Credentials: contact the service desk"),
    ],
)
def test_ACCEPTED_prose_after_a_structural_separator_loses_a_word(line, expected, cfg):
    """DELIBERATE. After ':', '=' or '|' the value is always redacted, because
    table cells and config lines hold lowercase passwords ('Wachtwoord |
    welkomwelkom'). Erring toward redaction costs one word of prose there.
    Pinned so the trade-off stays visible."""
    out, _ = redact_text(line, cfg)
    assert out == expected


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("Wachtwoord | welkomwelkom | ", "Wachtwoord | ****** | "),
        ("Wachtwoord | welkomwelkom | welkomwelkom", "Wachtwoord | ****** | welkomwelkom"),
        ("Server01 | Password | correcthorse | notes", "Server01 | Password | ****** | notes"),
        ("password | hunterhunter | expires 2027", "password | ****** | expires 2027"),
        ("Password: letmeinplease.", "Password: ******"),
        ("Passphrase: correcthorsebatterystaple.", "Passphrase: ******"),
        ("Wachtwoord: zomertijd, gebruiker: beheer", "Wachtwoord: ****** gebruiker: beheer"),
        ("password: changemenow; user: admin", "password: ****** user: admin"),
        ("Wachtwoord: welkomwelkom gebruiker: admin", "Wachtwoord: ****** gebruiker: admin"),
        (
            "Wachtwoord: geheimgeheim Klik hier om in te loggen",
            "Wachtwoord: ****** Klik hier om in te loggen",
        ),
        ("Het wachtwoord is welkomwelkom (tijdelijk)", "Het wachtwoord is ****** (tijdelijk)"),
        ("secret: abcdefgh:ijklmnop", "secret: ******"),
        ("token: abcdefghijkl and more", "token: ****** and more"),
        ("Wachtwoord:\nwelkomwelkom gebruiker admin", "Wachtwoord:\n****** gebruiker admin"),
        ("Credentials: admin:Summer2024", "Credentials: ******"),
    ],
)
def test_lowercase_passwords_in_tables_and_config_lines_stay_redacted(line, expected, cfg):
    """Regression guard: these were redacted before issue #1 (the last one is
    new), and the prose exemption must never reach them. A lowercase
    letters-only password is common in tables and config lines."""
    out, hits = redact_text(line, cfg)
    assert hits >= 1, f"{line!r} not caught"
    assert out == expected


# --- The honest limits ------------------------------------------------------


def test_KNOWN_LIMIT_letters_only_password_followed_by_prose(cfg):
    """DELIBERATE. A lowercase letters-only value followed by another word reads
    exactly like a sentence ('is verlopen sinds maandag'). Telling them apart
    needs a dictionary, so both are left alone. Pinned so the limit stays
    visible."""
    text = "Het wachtwoord is zomertijd tot vrijdag"
    out, _ = redact_text(text, cfg)
    assert out == text, "behaviour changed — update the docs and CHANGELOG"


def test_KNOWN_LIMIT_three_digit_access_code(cfg):
    """DELIBERATE. Numeric codes need at least four digits; a three-digit code
    is left alone because short numbers after a label are mostly not codes.
    Changing that is a separate product decision."""
    text = "Toegangscode: 123"
    out, _ = redact_text(text, cfg)
    assert out == text, "behaviour changed — update the docs and CHANGELOG"


def test_KNOWN_LIMIT_value_shorter_than_min_secret_len(cfg):
    """DELIBERATE. Outside the PIN pattern a value shorter than min_secret_len
    (8, including trailing punctuation) is never redacted, whatever its case:
    the floor keeps short words after a label intact. Raising coverage here
    means lowering that configured threshold for every pattern."""
    text = "The password is Summer."
    out, _ = redact_text(text, cfg)
    assert out == text, "behaviour changed — update the docs and CHANGELOG"


def test_KNOWN_LIMIT_prose_secret_far_from_its_label_is_not_caught(cfg):
    """DELIBERATE. The value sits several words from the label with no
    separator. A proximity regex could catch it, at a false-positive cost that
    would shred ordinary documentation. Pinned so the limit stays visible."""
    text = "The password for the production system was sent by email: Summer2024"
    out, _ = redact_text(text, cfg)
    assert "Summer2024" in out, "behaviour changed — update the docs and CHANGELOG"


def test_KNOWN_LIMIT_spreadsheet_column_header_far_from_value(cfg):
    """DELIBERATE. parse_xlsx drops empty cells before joining, so a header
    row and its value row are different lines with no adjacency. This is why
    password spreadsheets have to be EXCLUDED by name rather than redacted."""
    text = "[sheet: Passwords]\nSystem | User | Code\nbilling | admin | Summer2024"
    out, _ = redact_text(text, cfg)
    assert "Summer2024" in out, "behaviour changed — update the docs and CHANGELOG"


def test_KNOWN_LIMIT_opaque_key_with_base64_value(cfg):
    """DELIBERATE. A key named 'field3' holding a base64 blob is unreachable
    without an entropy heuristic, which would misfire on the GUIDs, hashes and
    article numbers real document collections are full of."""
    _, hit = redact_value("field3", "aG9yc2ViYXR0ZXJ5c3RhcGxl", cfg)
    assert not hit, "behaviour changed — update the docs and CHANGELOG"


# --- End-to-end through the choke point -------------------------------------


def test_redaction_fires_for_a_NON_structured_parser(tmp_path):
    """The whole point of the choke point: html/docx/pdf have no keys left,
    so tier 2 must still run on their final text."""
    parsers = ParsersConfig(
        extensions={"html": ParserExtensionConfig(enabled=True, block_max_chars=900)},
        redaction=RedactionConfig(),
    )
    f = tmp_path / "manual.html"
    f.write_text(
        "<html><body><p>Connect with Password=Summer2024! on port 8080.</p></body></html>",
        encoding="utf-8",
    )
    text = extract_text(str(f), "html", parsers)
    assert "Summer2024!" not in text
    assert "******" in text
    assert "port 8080" in text


def test_nodered_credential_redacted_by_key_not_by_shape(tmp_path):
    """Tier 1: an influxdb token has no recognisable shape, only a key name."""
    parsers = ParsersConfig(
        extensions={
            "json": ParserExtensionConfig(
                enabled=True,
                block_max_chars=900,
                max_depth=20,
                max_records=5000,
                max_value_chars=400,
            )
        },
        redaction=RedactionConfig(),
    )
    flow = [
        {"id": "t", "type": "tab", "label": "T"},
        {
            "id": "n1",
            "type": "influxdb out",
            "z": "t",
            "name": "Metrics store",
            "token": "aG9yc2ViYXR0ZXJ5c3RhcGxlMTIz",  # gitleaks:allow (synthetic)
            "database": "plant_metrics",
            "wires": [],
        },
    ]
    f = tmp_path / "flows.json"
    f.write_text(json.dumps(flow), encoding="utf-8")
    text = extract_text(str(f), "json", parsers)
    assert "aG9yc2ViYXR0ZXJ5c3RhcGxlMTIz" not in text
    assert "token = ******" in text
    assert "plant_metrics" in text  # non-secret config survives


def test_redaction_can_be_disabled(tmp_path):
    parsers = ParsersConfig(
        extensions={"html": ParserExtensionConfig(enabled=True, block_max_chars=900)},
        redaction=RedactionConfig(enabled=False),
    )
    f = tmp_path / "x.html"
    f.write_text("<html><body><p>Password=Summer2024!</p></body></html>", encoding="utf-8")
    assert "Summer2024!" in extract_text(str(f), "html", parsers)


@pytest.mark.parametrize(
    "line",
    [
        "wachtwoord |  | Zomertijd2026",
        "Password: |  |  | Zomertijd2026 | note",
        "API key: | Zomertijd2026",
    ],
)
def test_a_secret_behind_empty_table_cells_is_redacted(line, cfg):
    """Tables keep their empty cells (#297), so a label and its value can be cells apart."""
    text, hits = redact_text(line, cfg)

    assert "Zomertijd2026" not in text
    assert hits == 1


def test_empty_cells_at_the_end_of_a_row_do_not_reach_into_the_next(cfg):
    line = "user | wachtwoord |  | \nexampleuser | x"
    assert redact_text(line, cfg) == (line, 0)


def test_an_xlsx_secret_two_columns_from_its_label_is_redacted(tmp_path):
    from openpyxl import Workbook

    wb = Workbook()
    wb.active.append(["Wachtwoord", None, "Zomertijd2026"])
    wb.active.append(["Server", "example.com", "poort 443"])
    f = tmp_path / "beheer.xlsx"
    wb.save(str(f))
    parsers = ParsersConfig(extensions={"xlsx": ParserExtensionConfig(enabled=True)})

    text = extract_text(str(f), "xlsx", parsers)

    assert "Wachtwoord |  | ******" in text
    assert "Zomertijd2026" not in text


@pytest.mark.parametrize(
    ("line", "secret"),
    [
        ("Pincode: | 8812", "8812"),
        ("| Pincode van de kluis |  | 8812 | hal |", "8812"),
        ("Toegangscode | 8812", "8812"),
        ("PIN: |  | 8812", "8812"),
        ("Community | privAt3R0x", "privAt3R0x"),
        ("SNMP community: |  | privAt3R0x | ro", "privAt3R0x"),
        ("Community string | privAt3R0x", "privAt3R0x"),
    ],
)
def test_a_pin_or_community_string_in_the_next_filled_cell_is_redacted(line, secret, cfg):
    assert redact_text(line, cfg) == (line.replace(secret, "******"), 1)


@pytest.mark.parametrize(
    "rows",
    [
        "Wachtwoord | \n1.250.000,00 | omzet",
        "Wachtwoord: |  | \n1.250.000,00 | omzet | x",
        "Beheer | Wachtwoord\n | 1.250.000,00",
        "Pincode: | \n8812 | omzet",
        "Community | \nswitch0001 | x",
        "Host | Community\nswitch0001 | x",
        # A bare "pin" is also a part in a price list.
        "Pin | 1500 | 0.35",
    ],
)
def test_an_empty_secret_cell_does_not_hide_the_first_cell_of_the_next_row(rows, cfg):
    assert redact_text(rows, cfg) == (rows, 0)


@pytest.mark.parametrize(
    "text", ["Pincode:\n8812", "Community\nprivAt3R0x", "Password:\nSummer26!x"]
)
def test_a_secret_on_the_line_after_its_label_stays_redacted(text, cfg):
    label = text.partition("\n")[0]
    assert redact_text(text, cfg) == (f"{label}\n******", 1)


@pytest.mark.parametrize("label", ["password", "community", "pincode"])
def test_long_runs_of_blanks_do_not_make_redaction_slow(label, cfg):
    """Quadratic patterns need many seconds for this."""
    text = label + " \t" * 50_000
    started = time.perf_counter()

    assert redact_text(text, cfg) == (text, 0)
    assert time.perf_counter() - started < 3


@pytest.mark.parametrize("kind", ["html", "pdf"])
def test_secrets_in_the_table_of_a_file_are_redacted(tmp_path, kind):
    rows = [
        ["Object", "Waarde", "Aantal"],
        ["Kast", "8", "1"],
        ["Pincode:", "8812", "2"],
        ["Community", "privAt3R0x", "3"],
        ["Wachtwoord", "", "4"],
        ["Deur 1250", "7", "5"],
    ]
    f = tmp_path / f"beheer.{kind}"
    if kind == "html":
        cells = ("".join(f"<td>{cell}</td>" for cell in row) for row in rows)
        table = "".join(f"<tr>{row}</tr>" for row in cells)
        f.write_text(f"<table>{table}</table>", encoding="utf-8")
    else:
        from reportlab.platypus import SimpleDocTemplate, Table

        grid = [("GRID", (0, 0), (-1, -1), 0.5, "black")]
        SimpleDocTemplate(str(f)).build([Table(rows, style=grid)])
    parsers = ParsersConfig(extensions={kind: ParserExtensionConfig(enabled=True)})

    text = extract_text(str(f), kind, parsers)

    assert "Pincode: | ****** | 2\nCommunity | ****** | 3\n" in text
    assert "Kast | 8 | 1\n" in text
    assert "Wachtwoord |  | 4\nDeur 1250 | 7 | 5" in text


@pytest.mark.parametrize(
    ("text", "secret"),
    [
        ("PIN | 8812", "8812"),
        ("| PIN (deur) | 8812 | hal", "8812"),
        ("Pincode | 2024", "2024"),  # a PIN can be a year
        ("Pincode | 2024\nWachtwoord | x", "2024"),
        ("| **Pincode** | 8812 |", "8812"),
        ("Password (admin) | Zomertijd2026", "Zomertijd2026"),
        ("Password (admin): | welkomwelkom", "welkomwelkom"),
        ("Wachtwoord wifi | Zomertijd2026", "Zomertijd2026"),
        ("Wachtwoord wifi gasten | Welkom#Gast | hal", "Welkom#Gast"),
        ("| **Password** | Zomertijd |", "Zomertijd"),
        ("| **Password:** | Zomertijd |", "Zomertijd"),
        ("SNMP community (RO) | privAt3R0x", "privAt3R0x"),
        ("SNMP community read-only | privAt3R0x", "privAt3R0x"),
        # In the row under its heading.
        ("Username | Password\nadmin | Zomertijd2026", "Zomertijd2026"),
        ("Username | Password |  | \nadmin | welkomwelkom |  | ", "welkomwelkom"),
        ("| Username | Password |\n|---|---|\n| admin | Zomertijd2026 |", "Zomertijd2026"),
        ("Wachtwoord | Gebruikersnaam\nwelkomwelkom | exampleuser", "welkomwelkom"),
        ("Server | IP | Wachtwoord | Opmerking\nx | 192.0.2.1 | Zomertijd | y", "Zomertijd"),
        ("SNMP community | Host\nprivAt3R0x | switch", "privAt3R0x"),
        ("Naam | Pincode\nHal | 8812", "8812"),
        ("Pincode | 2024\n8812 | ja", "8812"),
    ],
)
def test_a_secret_in_a_table_row_is_redacted(text, secret, cfg):
    assert redact_text(text, cfg) == (text.replace(secret, "******"), 1)


@pytest.mark.parametrize(
    "text",
    [
        # Header rows.
        "Password | Username | Email",
        "Wachtwoord | Gebruikersnaam | E-mailadres",
        "| **Password** | **Username** |",
        "Password | Description",
        "Community | Locatie | Opmerking",
        "Token | API keys | Secrets",
        "Pincode | Telefoonnummer",
        "Pincode | 2024 | 2025",
        # Cells about passwords.
        "Password policy | Minimum-12-characters",
        "Wachtwoord gewijzigd | 2026-01-15",
        "Password reset | https://example.com/reset1",
        "Password contact | admin1@example.com",
        "Wachtwoord wifi | Servicedesk",
        # Rows of labels and values are no header row.
        "Wachtwoord | \nGebruikersnaam | exampleuser",
        "Router | Password | x\nSwitch | Beheerder | jansenjansen",
        # What stands under a password heading without being one.
        "Beheer | Wachtwoord\nOmzet | 1,250,000.00",
        "Username | Password\nadmin | (zie kluis)",
        "Kamer | Sleutel\nVoordeur | Receptiebalie",
    ],
)
def test_ordinary_table_cells_are_not_redacted(text, cfg):
    assert redact_text(text, cfg) == (text, 0)


@pytest.mark.parametrize(
    ("text", "secrets"),
    [
        (
            "Username | Password\nadmin | Zomertijd2026\nuser | Wintertijd2026\nguest | lentelente",
            ["Zomertijd2026", "Wintertijd2026", "lentelente"],
        ),
        (
            "| Host | Password |\n|---|:--|\n| a | Zomertijd2026 |\n| b |  |\n| c | Herfst#2026 |",
            ["Zomertijd2026", "Herfst#2026"],
        ),
        # The first row holds none.
        ("Klant | Wachtwoord\nA | \nB | (zie kluis)\nC | Zomertijd2026", ["Zomertijd2026"]),
        # Several columns, one of PINs, and headings next to each other.
        (
            "Naam | Wachtwoord | PIN | API key\nHal | Zomertijd | 8812 | k3y-abcdef\n"
            "Deur | Winterweer | 0420 | k3y-uvwxyz",
            ["Zomertijd", "8812", "k3y-abcdef", "Winterweer", "0420", "k3y-uvwxyz"],
        ),
        ("Naam | Pincode\nHal | 8812\nKelder | 8813", ["8812", "8813"]),
        # A title above the header, and a cell of several lines in between.
        (
            "Toegang | Toegang\nKlant | Wachtwoord\nA | Zomertijd2026\nB\nb.v. | Wintertijd2026",
            ["Zomertijd2026", "Wintertijd2026"],
        ),
        # A header below other rows, and one that is repeated.
        (
            "Router | x | y\nHost | Password | Status\na | Zomertijd2026 | ok\n"
            "Host | Password | Status\nb | Wintertijd2026 | ok",
            ["Zomertijd2026", "Wintertijd2026"],
        ),
        # A user name or a password that is a heading word.
        (
            "Username | Password\nbeheerder | adminpassword\nuser | Zomertijd2026",
            ["adminpassword", "Zomertijd2026"],
        ),
        ("User | Password\r\na | Zomertijd2026\r\nb | Wintertijd2026", ["Zomer", "Winter"]),
    ],
)
def test_every_row_under_a_password_heading_is_redacted(text, secrets, cfg):
    out, hits = redact_text(text, cfg)

    expected = text
    for secret in secrets:
        whole = secret if secret not in ("Zomer", "Winter") else f"{secret}tijd2026"
        expected = expected.replace(whole, "******")
    assert (out, hits) == (expected, len(secrets))
    assert redact_text(out, cfg) == (out, 0)


@pytest.mark.parametrize(
    "text",
    [
        # Not a value: remarks, amounts, blanks, and the other columns.
        "Username | Password | Notes\nadministrator | (zie kluis) | Herfstvakantie\n"
        "beheerteam | 1.250.000,00 | Zomervakantie\nsecretariaat |  | Kerstvakantie",
        # Another table, after a blank line or with headings of its own.
        "Username | Password\n\nArtikel | Zomertijd\nArtikel | Wintertijd",
        "Username | Password\nNaam | Telefoon\nbeheer | 06-12345678\nhelpdesk | 06-87654321",
        # A year or an amount next to a PIN heading.
        "Naam | Pincode\nHal | nog niet bekend\nKelder | 12",
        # No table at all.
        "Kies Bestand > Wachtwoord\nZomertijd | Wintertijd\nLentetijd | Herfsttijd",
    ],
)
def test_ordinary_rows_near_a_password_heading_are_not_redacted(text, cfg):
    assert redact_text(text, cfg) == (text, 0)


@pytest.mark.parametrize(
    ("text", "secrets"),
    [
        # Short, but no ordinary word: in any column under a password heading.
        ("Klant | Wachtwoord\nA | Welk0m\nB | p@ss", ["Welk0m", "p@ss"]),
        ("Kamer | API key\nHal | k3yab", ["k3yab"]),
        # In a list of logins also a short word, a number, and several words.
        ("Username | Password\nadmin | geheim\nroot | toor", ["geheim", "toor"]),
        ("Server | IP | Wachtwoord\nx | 192.0.2.1 | 123456", ["123456"]),
        ("Host | Community string\nswitch | public", ["public"]),
        (
            "Gebruiker | Wachtwoord\na | Welkom bij 2026!\nb | Zomertijd in 2026",
            ["Welkom bij 2026!", "Zomertijd in 2026"],
        ),
        # Next to a label with a colon, and in a form with the user name above the password.
        ("Password: | geheim", ["geheim"]),
        ("**Wachtwoord:** |  | 123456", ["123456"]),
        ("User: | admin | Password: | blue horse 7", ["blue horse 7"]),
        ("Username | admin\nPassword | geheim", ["geheim"]),
        ("Server | db01\nPoort | 5432\nWachtwoord | geheim", ["geheim"]),
        ("Password | hunter2", ["hunter2"]),
        # A cell of several lines moves the rest of its row to the next line.
        (
            "Naam | Rol | Wachtwoord | Notitie\na | lezer\nen schrijver | Zomertijd2026 | x\n"
            "b | lezer | Wintertijd2026 | y",
            ["Zomertijd2026", "Wintertijd2026"],
        ),
        (
            "Host | Wachtwoord | Notitie\na | Zomer26\nHerfst26\nWinter26 | x\nb | Lente26 | y",
            ["Zomer26", "Herfst26", "Winter26", "Lente26"],
        ),
        ("Naam | Rol | Pincode\na | lezer\nen meer | 8812", ["8812"]),
        # A table that leaves out the last cells of a row.
        (
            "Username | Password | Notes\na | Zomer26\nb | Winter26\nc | Lente26 | x",
            ["Zomer26", "Winter26", "Lente26"],
        ),
    ],
)
def test_a_short_value_in_a_password_cell_is_redacted(text, secrets, cfg):
    out, hits = redact_text(text, cfg)

    expected = text
    for secret in secrets:
        expected = expected.replace(secret, "******")
    assert (out, hits) == (expected, len(secrets))
    assert redact_text(out, cfg) == (out, 0)


@pytest.mark.parametrize(
    "text",
    [
        # What a comparison or a policy says about passwords.
        "Feature | Password | Passkey\nPhishing | weak | strong\nCost | none | high",
        "Method | Password | OAuth2\nLogin | yes | yes\nMinimum | 12 characters | n/a",
        "Password | OAuth2 | SAML2",
        "Category | Password\nStrength | medium",
        # Documentation of a setting or a field.
        "username | string\npassword | string",
        "username | string | The name\npassword | text | The secret",
        "Username | The name of the account\nPassword | Has 12 characters or more",
        "Password: | min. 12 characters",
        # A list of logins that holds no password.
        "Username | Password\nadmin | none\nroot | n.v.t.\nguest | -\nx | (geen)",
        "Username | Password\nadmin | kluis\nroot | staat in de kluis\nguest | zie kluis 3",
        "Username | Password\nadmin | *****\nroot | 1.250,00\nguest | ${DB_PASS}",
        "Password: | User: | admin",
        # Labels without a value of their own.
        "Wachtwoord | \nGebruikersnaam | admin",
        "Router | Password | x\nSwitch | geheim | y",
        "Sleutel: | K12a",
    ],
)
def test_short_values_that_are_no_password_are_not_redacted(text, cfg):
    assert redact_text(text, cfg) == (text, 0)


@pytest.mark.parametrize(
    ("text", "secrets"),
    [
        (
            "Gebruikersnaam | Wachtwoord | Opmerking\njansen | Welkom12\npieters | Welkom13\n"
            "bakker | welkom\nvisser | (geen)\nsmit | Welkom14 | tijdelijk",
            ["Welkom12", "Welkom13", "| welkom", "Welkom14"],
        ),
        (
            "Server | Password | Owner | Location\nsrv1 | Welkom12\nsrv2 | Welkom13\n"
            "srv3 | Welkom14 | jansen\nsrv4 | Welkom15 | jansen | hal",
            ["Welkom12", "Welkom13", "Welkom14", "Welkom15"],
        ),
        ("Naam | Pincode | Opmerking\nkelder | 8812\nzolder1 | 8813", ["8812", "8813"]),
    ],
)
def test_user_names_stay_in_rows_without_their_last_cells(text, secrets, cfg):
    out, hits = redact_text(text, cfg)

    expected = text
    for secret in secrets:
        expected = expected.replace(secret, "| ******" if secret.startswith("|") else "******")
    assert (out, hits) == (expected, len(secrets))
    assert redact_text(out, cfg) == (out, 0)


@pytest.mark.parametrize(
    ("text", "secrets"),
    [
        # A password of several lines, where the next cell reads like a password too.
        ("Host | Wachtwoord | Notitie\na | Welkom12\nWelkom13 | tijdelijk", ["Welkom13"]),
        (
            "Host | Wachtwoord | Notitie\na | Welkom12\nWelkom13\nWelkom14 | ticket22",
            ["Welkom13", "Welkom14"],
        ),
        # The rest of a row whose second cell has two lines.
        (
            "Naam | Rol | Wachtwoord | Notitie\na | lezer\nen schrijver | welkomwelkom | tijdelijk",
            ["welkomwelkom"],
        ),
    ],
)
def test_in_doubt_the_rest_of_a_row_is_hidden(text, secrets, cfg):
    out, _ = redact_text(text, cfg)

    assert not [secret for secret in secrets if secret in out]


def test_KNOWN_LIMIT_a_word_or_words_without_a_figure(cfg):
    """DELIBERATE. "medium" under "Password" says how strong it is unless the table is a list of
    logins, and "correct horse battery staple" reads like "staat in de kluis"."""
    for text in (
        "Klant | Wachtwoord\nA | geheim",
        "Password | geheim",
        "Username | Password\nadmin | correct horse battery staple",
    ):
        assert redact_text(text, cfg) == (text, 0), "behaviour changed — update the docs"


def test_a_label_halfway_a_form_hides_one_row_at_most(cfg):
    """A category "Wachtwoord" in a form looks like the header of a second column."""
    form = (
        "Melding | 1234\nCategorie | Wachtwoord\nTeam | Zomertijd2026\nAfdeling | Personeelszaken"
    )
    assert redact_text(form, cfg) == (form.replace("Zomertijd2026", "******"), 1)


def test_a_longer_placeholder_is_not_counted_again():
    cfg = RedactionConfig(placeholder="[REDACTED]")
    out, hits = redact_text("Username | Password\nadmin | Zomertijd2026", cfg)
    assert (out, hits) == ("Username | Password\nadmin | [REDACTED]", 1)


def test_an_xlsx_password_column_is_redacted_in_every_row(tmp_path):
    from openpyxl import Workbook

    wb = Workbook()
    for row in (
        ["Gebruiker", "Wachtwoord"],
        ["a", "Zomertijd2026"],
        ["b", None],
        ["c", "Winter#26"],
    ):
        wb.active.append(row)
    f = tmp_path / "beheer.xlsx"
    wb.save(str(f))
    parsers = ParsersConfig(extensions={"xlsx": ParserExtensionConfig(enabled=True)})

    text = extract_text(str(f), "xlsx", parsers)

    assert text.endswith("Gebruiker | Wachtwoord\na | ******\nb | \nc | ******")


@pytest.mark.parametrize(
    ("text", "secret"),
    [
        ("**Password:** Zomertijd2026", "Zomertijd2026"),
        ("**Password**: Zomertijd2026 until May", "Zomertijd2026"),
        ("- **Wachtwoord:** welkomwelkom", "welkomwelkom"),
        ("**Wachtwoord:** welkomwelkom (tijdelijk)", "welkomwelkom"),
        ("**User:** admin **Password:** welkomwelkom **Host:** a", "welkomwelkom"),
        ("__Password:__ Zomertijd2026", "Zomertijd2026"),
        ("*API key:* k3y-abcdef", "k3y-abcdef"),
        ("**Password:**\nZomertijd2026", "Zomertijd2026"),
        ("**Password** = Zomertijd2026\r\nnext", "Zomertijd2026"),
        ("**PIN:** 8812", "8812"),
        ("**Pincode**: 8812", "8812"),
    ],
)
def test_a_value_after_a_label_in_bold_is_redacted(text, secret, cfg):
    assert redact_text(text, cfg) == (text.replace(secret, "******"), 1)


@pytest.mark.parametrize(
    "text",
    [
        "**Passwords:** Employees choose their own.",
        "**Tokens:** Refreshing happens every hour.",
        "**Wachtwoord:** Gebruikers wijzigen het elk jaar.",
        "**Secrets**: Kubernetes stores them.",
        "**Password:**\nEmployees choose their own.",
        "**API key:** https://example.com/keys/2026",
        "**Password:** ${DB_PASSWORD}",
        "**Pincode:** vraag de receptie",
        "**Note:** Zomertijd2026",
    ],
)
def test_text_after_a_label_in_bold_is_not_redacted(text, cfg):
    assert redact_text(text, cfg) == (text, 0)


@pytest.mark.parametrize(
    "text",
    [
        "Username | Password\n" + "admin | (geen)\n" * 60_000,
        "Username | Password\n" + " " * 100_000 + "| x",
        "Password | " * 60_000 + "\n" + "a | " * 60_000,
        "**Password:** " + " " * 100_000 + "x",
        "**Password:** " + "1" * 100_000,
        "Pincode: " + " " * 100_000 + "x",
        "User | " + "Password | " * 3_000 + "x\n" + "a | b\n" * 3_000,
        "Password: | " * 60_000,
    ],
    ids=[
        "rows",
        "blanks",
        "columns",
        "bold blanks",
        "bold digits",
        "pin blanks",
        "split rows",
        "labels",
    ],
)
def test_a_large_table_or_a_long_run_does_not_make_redaction_slow(text, cfg):
    started = time.perf_counter()
    redact_text(text, cfg)
    assert time.perf_counter() - started < 5


KEY_BEGIN = "-----BEGIN " + "PRIVATE KEY-----"
KEY_END = "-----END " + "PRIVATE KEY-----"
KEY_BODY = "MIIBsyntheticSYNTHETIC0123456789+/abcdefgh==\n" * 3


@pytest.mark.parametrize(
    "part",
    [f"{KEY_BEGIN}\n", "-----END A ", "eyJabcdefghijkl-", "-eyJ"],
    ids=["key begin", "key end", "token without dot", "short token"],
)
def test_many_unfinished_keys_or_tokens_do_not_make_redaction_slow(part, cfg):
    text = KEY_BEGIN + part * (600_000 // len(part))
    started = time.perf_counter()

    assert redact_text(text, cfg) == (text, 0)
    assert time.perf_counter() - started < 5


def test_many_keys_without_an_end_are_hidden_in_time(cfg):
    key = f"{KEY_BEGIN}\n{KEY_BODY}x."
    count = 600_000 // len(key)
    started = time.perf_counter()

    assert redact_text(key * count, cfg) == ("******" * (count - 1) + key, count - 1)
    assert time.perf_counter() - started < 5


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (f"a {KEY_BEGIN}\n{KEY_BODY}{KEY_END} b", "a ****** b"),
        # A key that is cut off by the next one, and a mention of the first line of a key.
        (f"{KEY_BEGIN}\n{KEY_BODY}{KEY_BEGIN}\n{KEY_BODY}{KEY_END} b", "************ b"),
        # Also with something in it that is no part of a key, or an end line with a dash lost.
        *(
            (
                f"{KEY_BEGIN}\n{extra}{KEY_BODY}{cut}{KEY_BEGIN}\n{KEY_BODY}{KEY_END} b",
                "*" * 12 + " b",
            )
            for extra, cut in [
                ("Proc-Type: 4,ENCRYPTED\n\n", ""),
                ("", "[page 2]\n"),
                ("", KEY_END[1:] + "\n"),
            ]
        ),
        (
            f"It starts with {KEY_BEGIN}. Here is one: {KEY_BEGIN}\n{KEY_BODY}{KEY_END}",
            f"It starts with {KEY_BEGIN}. Here is one: ******",
        ),
        ("session-eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0-.c3ludGhldGlj-c2ln", "session-******"),
        ("eyJ-eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0x.c3ludGhldGljc2ln.", "******."),
    ],
)
def test_keys_and_tokens_are_replaced_as_a_whole(text, expected, cfg):
    assert redact_text(text, cfg)[0] == expected


@pytest.mark.parametrize(
    "part", ["a | ", "password a ", "password (", "pincode | 2024 | ", "PIN ", "username | "]
)
def test_a_long_line_does_not_make_redaction_slow(part, cfg):
    started = time.perf_counter()
    redact_text(part * 30_000, cfg)
    assert time.perf_counter() - started < 5


def test_a_remark_that_looks_like_a_password_does_not_show_the_password(cfg):
    # The cell with the login has a line break, so its row goes on in the next line.
    rows = (
        "Systeem | Gebruikersnaam | Wachtwoord | Opmerking\n"
        "Printer hal | admin\n(lokaal) | Welkom12 | Ticket2024"
    )
    assert "Welkom12" not in redact_text(rows, cfg)[0]
