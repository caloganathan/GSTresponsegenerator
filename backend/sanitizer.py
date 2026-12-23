"""Anonymisation gate for the draft tier.

An endpoint that costs little may be cheap *because* the provider retains or
trains on prompts. Sending a client's PAN, GSTIN, turnover and dispute
particulars to such an endpoint is a breach of professional confidentiality
and a DPDP Act exposure. On any tier marked `anonymise` this module runs
unconditionally: identifiers never leave the machine.

(This gate was written for a free tier that has since been retired; the draft
tier replaced it and inherits the rule unchanged.)

The mapping is kept locally so the identifiers can be restored in the output
the user actually reads. The model sees "the Taxpayer"; the partner sees the
real name in the DOCX.
"""

import itertools
import re
from typing import Any, Dict, List, Optional, Tuple

TAXPAYER_PLACEHOLDER = "the Taxpayer"

# Indian statutory identifiers
# Case is ignored throughout: people type these in lower case.
PAN_RE = re.compile(r"\b[A-Z]{5}[0-9]{4}[A-Z]\b", re.IGNORECASE)
# Either written solid, or broken up by spaces, hyphens or a line end. The
# broken form insists on the "Z" every ordinary GSTIN carries in fourteenth
# place; without it "31 March 2024 and" reads as a GSTIN.
GSTIN_RE = re.compile(
    r"(?<![0-9])(?:[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][0-9A-Z]{3}(?![0-9A-Z])"
    r"|[0-9]{2}[\s-]{0,2}[A-Z]{5}[\s-]{0,2}[0-9]{4}[\s-]{0,2}[A-Z]"
    r"[\s-]{0,2}[0-9A-Z][\s-]{0,2}Z[\s-]{0,2}[0-9A-Z](?![0-9A-Z]))",
    re.IGNORECASE)
TAN_RE = re.compile(r"\b[A-Z]{4}[0-9]{5}[A-Z]\b", re.IGNORECASE)
CIN_RE = re.compile(r"\b[LU][0-9]{5}[A-Z]{2}[0-9]{4}[A-Z]{3}[0-9]{6}\b",
                    re.IGNORECASE)
AADHAAR_RE = re.compile(r"\b[2-9][0-9]{3}\s?[0-9]{4}\s?[0-9]{4}\b")
EMAIL_RE = re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.]+\b")
PHONE_RE = re.compile(r"(?<!\d)(?:\+?91[\-\s]?)?[6-9][0-9]{9}(?!\d)")
# Bank accounts: 9-18 consecutive digits not already caught above
BANK_RE = re.compile(r"(?<!\d)\d{9,18}(?!\d)")

# Order matters: longest / most specific identifiers first, so a GSTIN is not
# partially consumed by the PAN pattern it contains.
IDENTIFIER_RULES = [
    ("GSTIN", GSTIN_RE),
    ("CIN", CIN_RE),
    ("AADHAAR", AADHAAR_RE),
    ("TAN", TAN_RE),
    ("PAN", PAN_RE),
    ("EMAIL", EMAIL_RE),
    ("PHONE", PHONE_RE),
    ("ACCOUNT", BANK_RE),
]

# Free-text fields that get scrubbed. Structured legal fields (notice_type,
# state, section_invoked, tax_period) carry no client identity and are needed
# for the analysis to be worth anything.
SCRUBBED_FIELDS = ("issues", "facts", "documents_available")
DROPPED_FIELDS = ("client_name", "gstin", "client_ref")

# Portal identifiers. They lead to the taxpayer as surely as the GSTIN does,
# and the digits inside them read as a bank account to `audit_leaks`, so sent
# as they are they abort the run. Replaced with a token rather than dropped:
# the reply has to quote the reference, and a missing DIN is itself a ground
# of challenge, so counsel must still see that one was given.
TOKENISED_FIELDS = {
    "notice_reference": "[NOTICE-REF]",
    "notice_arn": "[NOTICE-ARN]",
    "din": "[NOTICE-DIN]",
}

# Below this a name is not searched for: two letters match inside ordinary
# words, so removing them would wreck the text.
MIN_CLIENT_NAME = 3

