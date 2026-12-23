"""The quick screen and the server must call each intake field the same thing.

`QuickResponder.jsx` once stored the client as `entity_name`, the deadline as
`reply_due_date` and the reference as `reference_number`. The server knows
those fields as `client_name`, `due_date` and `notice_reference`. Nothing
failed: the anonymiser had no name to look for, so it removed none and its own
audit reported none, and the matter was filed with no deadline.

So the payload here is not typed out by hand. `_screen_payload` reads the
field names out of the screen's source and applies them to a real extraction,
which is what the browser does. Every name and number below is invented.
"""

import json
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend import (config, deadlines, defects, grounding, intake, panel,
                     sanitizer, storage)
from backend.domains import get_pack

SCREEN = (Path(__file__).resolve().parent.parent
          / "frontend" / "src" / "components" / "QuickResponder.jsx")

TOKEN = "test-quick-screen-token"
HEADERS = {"Authorization": f"Bearer {TOKEN}"}

CLIENT = "Zephyrine Widgets Private Limited"
REFERENCE = "ZD330825012345X"
DUE = "2031-07-15"

NOTICE = f"""FORM GST ASMT-10
Reference No. : {REFERENCE}
GSTIN : 33AABCZ1234L1Z5
Legal Name : {CLIENT}
Tax Period : FY 2023-24
Date : 15/06/2031
Date by which reply has to be submitted : 15/07/2031
"""

OLD_NAMES = {
    "entity_name": CLIENT,
    "reply_due_date": DUE,
    "reference_number": REFERENCE,
}


def _screen_payload(**changes):
    """What the quick screen posts after reading NOTICE."""
    source = SCREEN.read_text(encoding="utf-8")
    pairs = re.findall(r"^\s*(\w+): extracted\.(\w+)", source, re.MULTILINE)
    assert len(pairs) > 8, "the screen's form mapping was not found"

    extracted = intake.extract_fields_local(NOTICE, get_pack("gst"))["fields"]
    extracted["facts"] = (f"{CLIENT} filed its returns in time. "
                          "Zephyrine holds every invoice.")
    extracted["defects"] = [defects.new_defect(
        1, f"Excess ITC availed by {CLIENT}", "itc_excess_2b",
        department_contention=f"Tvl. {CLIENT} availed excess credit.",
        amount_by_head={"cgst": 50000, "sgst": 50000},
    )]
    payload = {ours: extracted.get(theirs) or "" for ours, theirs in pairs}
    payload.update(changes)
    return payload


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "APP_ACCESS_TOKEN", TOKEN)
    monkeypatch.setattr(config, "DATA_DIR", str(tmp_path / "conversations"))
    monkeypatch.setattr(config, "STATE_DIR", str(tmp_path))
    from backend import main as main_module

    async def fake(*args, **kwargs):
        yield {"type": "summary",
               "data": {"determination": {"defects": []}},
               "metadata": {"tier": "pro"}}

    monkeypatch.setattr(main_module, "run_panel_stream", fake)
    return TestClient(main_module.app)


@pytest.fixture
def prompts(monkeypatch):
    """Every prompt that would have left the machine, grounding included."""
    sent = []

    async def fake_ask(model, messages, **kwargs):
        sent.extend(m["content"] for m in messages)
        return {"ok": True, "content": "analysis", "usage": None,
                "model": model}

    monkeypatch.setattr(config, "PANEL_WEB_GROUNDING", True)
    monkeypatch.setattr(panel, "ask_model", fake_ask)
    monkeypatch.setattr(grounding, "ask_model", fake_ask)
    return sent


async def _run(matter, tier="draft"):
    return [event async for event in panel.run_panel_stream(
        matter, tier_name=tier, skip_verification=True)]


def _post(client, payload, tier="pro"):
    return client.post("/api/panel/run", headers=HEADERS,
                       json={"intake": payload, "tier": tier})


