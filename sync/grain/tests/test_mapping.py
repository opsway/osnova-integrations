"""Recording → records. Where the identity decision actually lives."""

from __future__ import annotations

from grain_sync.config import Settings
from grain_sync.ingest import participants_of, to_meeting

# One real recording, field for field as the API answered, with the participant
# list that makes this lane hard: four people, one of whom appears twice — once
# as a calendar contact with an address and once as a Zoom label without one.
#
# Tags carry one project key that the graph holds (`ACMECD`) and one tag that
# is not a key at all, which is the split every real recording has.
RECORDING = {
    "id": "a1b2c3d4-0000-4000-8000-000000000001",
    "title": "Quarterly planning review",
    "start_datetime": "2026-08-20T16:32:48Z",
    "end_datetime": "2026-08-20T16:44:04Z",
    "duration_ms": 676000,
    "source": "zoom",
    "media_type": "video",
    "share_state": "workspace",
    "url": "https://grain.com/share/recording/a1b2c3d4/AbCdEfGh",
    "thumbnail_url": "https://media.grain.com/thumb.jpg?sig=expires-soon",
    "participant_scope": "external",
    "tags": ["ACMECD", "backorders-flow"],
    "teams": [{"id": "t1", "name": "Delivery"}],
    "meeting_type": {"id": "m1", "name": "Client call", "scope": "external"},
    "calendar_event": {"ical_uid": "abc@google.com"},
    "recorders": [{"id": "u1", "name": "Victor Lee",
                   "email": "vlee@example.com", "participant_id": "p1"}],
    "participants": [
        {"id": "p1", "name": "Victor Lee", "email": "vlee@example.com",
         "scope": "internal", "confirmed_attendee": True},
        {"id": "p2", "name": "Kurt", "email": None, "scope": "unknown",
         "confirmed_attendee": True},
        {"id": "p3", "name": "Jordan Doe", "email": "jdoe@example.com",
         "scope": "internal", "confirmed_attendee": True},
        {"id": "p4", "name": "Kurt Gale", "email": "kurtg@acme.example",
         "scope": "external", "confirmed_attendee": False},
    ],
}


def settings() -> Settings:
    return Settings(_env_file=None, grain_workspace="opsway",  # type: ignore[call-arg]
                    jira_site="example", not_people="", grain_token="t")


class TestParticipants:
    def test_every_participant_survives_normalisation(self):
        assert len(participants_of(RECORDING)) == 4

    def test_a_missing_confirmed_flag_means_present(self):
        # Grain sets it false to say it did *not* see them. Defaulting the other
        # way would report every attendee of every meeting as a no-show.
        [p] = participants_of({"participants": [{"name": "X", "email": "x@y.z"}]})
        assert p.confirmed_attendee is True

    def test_a_participant_with_neither_name_nor_email_is_dropped(self):
        assert participants_of({"participants": [{"id": "p9"}]}) == []


class TestRecorders:
    def test_the_recorder_is_an_account_but_not_an_attendee_by_that_fact(self):
        # Somebody can upload a recording of a meeting they were not in. Here the
        # recorder is also a participant, so both facts are true of one account.
        meeting, accounts = to_meeting(settings(), RECORDING, participants_of(RECORDING))
        assert meeting.recorder_uids == ["grain:opsway:account:vlee@example.com"]
        assert "grain:opsway:account:vlee@example.com" in accounts

    def test_a_recorder_who_was_not_in_the_participant_list_still_gets_an_account(self):
        # The audio-upload case: every speaker is unnamed and the uploader is the
        # only identified human in the record.
        node = dict(RECORDING, participants=[
            {"id": "s1", "name": "Speaker 1", "email": None},
            {"id": "s2", "name": "Speaker 2", "email": None},
        ], recorders=[{"id": "u9", "name": "Olivia Kim", "email": "okim@example.com"}])
        meeting, accounts = to_meeting(settings(), node, participants_of(node))
        assert meeting.recorder_uids == ["grain:opsway:account:okim@example.com"]
        # Both speakers are labels; the uploader is the only node.
        assert meeting.unresolved_participants == ["Speaker 1", "Speaker 2"]
        assert list(accounts) == ["grain:opsway:account:okim@example.com"]

    def test_a_recorder_with_no_address_is_not_written(self):
        # Nothing claims they were present, so there is nothing to key.
        node = dict(RECORDING, recorders=[{"id": "u9", "name": "Nobody"}])
        meeting, _ = to_meeting(settings(), node, participants_of(node))
        assert meeting.recorder_uids == []