CLIENT_NAME_REQUIRED = (
    "Enter the client name before running in anonymised mode. The name is "
    "removed from the notice text on this machine, and that cannot be done "
    "without knowing it. This run was stopped before anything was sent."
)

# Defect fields that carry the notice's own prose. The department writes the
# GSTIN, the trade name and supplier names straight into its headings and
# contentions, and every one of these strings is rendered into the counsel
# prompts — so on the anonymising tier they are scrubbed exactly as the
# matter-level free text is. This list was added after a review found the
# scrub covered the intake form but not the notice extract riding on each
# limb, which is where the identifiers actually live.
DEFECT_SCRUBBED_FIELDS = (
    "heading", "department_contention", "notice_extract", "preamble",
    "fallback_text",
    # The client's own account of the limb, written by the client's staff.
    # It is the single most identifying free text in the matter — it names
    # the trade name, the suppliers and the GSTINs in the ordinary course of
    # explaining what happened — and on the draft tier it goes to the model
    # like everything else, so it is scrubbed like everything else.
    "client_response",
)

# The same, for defect fields holding a list of free-text strings.
DEFECT_SCRUBBED_LIST_FIELDS = (
    "client_documents_held", "evidence_held",
)


def has_client_name(matter: Dict[str, Any]) -> bool:
    """
    Whether there is a client name to scrub with.

    Without one the scrub removes no name and `audit_leaks` finds none, so a
    matter naming its client in every paragraph passes both. An anonymised run
    must therefore stop here rather than rely on either.
    """
    name = str(matter.get("client_name") or "").strip()
    return len(name) >= MIN_CLIENT_NAME


def _bucket_amount(value: float) -> str:
    """Replace an exact figure with an order-of-magnitude band."""
    try:
        amount = float(value)
    except (TypeError, ValueError):
        return "an undisclosed amount"

    bands = [
        (100_000, "under INR 1 lakh"),
        (1_000_000, "INR 1-10 lakh"),
        (5_000_000, "INR 10-50 lakh"),
        (10_000_000, "INR 50 lakh - 1 crore"),
        (50_000_000, "INR 1-5 crore"),
        (100_000_000, "INR 5-10 crore"),
    ]
    for ceiling, label in bands:
        if amount < ceiling:
            return label
    return "over INR 10 crore"


# ---------------------------------------------------------------------------
# The client's name, in the forms prose uses
# ---------------------------------------------------------------------------
# The name typed on the form is rarely the string printed in the notice:
# "Private Limited" is "Pvt. Ltd.", "&" is "and", initials gain or lose their
# stops, and a PDF breaks the name across lines or drops its spaces.

_HONORIFIC_RE = re.compile(
    r"^(?:m\s*/\s*s|messrs|tvl|the|thiru|tmt|shri|sri|shree|smt|kum|mr|mrs|ms|dr)"
    r"\b[\s.,]*", re.IGNORECASE)
# Honorifics given only to people, whose surname is then a name by itself.
_PERSON_RE = re.compile(r"(?:thiru|tmt|shri|smt|kum|mr|mrs|ms|dr)\b",
                        re.IGNORECASE)
_LEGAL_FORMS = frozenset((
    "private", "pvt", "pte", "p", "limited", "ltd", "llp", "opc", "inc"))
_SAME_WORD = (
    ("&", "and"), ("company", "co"), ("brothers", "bros"),
    ("corporation", "corp"), ("industries", "inds"),
    ("engineering", "engg"), ("international", "intl"),
    ("manufacturing", "mfg"),
)
# Short terms a GST notice is written in. A client sharing one ("ITC Limited")
# is matched only with its "Limited", or the notice loses the word throughout.
_TAX_TERMS = frozenset((
    "itc", "gst", "cgst", "sgst", "igst", "utgst", "gstr", "cess", "rcm",
    "isd", "tds", "tcs", "hsn", "sac", "irn", "irp", "din", "arn", "pan",
    "tan", "scn", "drc", "asmt", "adt", "rfd", "reg", "mov", "sez", "tax"))

