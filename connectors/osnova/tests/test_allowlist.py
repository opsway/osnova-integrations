"""A deployment for another OSNOVA instance: only its listed people's records, only its streams."""

from __future__ import annotations

import json

import httpx
import pytest
import respx
from pydantic import ValidationError

from osnova_connector import allowlist
from osnova_connector.app import handle, handle_support
from osnova_connector.config import Settings
from test_calendar import rec as meeting
from test_connector import ISSUE, OBSERVE, mail, push
from test_connector import S as OPSWAY
from test_grain import rec as recording

# A deployment that lists two people, as its settings give them (mixed case, spaces).
LISTED = Settings(
    **{
        **OPSWAY.model_dump(),
        "instance": "globex",
        "mailboxes": " Anna@Example.com, vlee@example.com ,",
        "streams": "email,calendar,grain",
    }
)
ACCEPTED = {"accepted": []}


def accepting(route_of=OBSERVE):
    """Mind's ingest, taking every event it is sent."""

    def answer(request: httpx.Request) -> httpx.Response:
        ids = [e["id"] for e in json.loads(request.content)["events"]]
        return httpx.Response(202, json={"accepted": ids})

    return respx.post(route_of).mock(side_effect=answer)


def sent(route) -> list[dict]:
    return [e for call in route.calls for e in json.loads(call.request.content)["events"]]


class TestSettings:
    def test_the_list_is_lower_cased_addresses(self):
        assert LISTED.mailbox_list == {"anna@example.com", "vlee@example.com"}
        assert LISTED.stream_set == {"email", "calendar", "grain"}

    def test_empty_is_everyone_and_every_stream(self):
        assert OPSWAY.mailbox_list == frozenset()
        assert OPSWAY.stream_set == set(allowlist.STREAMS)

    @pytest.mark.parametrize("entry", ["anna", "anna@", "@example.com", "anna@example",
                                       "anna smith@example.com", "a@b@example.com"])
    def test_an_entry_that_isnt_an_address_stops_the_service(self, entry):
        with pytest.raises(ValidationError, match="MAILBOXES"):
            Settings(**{**OPSWAY.model_dump(), "mailboxes": f"vlee@example.com,{entry}"})

    def test_with_support_clients_the_service_refuses_to_start(self):
        with pytest.raises(ValidationError, match="MAILBOXES and SUPPORT_INSTANCES"):
            Settings(
                **{
                    **OPSWAY.model_dump(),
                    "mailboxes": "vlee@example.com",
                    "support_instances": "globex:osnova.globex.example:osnova-mind-token-globex",
                }
            )

    def test_an_unknown_stream_stops_the_service(self):
        with pytest.raises(ValidationError, match="STREAMS: mail not one of"):
            Settings(**{**OPSWAY.model_dump(), "streams": "mail,calendar"})

    def test_from_the_environment(self, monkeypatch):
        monkeypatch.setenv("MAILBOXES", "Vlee@Example.com")
        monkeypatch.setenv("STREAMS", "email,grain")
        s = Settings(instance="globex", jira_site="example", org_domains="example.com")
        assert s.mailbox_list == {"vlee@example.com"}
        assert s.stream_set == {"email", "grain"}


class TestEmail:
    @respx.mock
    async def test_a_listed_mailbox_reaches_mind(self):
        route = accepting()
        assert await handle("email", push(mail()), LISTED) == (204, "ingested")
        assert [e["id"] for e in sent(route)] == ["email:CA+abc@mail.gmail.com"]

    @respx.mock
    async def test_an_unlisted_mailbox_never_does(self):
        route = accepting()
        other = mail(mailbox="jordan@example.com")
        assert await handle("email", push(other), LISTED) == (204, "not a listed mailbox")
        assert await handle("email", push(other, gz=True), LISTED) == (204, "not a listed mailbox")
        # A listed person in its To or Cc is not their mailbox.
        cc = mail(mailbox="jordan@example.com", cc=[{"email": "vlee@example.com"}])
        assert await handle("email", push(cc), LISTED) == (204, "not a listed mailbox")
        assert await handle("email", push(mail(mailbox=None)), LISTED) == (
            204,
            "not a listed mailbox",
        )
        assert route.call_count == 0

    @respx.mock
    async def test_the_rules_after_the_list_still_hold(self):
        route = accepting()
        private = mail(label_names=["Private"])
        assert await handle("email", push(private), LISTED) == (204, "private")
        assert route.call_count == 0