class TestDuration:
    def test_milliseconds_are_taken_as_given(self):
        meeting, _ = to_meeting(settings(), RECORDING, participants_of(RECORDING))
        assert meeting.duration_ms == 676000

    def test_a_clock_string_is_accepted_too(self):
        # The documented field is `duration_ms`; the deployed API answered
        # "00:11:16". Reading only one of them loses the field silently.
        node = {k: v for k, v in RECORDING.items() if k != "duration_ms"}
        node["duration"] = "00:11:16"
        meeting, _ = to_meeting(settings(), node, participants_of(node))
        assert meeting.duration_ms == 676000

    def test_nonsense_is_none_rather_than_a_guess(self):
        node = {k: v for k, v in RECORDING.items() if k != "duration_ms"}
        node["duration"] = "eleven minutes"
        meeting, _ = to_meeting(settings(), node, participants_of(node))
        assert meeting.duration_ms is None


class TestProjectsFromTags:
    def test_a_key_shaped_tag_becomes_a_project_candidate(self):
        meeting, _ = to_meeting(settings(), RECORDING, participants_of(RECORDING))
        assert meeting.project_uids == ["jira:example:project:ACMECD"]

    def test_a_tag_that_is_not_key_shaped_is_kept_and_not_proposed(self):
        meeting, _ = to_meeting(settings(), RECORDING, participants_of(RECORDING))
        assert meeting.unresolved_tags == ["backorders-flow"]
        assert "backorders-flow" in meeting.tags

    def test_case_does_not_decide_it(self):
        # People type `lmn2`. The graph decides whether it names a project, not
        # the shift key.
        node = dict(RECORDING, tags=["lmn2"])
        meeting, _ = to_meeting(settings(), node, participants_of(node))
        assert meeting.project_uids == ["jira:example:project:LMN2"]

    def test_nothing_is_inferred_from_the_title_or_the_participants(self):
        # The recording is a Acme call with a acme.example attendee. With
        # no tag, it names no project — because no source stated one.
        node = dict(RECORDING, tags=[])
        meeting, _ = to_meeting(settings(), node, participants_of(node))
        assert meeting.project_uids == []