_GAP = r"[\W_]{0,6}"
_START, _END = r"(?<![^\W_])", r"(?![^\W_])"
_LEGAL_TAIL = (rf"(?:{_GAP}(?:private|pvt|pte|p|limited|ltd|llp|opc|inc)"
               rf"{_END}\.?\)?)")


def _word_pattern(word: str) -> str:
    for group in _SAME_WORD:
        if word.lower() in group:
            return "(?:" + "|".join(map(re.escape, group)) + ")"
    return re.escape(word)


def _name_patterns(client_name: Optional[str]
                   ) -> Tuple[List[re.Pattern], List[re.Pattern]]:
    """
    Patterns for the client's name: (whole name, single words of it).

    The scrub applies both. The audit applies the first only: it reads the
    whole rendered prompt, our own wording included, and one ordinary word
    shared with a client's name would abort every run for that client.
    """
    name = (client_name or "").strip()
    if len(name) < MIN_CLIENT_NAME:
        return [], []

    is_person, rest = False, name
    while True:
        lead = _HONORIFIC_RE.match(rest)
        if not lead or lead.end() >= len(rest):
            break
        is_person = is_person or bool(_PERSON_RE.match(rest))
        rest = rest[lead.end():]

    words = re.findall(r"[^\W_]+|&", rest)
    core = list(words)
    while core and core[-1].lower() in _LEGAL_FORMS:
        core.pop()
    had_legal_form = len(core) < len(words)
    if not core:                         # nothing but "Private Limited"
        return [re.compile(re.escape(name), re.IGNORECASE)], []

    solid = "".join(core)
    body = _START + _GAP.join(map(_word_pattern, core)) + _END
    is_tax_term = solid.lower() in _TAX_TERMS
    # One word, or one run of initials, is weak evidence by itself.
    is_single = len(core) == 1 or all(len(w) == 1 for w in core)

    whole = [re.compile(body + _LEGAL_TAIL + ("+" if is_single else "*"),
                        re.IGNORECASE)]
    if is_single and not had_legal_form and not is_tax_term:
        whole.append(re.compile(body, re.IGNORECASE))

    single = []
    # The bare first word of a longer name, which prose often uses alone.
    head = core[0]
    if len(head) >= 4 and head.lower() not in _TAX_TERMS:
        single.append(re.compile(_START + re.escape(head) + _END,
                                 re.IGNORECASE))
    # The same for initials, "M R K Traders" being "MRK" in prose. Capitals
    # only: in lower case three letters are usually a word.
    initials = "".join(itertools.takewhile(lambda w: len(w) == 1, core))
    if not initials and len(head) == 3:
        initials = head
    if len(initials) >= 3 and initials.lower() not in _TAX_TERMS:
        single.append(re.compile(
            _START + r"[.\s]{0,2}".join(map(re.escape, initials.upper()))
            + _END))
    if is_person and len(core) > 1 and len(core[-1]) >= 3:
        single.append(re.compile(_START + re.escape(core[-1]) + _END,
                                 re.IGNORECASE))
    return whole, single


def _token_for(label: str, value: str, replacements: Dict[str, str]) -> str:
    """
    The placeholder for one identifier, the same wherever it appears.

    `replacements` spans the whole matter, so numbering continues from it. It
    once restarted for each field, and two suppliers named in two limbs were
    both restored to the second one's GSTIN.
    """
    def same(text: str) -> str:
        return re.sub(r"[\s-]", "", text).upper()

    taken = [t for t in replacements if t.startswith(f"[{label}-")]
    for token in taken:
        if same(replacements[token]) == same(value):
            return token
    token = f"[{label}-{len(taken) + 1}]"
    replacements[token] = value
    return token


def scrub_text(
    text: Optional[str],
    replacements: Dict[str, str],
    client_name: Optional[str] = None,
) -> str:
    """Remove identifiers from free text, recording each substitution."""
    if not text:
        return ""

    result = text

    # Client name first: it is the identifier most likely to appear in prose.
    whole, single = _name_patterns(client_name)
    for pattern in whole + single:
        result, found = pattern.subn(TAXPAYER_PLACEHOLDER, result)
        if found:
            replacements[TAXPAYER_PLACEHOLDER] = client_name.strip()

    for label, pattern in IDENTIFIER_RULES:
        result = pattern.sub(
            lambda match: _token_for(label, match.group(0), replacements),
            result)

    return result