class TestCalendar:
    @respx.mock
    async def test_a_listed_mailbox_reaches_mind(self):
        route = accepting()
        assert await handle("calendar", push(meeting()), LISTED) == (204, "ingested")
        assert route.call_count == 1

    @respx.mock
    async def test_an_unlisted_mailbox_never_does(self):
        route = accepting()
        # Even with a listed person among its attendees: it is that mailbox's calendar.
        other = meeting(
            mailbox="jordan@example.com",
            attendees=[{"email": "vlee@example.com", "response_status": "accepted"}],
        )
        assert await handle("calendar", push(other), LISTED) == (204, "not a listed mailbox")
        assert route.call_count == 0


class TestGrain:
    NOBODY = {
        "owner": {"name": "Jordan Doe", "email": "jdoe@example.com"},
        "recorders": [{"name": "Jordan Doe", "email": "jdoe@example.com"}],
        "participants": [
            {"name": "Jordan Doe", "email": "jdoe@example.com", "attended": True},
            {"name": "Kurt Gale", "email": "KurtG@acme.example", "attended": False},
        ],
    }

    @respx.mock
    async def test_a_recording_a_listed_person_attended_reaches_mind(self):
        route = accepting()
        attended = recording(
            **{
                **self.NOBODY,
                "participants": [
                    *self.NOBODY["participants"],
                    {"name": "Victor Lee", "email": "VLee@Example.com", "attended": True},
                ],
            }
        )
        assert await handle("grain", push(attended), LISTED) == (204, "ingested")
        assert route.call_count == 1

    @pytest.mark.parametrize(
        "who",
        [
            {"owner": {"name": "Victor Lee", "email": "vlee@example.com"}},
            {"recorders": [{"name": "Victor Lee", "email": "vlee@example.com"}]},
            {"participants": [{"name": "Anna", "email": "anna@example.com", "attended": False}]},
        ],
    )
    def test_owner_recorder_or_invited_is_taking_part(self, who):
        r = recording(**{**self.NOBODY, **who})
        assert allowlist.record_refusal("grain", r, LISTED.mailbox_list) is None

    @respx.mock
    async def test_a_recording_no_listed_person_took_part_in_never_does(self):
        route = accepting()
        # Its action items neither, though one is given to a listed person by name only.
        notes = recording(
            **self.NOBODY,
            kind="notes",
            unresolved_participants=["Victor Lee"],
            action_items=[{"text": "Book UAT", "assignee": {"email": "vlee@example.com"}}],
        )
        assert await handle("grain", push(notes), LISTED) == (204, "no listed person took part")
        assert route.call_count == 0

    @respx.mock
    async def test_its_action_items_go_with_it(self):
        route = accepting()
        notes = recording(kind="notes")
        assert await handle("grain", push(notes), LISTED) == (204, "ingested")
        types = [e["type"] for e in sent(route)]
        assert types == ["meeting.notes", "action.assigned"]


class TestTheOtherStreams:
    @respx.mock
    @pytest.mark.parametrize("kind", ["jira", "github", "orc"])
    async def test_refused(self, kind):
        route = accepting()
        assert await handle(kind, push(ISSUE), LISTED) == (204, "not this deployment's stream")
        assert route.call_count == 0

    @respx.mock
    async def test_refused_with_every_stream_named(self):
        # The list decides even when STREAMS names a stream that isn't any one person's.
        route = accepting()
        every = Settings(**{**LISTED.model_dump(), "streams": ""})
        assert await handle("jira", push(ISSUE), every) == (204, "not this deployment's stream")
        assert await handle_support(push(ISSUE), every) == (204, "not this deployment's stream")
        assert route.call_count == 0

    @respx.mock
    async def test_support_tickets_refused(self):
        route = accepting()
        assert await handle_support(push(ISSUE), LISTED) == (204, "not this deployment's stream")
        assert route.call_count == 0

    @respx.mock
    async def test_a_stream_left_out_of_streams_is_refused(self):
        # A deployment that lists nobody but takes only some streams.
        route = accepting()
        some = Settings(**{**OPSWAY.model_dump(), "streams": "email"})
        assert await handle("calendar", push(meeting()), some) == (
            204,
            "not this deployment's stream",
        )
        assert await handle("email", push(mail()), some) == (204, "ingested")
        assert route.call_count == 1


class TestOpsWaysDeploymentUnchanged:
    @respx.mock
    async def test_every_mailbox_and_stream_as_before(self):
        route = accepting()
        assert await handle("email", push(mail(mailbox="jordan@example.com")), OPSWAY) == (
            204,
            "ingested",
        )
        assert await handle("calendar", push(meeting(mailbox="jordan@example.com")), OPSWAY) == (
            204,
            "ingested",
        )
        assert await handle("grain", push(recording(**TestGrain.NOBODY)), OPSWAY) == (
            204,
            "ingested",
        )
        assert await handle("jira", push(ISSUE), OPSWAY) == (204, "ingested")
        assert route.call_count == 4