class TestMapping:
    def test_an_addressed_participant_is_keyed_on_the_address(self):
        # Not on the participant id: that is a UUID per
        # participant-in-a-recording, so keying on it would mint a new account
        # for the same human at every meeting.
        _, accounts = to_meeting(settings(), RECORDING, participants_of(RECORDING))
        assert {a for a in accounts if ":account:" in a} == {
            "grain:opsway:account:vlee@example.com",
            "grain:opsway:account:jdoe@example.com",
            "grain:opsway:account:kurtg@acme.example",
        }

    def test_an_addressless_participant_becomes_a_label_not_a_node(self):
        # Nothing the REST API offers identifies them: the row id changes every
        # recording and the person layer refuses a service credential. So the
        # mirror records the label and phase two resolves it.
        meeting, accounts = to_meeting(settings(), RECORDING, participants_of(RECORDING))
        assert meeting.unresolved_participants == ["Kurt"]
        assert meeting.unresolved_participant_count == 1
        assert not any(":speaker:" in uid for uid in accounts)
        assert all(":account:" in uid for uid in accounts)

    def test_the_same_label_in_two_recordings_is_not_two_nodes(self):
        # The bug this replaced: one colleague became hundreds of nodes, one per
        # appearance.
        _, a = to_meeting(settings(), RECORDING, participants_of(RECORDING))
        other = dict(RECORDING, id="11111111-2222-3333-4444-555555555555")
        _, b = to_meeting(settings(), other, participants_of(other))
        assert set(a) == set(b)

    def test_two_identical_labels_in_one_recording_collapse(self):
        # Grain lists a label twice when somebody rejoins. Two identical names
        # are one label as far as anything downstream can tell.
        node = dict(RECORDING, recorders=[], participants=[
            {"id": "pa", "name": "Kurt", "email": None},
            {"id": "pb", "name": "Kurt", "email": None},
        ])
        meeting, accounts = to_meeting(settings(), node, participants_of(node))
        assert meeting.unresolved_participants == ["Kurt"]
        assert accounts == {}

    def test_one_human_with_two_addresses_is_two_accounts(self):
        # Measured on a real recording: the same person arrived as a personal
        # gmail invite and a work address in the same meeting. Two accounts, one
        # SAME_AS to write, and no guess made here.
        node = dict(RECORDING, recorders=[], participants=[
            {"id": "p1", "name": "cq.home", "email": "cq.home@gmail.com"},
            {"id": "p2", "name": "c.quinn", "email": "c.quinn@client-c.example"},
        ])
        _, accounts = to_meeting(settings(), node, participants_of(node))
        assert len(accounts) == 2 and all(":account:" in u for u in accounts)

    def test_an_unconfirmed_attendee_is_invited_not_attending(self):
        meeting, _ = to_meeting(settings(), RECORDING, participants_of(RECORDING))
        assert meeting.invited_uids == ["grain:opsway:account:kurtg@acme.example"]
        assert "grain:opsway:account:kurtg@acme.example" not in meeting.attendee_uids

    def test_every_participant_is_accounted_for(self):
        # Attendance is incomplete by construction and must say so: the edges plus
        # the labels have to add up to the participant count, or "meetings where
        # we do not know who was in the room" is unanswerable.
        meeting, _ = to_meeting(settings(), RECORDING, participants_of(RECORDING))
        assert meeting.participant_count == 4
        assert (len(meeting.attendee_uids) + len(meeting.invited_uids)
                + meeting.unresolved_participant_count) == 4

    def test_the_counts_reconcile_against_grains_own_row_count(self):
        # rows == bots + duplicates + unmapped + people, for every shape of
        # payload. The first version of this counted only the twin merge and 225
        # real meetings failed to add up.
        every_awkward_case = dict(RECORDING, recorders=[], participants=[
            {"id": "1", "name": "Olivia Kim", "email": "okim@example.com",
             "scope": "internal", "confirmed_attendee": False},
            {"id": "2", "name": "Olivia Kim", "email": None,          # twin
             "confirmed_attendee": True},
            {"id": "3", "name": "Olivia K", "email": "okim@example.com"},  # same address
            {"id": "4", "name": "Chris Q", "email": None},           # label
            {"id": "5", "name": "Chris Q", "email": None},           # label again
            {"id": "6", "name": "Grain Recorder", "email": None},     # bot
            {"id": "7", "name": None, "email": None},                 # unmapped
        ])
        for node in (RECORDING, TestInvitationAndObservation.ARTSCROLL,
                     every_awkward_case):
            m, _ = to_meeting(settings(), node, participants_of(node))
            assert m.source_row_count == (m.bot_participant_count
                                          + m.duplicate_row_count
                                          + m.unmapped_row_count
                                          + m.participant_count), m.name

    def test_the_awkward_payload_lands_where_it_should(self):
        node = dict(RECORDING, recorders=[], participants=[
            {"id": "1", "name": "Olivia Kim", "email": "okim@example.com"},
            {"id": "2", "name": "Olivia Kim", "email": None},
            {"id": "3", "name": "Olivia K", "email": "okim@example.com"},
            {"id": "4", "name": "Chris Q", "email": None},
            {"id": "5", "name": "Chris Q", "email": None},
            {"id": "6", "name": "Grain Recorder", "email": None},
            {"id": "7", "name": None, "email": None},
        ])
        m, accounts = to_meeting(settings(), node, participants_of(node))
        assert m.source_row_count == 7
        assert m.bot_participant_count == 1
        assert m.unmapped_row_count == 1
        assert m.participant_count == 2          # Olivia, and the "Chris Q" label
        assert m.duplicate_row_count == 3        # the twin, the second address, the second label
        assert list(accounts) == ["grain:opsway:account:okim@example.com"]
        assert m.unresolved_participants == ["Chris Q"]

    def test_no_transcript_or_summary_reaches_the_record(self):
        node = dict(RECORDING, ai_summary={"text": "they agreed to ship"},
                    ai_action_items=[{"text": "send the estimate"}])
        meeting, _ = to_meeting(settings(), node, participants_of(node))
        blob = meeting.model_dump_json()
        assert "agreed to ship" not in blob and "send the estimate" not in blob

    def test_the_expiring_thumbnail_is_not_part_of_the_version(self):
        # It carries a signature that rotates, so hashing it would mark every
        # recording changed on every run.
        a, _ = to_meeting(settings(), RECORDING, participants_of(RECORDING))
        b, _ = to_meeting(settings(), dict(RECORDING, thumbnail_url="https://x/y?sig=new"),
                          participants_of(RECORDING))
        assert a.version == b.version

    def test_a_retitled_recording_is_stale(self):
        a, _ = to_meeting(settings(), RECORDING, participants_of(RECORDING))
        b, _ = to_meeting(settings(), dict(RECORDING, title="Quarterly planning — round 2"),
                          participants_of(RECORDING))
        assert a.version != b.version

    def test_a_participant_resolved_later_makes_the_meeting_stale(self):
        # The case that forced a computed digest: Grain resolves a phone-number
        # participant to an address hours after the call, and states no
        # updated_at when it does.
        late = [dict(p, email="kurt@acme.example", scope="external")
                if p["name"] == "Kurt" else p for p in RECORDING["participants"]]
        a, _ = to_meeting(settings(), RECORDING, participants_of(RECORDING))
        b, _ = to_meeting(settings(), dict(RECORDING, participants=late),
                          participants_of({"participants": late}))
        assert a.version != b.version

    def test_the_share_url_is_carried_under_either_field_name(self):
        node = {k: v for k, v in RECORDING.items() if k != "url"}
        node["recording_url"] = "https://grain.com/share/recording/a1b2c3d4/tok"
        meeting, _ = to_meeting(settings(), node, participants_of(node))
        assert meeting.url and meeting.url.endswith("/tok")