class TestTheClientNameNeverReachesAPrompt:

    async def test_from_the_payload_the_screen_sends(self, prompts):
        events = await _run(_screen_payload())
        errors = [e["message"] for e in events if e["type"] == "error"]
        assert not errors, errors
        assert prompts, "no model was ever called"
        outgoing = "\n".join(prompts)
        assert "zephyrine" not in outgoing.lower()
        assert REFERENCE not in outgoing

    async def test_from_a_browser_still_sending_the_old_name(self, prompts):
        payload = _screen_payload()
        payload.pop("client_name", None)
        await _run({**payload, "entity_name": CLIENT})
        assert prompts
        assert "zephyrine" not in "\n".join(prompts).lower()


class TestTheReferenceIsWithheldNotFatal:
    """
    A portal reference holds twelve digits in a row, which the leak audit
    reads as a bank account. Once the screen sent it under the right name,
    every anonymised run on a portal notice would have aborted.
    """

    @pytest.mark.parametrize("field", ["notice_reference", "notice_arn", "din"])
    def test_the_audit_passes_and_the_value_comes_back(self, field):
        clean, replacements = sanitizer.sanitize_matter(
            {"client_name": CLIENT, field: REFERENCE})
        assert not sanitizer.audit_leaks(str(clean[field]), CLIENT)
        assert sanitizer.restore_text(
            f"Notice {clean[field]} refers.", replacements
        ) == f"Notice {REFERENCE} refers."


class TestAnAnonymisedRunNeedsTheClientName:

    @pytest.mark.parametrize("name", ["", "   ", None, "-"])
    async def test_the_panel_stops_before_any_model_call(self, prompts, name):
        events = await _run(_screen_payload(client_name=name))
        assert [e["type"] for e in events] == ["error"]
        assert "client name" in events[0]["message"].lower()
        assert not prompts

    def test_the_api_says_so_and_stores_nothing(self, client):
        response = _post(client, _screen_payload(client_name=""), "draft")
        assert response.status_code == 400
        assert "client name" in response.json()["detail"].lower()
        assert storage.list_matters() == []

    def test_a_tier_that_does_not_anonymise_is_unaffected(self, client):
        assert _post(client, _screen_payload(client_name="")).status_code == 200


class TestTheDueDateReachesTheDeadlineList:

    def test_from_the_payload_the_screen_sends(self, client):
        assert _post(client, _screen_payload()).status_code == 200
        [row] = client.get("/api/matters", headers=HEADERS).json()
        assert row["due_date"] == DUE
        assert row["deadline_label"] != deadlines.describe(None)
        assert "20310715" in client.get(
            "/api/matters/calendar.ics", headers=HEADERS).text

    def test_from_a_date_typed_in_by_hand(self, client):
        _post(client, _screen_payload(due_date="2031-08-01"))
        [row] = client.get("/api/matters", headers=HEADERS).json()
        assert row["due_date"] == "2031-08-01"

    def test_the_question_fills_the_field_the_deadline_is_read_from(self):
        def asked(fields):
            return [q for q in intake.build_clarifying_questions(
                fields, {}, {}, []) if q["id"] == "missing_due_date"]

        [question] = asked({})
        assert question["field_key"] == "due_date"
        assert question["type"] == "date"
        assert not asked({"due_date": DUE}), "asked for a date already read"


class TestTheOldNamesAreMapped:

    CURRENT = {"client_name": CLIENT, "due_date": DUE,
               "notice_reference": REFERENCE}

    def test_a_run_from_an_older_browser_is_stored_under_current_names(
            self, client):
        _post(client, {"notice_type": "ASMT-10", **OLD_NAMES})
        [row] = storage.list_matters()
        with open(storage._matter_path(row["id"])) as stored:
            assert json.load(stored)["intake"] == {
                "notice_type": "ASMT-10", **self.CURRENT}

    def test_a_matter_saved_under_the_old_names_still_works(self, client):
        storage.save_matter({"id": "old", "created_at": "2026-01-01",
                             "intake": dict(OLD_NAMES)})
        assert storage.get_matter("old")["intake"] == self.CURRENT
        [row] = storage.list_matters()
        assert (row["client_name"], row["due_date"]) == (CLIENT, DUE)

    def test_an_inline_export_from_an_older_browser_names_the_client(
            self, client):
        response = client.post(
            "/api/panel/export-inline", headers=HEADERS,
            json={"intake": dict(OLD_NAMES), "tier": "pro"})
        assert response.status_code == 200
        assert "Zephyrine" in response.headers["content-disposition"]

    def test_a_blank_current_field_does_not_hide_the_old_value(self):
        assert storage.upgrade_intake(
            {"client_name": " ", "entity_name": CLIENT}
        ) == {"client_name": CLIENT}

    def test_a_filled_current_field_wins(self):
        assert storage.upgrade_intake(
            {"due_date": DUE, "reply_due_date": "2030-01-01"}
        ) == {"due_date": DUE}


