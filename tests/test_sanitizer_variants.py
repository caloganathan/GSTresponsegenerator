"""The spellings of a client's name and GSTIN that prose actually uses.

The scrub once looked for the name exactly as typed and for identifiers in
capitals only. Every variant here must be removed, and the audit must flag it
if it is not. The second half holds the other side: words the analysis needs
must survive. Every name and number is invented.
"""

import pytest

from backend import sanitizer

NAME = "Zephyrine Autocomp Private Limited"


def _scrub(text, name=None):
    replacements = {}
    return sanitizer.scrub_text(text, replacements, name), replacements


class TestNameVariants:

    @pytest.mark.parametrize("written", [
        "Zephyrine Autocomp Private Limited",
        "Zephyrine Autocomp Pvt Ltd",
        "ZEPHYRINE AUTOCOMP PVT. LTD.",
        "Zephyrine Autocomp (P) Ltd",
        "Zephyrine\n   Autocomp Private\nLimited",
        "Zephyrine  Autocomp",
        "Zephyrine-Autocomp Pvt.Ltd.",
        "ZephyrineAutocomp",
    ])
    def test_every_form_goes_whole_and_is_audited(self, written):
        text = f"Tvl. {written} availed credit."
        out, replacements = _scrub(text, NAME)
        assert out == "Tvl. the Taxpayer availed credit."
        assert replacements == {"the Taxpayer": NAME}
        assert "CLIENT_NAME" in sanitizer.audit_leaks(text, NAME)
        assert not sanitizer.audit_leaks(out, NAME)

    @pytest.mark.parametrize("name, written", [
        ("Zephyrine Autocomp Pvt Ltd", "Zephyrine Autocomp Private Limited"),
        ("M/s. Sri Quillon Traders", "Quillon Traders"),
        ("Tvl. Quillon & Sons", "Quillon and Sons"),
        ("Quillon Brothers and Company", "Quillon Bros & Co."),
        ("Q R K Enterprises", "Q.R.K. Enterprises"),
        ("Q R K Enterprises", "QRK Enterprises"),
        ("Q R K Enterprises", "QRK"),
        ("QRX Limited", "QRX"),
        ("Shri Ramesh Kumar Quillon", "Mr Quillon"),
    ])
    def test_the_name_typed_need_not_match_the_name_printed(self, name, written):
        out, _ = _scrub(f"Goods sold by {written} were taxed.", name)
        for word in written.replace(".", " ").split():
            if word.lower() not in ("mr", "and", "&"):
                assert word not in out, out


class TestIdentifierVariants:

    @pytest.mark.parametrize("written", [
        "33AABCZ1234L1Z5", "33aabcz1234l1z5", "33AabCz1234l1Z5",
        "33 AABCZ 1234 L 1Z5", "33-aabcz-1234-l-1z5", "33AABCZ1234L\n1Z5",
    ])
    def test_a_gstin_in_any_form(self, written):
        text = f"GSTIN {written} was cancelled."
        out, replacements = _scrub(text)
        assert out == "GSTIN [GSTIN-1] was cancelled."
        assert replacements == {"[GSTIN-1]": written}
        assert "GSTIN" in sanitizer.audit_leaks(text)

    def test_a_gstin_run_into_its_label(self):
        out, _ = _scrub("GSTIN33aabcz1234l1z5")
        assert "1234" not in out

    @pytest.mark.parametrize("written", ["aabcz1234l", "abcd12345e"])
    def test_a_lowercase_pan_or_tan(self, written):
        assert written not in _scrub(f"PAN/TAN {written} on record.")[0]
        assert sanitizer.audit_leaks(f"PAN/TAN {written} on record.")


class TestWhatMustSurvive:

    @pytest.mark.parametrize("text", [
        "The invoice of 31 March 2024 and the credit note were filed.",
        "Dated 15 april 2023 a reply under Rule 36(4) was filed.",
        "Section 16(2)(c), Notification 13/2017-CT and FY 2023-24.",
    ])
    def test_dates_and_law_are_not_identifiers(self, text):
        assert _scrub(text, NAME)[0] == text
        assert not sanitizer.audit_leaks(text, NAME)

    @pytest.mark.parametrize("name", ["ITC Limited", "I T C Ltd"])
    def test_a_client_named_like_a_tax_term(self, name):
        """Masking every "ITC" would leave a GST notice unreadable."""
        out, _ = _scrub("ITC Ltd availed excess ITC.", name)
        assert out == "the Taxpayer availed excess ITC."
        assert not sanitizer.audit_leaks(out, name)

    def test_trade_words_of_the_name_survive_alone(self):
        out, _ = _scrub("Credit on cement is blocked.",
                        "Zephyrine Cement Private Limited")
        assert out == "Credit on cement is blocked."

    def test_a_different_limited_company_survives(self):
        text = "Bought from Marlowe Steels Private Limited."
        assert _scrub(text, NAME)[0] == text


class TestEachValueKeepsItsOwnToken:
    """
    Numbering restarted for every field, so two limbs naming two suppliers
    both said [GSTIN-1], and both were restored to the second supplier.
    """

    def test_two_limbs_restore_to_their_own_gstin(self):
        first, second = "33AABCZ1234L1Z5", "29AAAPL1234C1ZV"
        clean, replacements = sanitizer.sanitize_matter({
            "client_name": NAME,
            "defects": [{"heading": f"Credit from {first}"},
                        {"heading": f"Credit from {second}"},
                        {"heading": f"Again from {first.lower()}"}]})
        headings = [d["heading"] for d in clean["defects"]]
        assert headings[0].split()[-1] == headings[2].split()[-1]
        restored = sanitizer.restore_structure(headings, replacements)
        assert restored[0].endswith(first)
        assert restored[1].endswith(second)

    def test_ten_tokens_do_not_collide_on_restore(self):
        pans = [f"AABCZ{n}L" for n in range(1000, 1012)]
        out, replacements = _scrub(" ".join(pans))
        assert sanitizer.restore_text(out, replacements) == " ".join(pans)