class TestParticipantScope:
    """The public API returns this only as a filter, so it is folded from the
    participants — and its absence cost a full sweep with the field null on every
    meeting."""

    def test_an_external_participant_makes_the_meeting_external(self):
        node = {k: v for k, v in RECORDING.items() if k != "participant_scope"}
        meeting, _ = to_meeting(settings(), node, participants_of(node))
        assert meeting.participant_scope == "external"

    def test_all_internal_stays_internal(self):
        node = dict(RECORDING, recorders=[], participants=[
            {"id": "p1", "name": "A", "email": "a@example.com", "scope": "internal"},
            {"id": "p2", "name": "B", "email": "b@example.com", "scope": "internal"},
        ])
        node.pop("participant_scope")
        meeting, _ = to_meeting(settings(), node, participants_of(node))
        assert meeting.participant_scope == "internal"

    def test_unknown_alone_decides_nothing(self):
        # An addressless participant says nothing about whether anybody was
        # external, so claiming either would be an inference rather than a fold.
        node = dict(RECORDING, recorders=[], participants=[
            {"id": "p1", "name": "Speaker 1", "email": None},
            {"id": "p2", "name": "Speaker 2", "email": None},
        ])
        node.pop("participant_scope")
        meeting, _ = to_meeting(settings(), node, participants_of(node))
        assert meeting.participant_scope is None

    def test_a_stated_value_is_preferred_over_the_fold(self):
        node = dict(RECORDING, participant_scope="internal")
        meeting, _ = to_meeting(settings(), node, participants_of(node))
        assert meeting.participant_scope == "internal"