class TestTheScreenUsesNamesTheServerKnows:

    def test_every_form_field_is_a_server_field(self):
        source = SCREEN.read_text(encoding="utf-8")
        used = set(re.findall(r"\b(?:form|extracted)\.(\w+)", source))
        used |= set(re.findall(r"\.\.\.f, (\w+):", source))
        pack = get_pack("gst")
        known = {f["key"] for f in pack.intake_schema()["fields"]}
        known |= set(intake.extract_fields_local(NOTICE, pack)["fields"])
        known |= {"defects"}
        assert used <= known, f"unknown to the server: {sorted(used - known)}"

    @pytest.mark.parametrize("field", ["client_name", "due_date"])
    def test_the_user_can_enter_it(self, field):
        assert f"...f, {field}: e.target.value" in SCREEN.read_text(
            encoding="utf-8")

    def test_no_screen_uses_an_old_name(self):
        for path in SCREEN.parent.parent.rglob("*.js*"):
            text = path.read_text(encoding="utf-8")
            for old in OLD_NAMES:
                assert old not in text, f"{path.name} uses {old}"

    def test_an_attached_reconciliation_is_sent(self):
        """The endpoint returns the summary itself, not a `summary` key."""
        source = SCREEN.read_text(encoding="utf-8")
        assert "recon?.summary" not in source
        assert re.search(r"reconciliation: recon\b", source)


class TestReadingANoticeWhoseClientIsNotNamed:
    """
    The upload step sends the notice to a model before the user has typed
    anything. If the name is not found in the text, it cannot be removed.
    """

    UNNAMED = (
        "FORM GST ASMT-10\nGSTIN : 33AABCZ1234L1Z5\nTax Period : FY 2023-24\n"
        "It is noticed that Zephyrine Widgets availed input tax credit in "
        "excess of that appearing in GSTR-2B. " * 3)

    @pytest.fixture
    def sent(self, monkeypatch):
        prompts = []

        async def fake_ask(model, messages, **kwargs):
            prompts.extend(m["content"] for m in messages)
            return {"ok": True, "usage": None, "content": json.dumps(
                {"issues": "Excess credit.", "facts": "A trader."})}

        monkeypatch.setattr(intake, "ask_model", fake_ask)
        return prompts

    async def _read(self, text, tier):
        return await intake.read_notice(
            "notice.txt", text.encode(), get_pack("gst"),
            config.get_tier(tier))

    async def test_it_is_not_sent_and_the_reader_is_told(self, sent):
        assert intake.find_entity_name(self.UNNAMED) is None
        result = await self._read(self.UNNAMED, "draft")
        assert not sent
        assert any("client name" in w.lower() and "not sent" in w
                   for w in result["warnings"])
        # What is read without a model still arrives.
        assert result["fields"]["gstin"] == "33AABCZ1234L1Z5"
        assert result["fields"]["defects"]

    async def test_a_named_notice_is_still_read_without_its_name(self, sent):
        named = NOTICE + f"{CLIENT} availed excess input tax credit."
        result = await self._read(named, "draft")
        assert sent
        assert "zephyrine" not in "\n".join(sent).lower()
        assert result["fields"]["issues"] == "Excess credit."

    async def test_a_tier_that_does_not_anonymise_is_unaffected(self, sent):
        await self._read(self.UNNAMED, "pro")
        assert sent

    async def test_a_name_that_survives_the_scrub_is_caught(
            self, sent, monkeypatch):
        monkeypatch.setattr(intake.sanitizer, "scrub_text",
                            lambda text, *args, **kwargs: CLIENT)
        result = await self._read(NOTICE, "draft")
        assert not sent
        assert any("CLIENT_NAME" in w for w in result["warnings"])