def sanitize_matter(
    matter: Dict[str, Any],
    bucket_amounts: bool = True,
) -> Tuple[Dict[str, Any], Dict[str, str]]:
    """
    Produce a version of the matter safe to send to a retaining endpoint.

    Returns (sanitised_matter, replacements). `replacements` maps the
    placeholder back to the original value so output can be restored locally.
    """
    replacements: Dict[str, str] = {}
    clean = dict(matter)
    client_name = matter.get("client_name")

    for field in DROPPED_FIELDS:
        clean.pop(field, None)

    for field, token in TOKENISED_FIELDS.items():
        if clean.get(field):
            replacements[token] = str(clean[field])
            clean[field] = token

    for field in SCRUBBED_FIELDS:
        if clean.get(field):
            clean[field] = scrub_text(clean[field], replacements, client_name)

    # The defects carry the notice's own words limb by limb. Copy before
    # scrubbing — the caller's matter must keep its original text so the
    # partner-facing record is never the anonymised one.
    if clean.get("defects"):
        scrubbed_defects = []
        for defect in clean["defects"]:
            if not isinstance(defect, dict):
                scrubbed_defects.append(defect)
                continue
            defect = dict(defect)
            for field in DEFECT_SCRUBBED_FIELDS:
                if defect.get(field):
                    defect[field] = scrub_text(defect[field], replacements,
                                               client_name)
            # Lists of free text scrub item by item. A document the client
            # says it holds is described the way the client's staff describe
            # it — "credit note from Sri Balaji Traders, GSTIN 33AAB..." — so
            # the identifiers are in here exactly as they are in the prose.
            for field in DEFECT_SCRUBBED_LIST_FIELDS:
                items = defect.get(field)
                if isinstance(items, list):
                    defect[field] = [
                        scrub_text(item, replacements, client_name)
                        if isinstance(item, str) else item
                        for item in items
                    ]
            scrubbed_defects.append(defect)
        clean["defects"] = scrubbed_defects

    if bucket_amounts and clean.get("amount_disputed") not in (None, ""):
        replacements["[AMOUNT]"] = str(clean["amount_disputed"])
        clean["amount_disputed"] = _bucket_amount(clean["amount_disputed"])

    clean["_anonymised"] = True
    return clean, replacements


def restore_text(text: Optional[str], replacements: Dict[str, str]) -> str:
    """Put the real identifiers back into model output, for local display."""
    if not text:
        return ""
    result = text
    for placeholder, original in replacements.items():
        result = result.replace(placeholder, original)
    return result


def restore_structure(payload: Any, replacements: Dict[str, str]) -> Any:
    """Recursively restore identifiers across a nested result object."""
    if not replacements:
        return payload
    if isinstance(payload, str):
        return restore_text(payload, replacements)
    if isinstance(payload, list):
        return [restore_structure(item, replacements) for item in payload]
    if isinstance(payload, dict):
        return {k: restore_structure(v, replacements) for k, v in payload.items()}
    return payload


def audit_leaks(text: str, client_name: Optional[str] = None) -> Dict[str, list]:
    """
    Detect identifiers surviving in text that is about to leave the machine.

    Used as a belt-and-braces assertion before any free-tier call, and as the
    basis of the test that must never be allowed to fail.

    `client_name` extends the audit beyond statutory identifiers: the trade
    name is the identifier most likely to survive in prose, and an audit that
    only knows the regex table passes a matter whose client is named in every
    paragraph.
    """
    found: Dict[str, list] = {}
    for label, pattern in IDENTIFIER_RULES:
        matches = pattern.findall(text or "")
        if matches:
            found[label] = matches
    whole, _ = _name_patterns(client_name)
    matches = [m.group(0) for p in whole for m in p.finditer(text or "")]
    if matches:
        found["CLIENT_NAME"] = matches
    return found