class TestInvitationAndObservation:
    """Grain's participant list joins the invite with the in-call roster and does
    not reconcile them. Its own UI shows the same people twice."""

    ARTSCROLL = dict(RECORDING, recorders=[], participants=[
        {"id": "a1", "name": "Kris Ross", "scope": "external",
         "email": "kris@partner.example", "confirmed_attendee": False},
        {"id": "a2", "name": "Evan Wu", "scope": "internal",
         "email": "ewu@example.com", "confirmed_attendee": False},
        {"id": "a3", "name": "Jordan Doe", "scope": "internal",
         "email": "jdoe@example.com", "confirmed_attendee": False},
        {"id": "b1", "name": "Grain Recorder", "scope": "unknown", "email": None,
         "confirmed_attendee": True},
        {"id": "b2", "name": "Evan Wu", "scope": "unknown", "email": None,
         "confirmed_attendee": True},
        {"id": "b3", "name": "Jordan Doe", "scope": "unknown", "email": None,
         "confirmed_attendee": True},
    ])

    def test_the_observation_row_merges_into_its_invitation(self):
        meeting, accounts = to_meeting(settings(), self.ARTSCROLL,
                                       participants_of(self.ARTSCROLL))
        assert len(accounts) == 3
        # Both observation rows merged into their invitations, and the only row
        # left — Grain's own recorder — is software and never mirrored at all.
        assert meeting.unresolved_participants == []
        assert meeting.bot_participant_count == 1

    def test_observed_beats_invited_when_the_two_disagree(self):
        # The addressed row said invited-not-seen; the addressless one said seen.
        # Dropping the second would record the attendance as an absence.
        meeting, _ = to_meeting(settings(), self.ARTSCROLL,
                                participants_of(self.ARTSCROLL))
        assert "grain:opsway:account:ewu@example.com" in meeting.attendee_uids
        assert "grain:opsway:account:jdoe@example.com" in meeting.attendee_uids
        # Kris had no observation row, so she stays invited-only.
        assert meeting.invited_uids == ["grain:opsway:account:kris@partner.example"]

    def test_nothing_is_merged_across_recordings(self):
        # The same label in another recording with no addressed twin stays a
        # label. Matching it to an account seen elsewhere is the inference that
        # produced hundreds of nodes for one colleague.
        node = dict(RECORDING, recorders=[], participants=[
            {"id": "x", "name": "Evan Wu", "email": None,
             "confirmed_attendee": True},
            {"id": "y", "name": "Olivia Kim", "email": "okim@example.com",
             "scope": "internal", "confirmed_attendee": True},
        ])
        meeting, accounts = to_meeting(settings(), node, participants_of(node))
        assert meeting.unresolved_participants == ["Evan Wu"]
        assert list(accounts) == ["grain:opsway:account:okim@example.com"]


class TestBots:
    """Software is not a participant. `sync/github` has held `accountType: bot`
    since it was written; before this rule, `Spinach AI` and `Meeting Notetaker`
    were the third and fourth most common labels in the whole corpus."""

    def test_grains_own_recorder_is_not_mirrored(self):
        node = dict(RECORDING, recorders=[], participants=[
            {"id": "b", "name": "Grain Recorder", "email": None},
            {"id": "h", "name": "Olivia Kim", "email": "okim@example.com",
             "scope": "internal"},
        ])
        meeting, accounts = to_meeting(settings(), node, participants_of(node))
        assert meeting.unresolved_participants == []
        assert list(accounts) == ["grain:opsway:account:okim@example.com"]

    def test_the_count_is_kept_so_nothing_vanishes_silently(self):
        node = dict(RECORDING, recorders=[], participants=[
            {"id": "b1", "name": "Spinach AI", "email": None},
            {"id": "b2", "name": "meeting2", "email": "meeting2@bot.spinach.ai"},
            {"id": "h", "name": "Olivia Kim", "email": "okim@example.com"},
        ])
        meeting, _ = to_meeting(settings(), node, participants_of(node))
        assert meeting.bot_participant_count == 2
        assert meeting.participant_count == 1

    def test_a_notetaker_named_after_a_person_is_still_a_bot(self):
        # "Fireflies.ai Notetaker Max" attends many meetings and is not Max.
        node = dict(RECORDING, recorders=[], participants=[
            {"id": "b", "name": "Fireflies.ai Notetaker Max",
             "email": "max@vendor.example", "scope": "external"},
        ])
        meeting, accounts = to_meeting(settings(), node, participants_of(node))
        assert accounts == {} and meeting.bot_participant_count == 1

    def test_a_person_whose_name_contains_bot_or_ai_is_not_a_bot(self):
        # The rule is product names and `bot.` subdomains, precisely so that
        # Ben and Mark survive it.
        node = dict(RECORDING, recorders=[], participants=[
            {"id": "1", "name": "Ben Nash", "email": "ben@example.com"},
            {"id": "2", "name": "Mark Ames", "email": "mark@example.com"},
        ])
        meeting, accounts = to_meeting(settings(), node, participants_of(node))
        assert len(accounts) == 2 and meeting.bot_participant_count == 0

    def test_a_bot_never_counts_as_a_recorder_either(self):
        node = dict(RECORDING, participants=[], recorders=[
            {"id": "b", "name": "Grain Recorder", "email": "rec@bot.grain.com"}])
        meeting, accounts = to_meeting(settings(), node, participants_of(node))
        assert meeting.recorder_uids == [] and accounts == {}


class TestTheDigestTracksTheMapping:
    def test_a_changed_mapping_rule_makes_the_meeting_stale(self):
        # A rule change that leaves the digest untouched writes nothing: the run
        # reports `stale=0 unchanged=5340` and looks like a success. So the row
        # accounting rides in the digest.
        node = dict(RECORDING, recorders=[], participants=[
            {"id": "1", "name": "Olivia Kim", "email": "okim@example.com"},
            {"id": "2", "name": "Spinach AI", "email": None},
        ])
        with_bot_rule, _ = to_meeting(settings(), node, participants_of(node))
        # Simulate the rule not existing: the bot becomes an ordinary label.
        import grain_sync.ingest as ing

        original = ing.BOT_WORDS
        try:
            ing.BOT_WORDS = ()
            without, _ = to_meeting(settings(), node, participants_of(node))
        finally:
            ing.BOT_WORDS = original
        assert with_bot_rule.version != without.version


class TestRoomsAndSharedDevices:
    # The deployment's list, as its settings give it (NOT_PEOPLE).
    ROOMS = "ACME HOUSE, globex PL"

    @staticmethod
    def rooms_settings() -> Settings:
        return Settings(_env_file=None, grain_workspace="opsway",  # type: ignore[call-arg]
                        jira_site="example", not_people=TestRoomsAndSharedDevices.ROOMS,
                        grain_token="t")

    def test_a_room_account_is_not_a_person(self):
        # Two client rooms dialling in from one shared machine each.
        node = dict(RECORDING, recorders=[], participants=[
            {"id": "1", "name": "ACME HOUSE", "email": None},
            {"id": "2", "name": "globex PL", "email": None},
            {"id": "3", "name": "Meeting Recorder", "email": None},
            {"id": "4", "name": "Olivia Kim", "email": "okim@example.com"},
        ])
        s = self.rooms_settings()
        meeting, accounts = to_meeting(s, node, participants_of(node, s.rooms))
        assert meeting.unresolved_participants == []
        assert meeting.bot_participant_count == 3
        assert list(accounts) == ["grain:opsway:account:okim@example.com"]

    def test_the_room_list_is_literal_not_a_caps_rule(self):
        # An all-caps name is not a rule: a surname in caps is still a person.
        node = dict(RECORDING, recorders=[], participants=[
            {"id": "1", "name": "DELTA ONE", "email": None},
            {"id": "2", "name": "PARKER", "email": None},
        ])
        s = self.rooms_settings()
        meeting, _ = to_meeting(s, node, participants_of(node, s.rooms))
        assert meeting.bot_participant_count == 0
        assert meeting.unresolved_participants == ["DELTA ONE", "PARKER"]


class TestDialIns:
    """A masked phone number is stable enough to key and useless as an identity."""

    def test_a_masked_number_is_not_a_label(self):
        node = dict(RECORDING, recorders=[], participants=[
            {"id": "1", "name": "+1 555-***-**01", "email": None},
            {"id": "2", "name": "+1 555-***-**02", "email": None},
            {"id": "3", "name": "Olivia Kim", "email": "okim@example.com"},
        ])
        meeting, accounts = to_meeting(settings(), node, participants_of(node))
        assert meeting.unresolved_participants == []
        assert meeting.dial_in_participant_count == 2
        assert meeting.bot_participant_count == 0
        assert list(accounts) == ["grain:opsway:account:okim@example.com"]

    def test_a_name_containing_digits_is_still_a_name(self):
        # `Jessie 1991` is a person. The test is "no letters at all", precisely
        # so that a name with a number in it survives.
        node = dict(RECORDING, recorders=[], participants=[
            {"id": "1", "name": "Jessie 1991", "email": None},
            {"id": "2", "name": "annatest", "email": None},
        ])
        meeting, _ = to_meeting(settings(), node, participants_of(node))
        assert meeting.dial_in_participant_count == 0
        assert meeting.unresolved_participants == ["Jessie 1991", "annatest"]

    def test_the_invariant_still_closes_with_dial_ins(self):
        node = dict(RECORDING, recorders=[], participants=[
            {"id": "1", "name": "+1 555-***-**01", "email": None},
            {"id": "2", "name": "Grain Recorder", "email": None},
            {"id": "3", "name": "Olivia Kim", "email": "okim@example.com"},
            {"id": "4", "name": "Olivia Kim", "email": None},
            {"id": "5", "name": None, "email": None},
        ])
        m, _ = to_meeting(settings(), node, participants_of(node))
        assert m.source_row_count == (m.bot_participant_count
                                      + m.dial_in_participant_count
                                      + m.duplicate_row_count
                                      + m.unmapped_row_count
                                      + m.participant_count)
        assert (m.bot_participant_count, m.dial_in_participant_count,
                m.participant_count) == (1, 1, 1)


def test_the_new_api_fields_leave_the_graph_record_identical():
    """API 2026-10-01 adds `sensitivity`, `sensitivity_source` and (by include)
    `sensitivity_matches`. None of them reaches the mirror, so the version digest and
    every stored field are what they were under 2025-10-31."""
    newer = dict(RECORDING, sensitivity="sensitive", sensitivity_source="semantic",
                 sensitivity_matches=[{"rule_name": "Material Financials",
                                       "rule_kind": "semantic"}])
    old, _ = to_meeting(settings(), RECORDING, participants_of(RECORDING))
    new, _ = to_meeting(settings(), newer, participants_of(newer))
    assert new.model_dump() == old.model_dump()
