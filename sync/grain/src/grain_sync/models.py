"""The normalized records that leave this sync.

This is the complete set of fields the context graph ever receives from Grain.

Keep it narrow, and here that is not a style preference — it is the one thing
standing between a context graph and a transcript store. Grain owns transcripts
Mycelium holds that the meeting happened, when, who was in
it and where to watch it, and points at Grain for what was said.

Deliberately absent, and each for its own reason:

* **the transcript, `ai_summary`, `ai_action_items`, `highlights`** — all four
  are now *read*, and none of them is stored here. They ride `Envelope.content`
  to the lane and stop there. The distinction is the point and it is easy to
  lose: `Meeting` is what the graph keeps forever; `content` is what a queue
  holds for seven days and a consumer reads once;
* **`private_notes`** — still not asked for. It is somebody's private notes, and
  the workspace token cannot read them anyway;
* **which project the meeting was about** — no source states it.

So the rule this file enforces did not weaken, it got narrower and sharper:
**nothing below carries a word of the conversation**, and a reviewer checks that
by reading `Meeting` alone. Adding a summary field here would be the regression,
and `tests/test_mapping.py` fails if anybody does.
"""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field


class Participant(BaseModel):
    """One attendee as Grain reported them, before any keying decision.

    Carried as an intermediate rather than mapped straight to `Account` because
    the keying decision needs the whole record: an address makes an account, and
    its absence makes a **name on the meeting** and nothing more. Which one it is
    is decided in `ingest.to_meeting` and nowhere else.
    """

    # Grain's own id for this participant. A UUID, and **assumed
    # recording-scoped** until measured otherwise: it is what the transcript's
    # `participant_id` refers to, and nothing in Grain's documentation says it is
    # stable across recordings. The run counts ids that appear in more than one
    # recording precisely so the assumption stops being an assumption — see
    participant_id: str | None = None
    name: str
    email: str | None = None
    # `internal` / `external` / `unknown`, as Grain computed it from the address
    # against the workspace domain. `unknown` and a null email arrive together,
    # which is the whole of the identity problem in this lane: measured on a
    # sample of three consecutive meetings, 3 of 11 participants had no address,
    # and one of the three was a colleague with a workspace seat.
    scope: str = "unknown"
    # Whether Grain observed them in the room, as opposed to on the invitation.
    # Both are kept: "who was invited and did not come" is a real question, and
    # it is free here.
    confirmed_attendee: bool = True


class Meeting(BaseModel):
    """One recording, without a word of what was said in it.

    Keyed on Grain's recording id, which survives a title edit, a
    re-transcription and a move between teams. Not on the share URL: that
    carries a per-share token which changes when the recording is re-shared, and
    the README already records what losing `recording_url` cost once.
    """

    uid: str
    recording_id: str
    workspace: str

    # `name` so that every generic query reading `name` finds something human.
    # A meeting title is a label rather than prose — "Quarterly planning
    # review", "ABC" — and it is what a person recognises the recording by.
    name: str
    started_at: datetime | None = None
    ended_at: datetime | None = None
    duration_ms: int | None = None

    # `zoom`, `teams`, `meet`, `local_capture`, `upload`, … Named `capture_source`
    # and mapped to `captureSource`, never `source`: the writer stamps `source`
    # from the lane, so a field called `source` here would be silently
    # overwritten by `grain` and the distinction between a Zoom call and a
    # desktop capture — which is exactly the distinction §4.5 says drives the
    # identity problem — would be gone.
    capture_source: str | None = None
    media_type: str | None = None
    # `public` / `workspace` / `restricted`. Kept because it is the source's own
    # statement about who may see this, and this graph's read model is wider than
    # `restricted`.
    share_state: str | None = None
    url: str | None = None

    # `internal` if every participant was inside the workspace domain, `external`
    # if anybody was outside it. The cheapest true signal of whether a client was
    # in the room — and **computed**, because the public API returns it only as a
    # listing filter, not as a field. `ingest.to_meeting` folds the participants'
    # own scopes the way Grain does.
    participant_scope: str | None = None

    # The calendar invitation behind the recording, where Grain matched one.
    # Globally unique by RFC 5545 and stable across edits to the invite —
    # which makes it the only field here that could ever join a meeting to
    # something that knows what the meeting was *for*. Nothing reads it yet.
    ical_uid: str | None = None

    tags: list[str] = Field(default_factory=list)
    team_names: list[str] = Field(default_factory=list)
    meeting_type: str | None = None

    # Everyone who was in the room **and had an address**, as account uids. The
    # rest are names below, not nodes.
    attendee_uids: list[str] = Field(default_factory=list)
    # On the invitation, not observed in the room. Kept because "who was invited
    # and did not come" is a real question and it is free here.
    invited_uids: list[str] = Field(default_factory=list)
    # Whoever captured the recording, as account uids. A different claim from
    # attendance and written as a different relation (`AUTHORED_BY`): somebody
    # can upload a recording of a meeting they were not in. Always
    # address-keyed, because a recorder is always a workspace user — which makes
    # this the only identified human in an audio file whose every speaker is
    # `Speaker 1`.
    recorder_uids: list[str] = Field(default_factory=list)
    # Participants Grain gave no address for, as the display names it reported.
    # Names rather than nodes, because no identifier the REST API offers
    # identifies them: the participant id is per-recording, and the person layer
    # that would is behind an interface this job cannot authenticate to. So the
    # mirror records that a label was in the room, which is all it can honestly
    # assert. A person resolves them afterwards, and the answer lands on the
    # `ATTENDED_BY` edge as `resolvedLabels` rather than in this list — so this
    # stays the source's own statement and the open queue is computed from the
    # difference.
    #
    # A list *and* a count: the list is what a person resolves from, the count is
    # what makes "meetings where we do not know who was in the room" a property
    # filter rather than a traversal.
    unresolved_participants: list[str] = Field(default_factory=list)
    unresolved_participant_count: int = 0
    # Humans Grain listed, bots excluded. The two counts together are the whole
    # of what the source reported, so nothing is dropped without saying so.
    participant_count: int = 0
    # Rows that were software: Grain's own recorder, and every rival notetaker
    # somebody invited. Skipped rather than mirrored — a bot did not attend the
    # meeting, it recorded it.
    bot_participant_count: int = 0
    # Rows that were a phone number rather than a name: `+1 555-***-**01`. Stable
    # enough to key and useless as an identity, because the digits that would
    # identify the caller are the ones Grain masks. Counted so a meeting still
    # says somebody was in the room unaccounted for.
    dial_in_participant_count: int = 0
    # Rows that named somebody already counted: an addressless row folding into
    # its addressed twin (Grain's invitation row and its in-call row for one
    # person), the same address listed twice, or the same label listed twice
    # because somebody rejoined.
    duplicate_row_count: int = 0
    # Rows carrying neither a name nor an address. Nothing can be said about them
    # at all, so they are dropped — and counted, because a dropped row that
    # nothing counts is indistinguishable from a bug.
    unmapped_row_count: int = 0
    # How many participant rows Grain actually returned. With the three counts
    # above this reconciles exactly, for every meeting:
    #
    #     source_row_count == bot + dial_in + duplicate + unmapped + participant_count
    #
    # which is the invariant that keeps "we lost a row" and "Grain listed one
    # person twice" from looking the same. An earlier version counted only the
    # twin merge and hundreds of meetings failed to add up.
    source_row_count: int = 0

    # Projects this recording's tags name, written as `DISCUSSED`. A tag is a
    # person's statement made *in the source* — the same kind of fact as an issue
    # key in a commit message — so it is an edge rather than a proposal. What it
    # is not is an inference: nothing here reads the title, the participants or
    # the transcript to guess a project. `grain-keeper` does that, and what it
    # produces is a Seed.
    project_uids: list[str] = Field(default_factory=list)
    # Tags that named no project the graph holds. Kept for the reason `:Commit`
    # keeps `citedKeys`: it is a fact about the recording whether or not the
    # other end exists, and the difference between the two lists is the
    # unresolved tail without anything having to compute it.
    unresolved_tags: list[str] = Field(default_factory=list)

    # The version, and the whole of the reconciler. A digest of exactly the
    # fields above, because Grain states no `updated_at` for a recording while
    # titles, tags and participant resolution all change after the fact. Same
    # answer `sync/jira` reached for a project with no timestamp.
    version: str | None = None


class Account(BaseModel):
    """A participant as Grain knows them, which is not a person.

    `:Account` for the same reason a Jira user and a GitHub login are: an actor
    as one source knows it, waiting for somebody to link it to a human. One type,
    one linking tool (`link_identity`), one queue of unresolved actors
    (`absence("accounts-without-identity")`), however many sources arrive.

    This sync writes one kind: `accountType: "grain"`, keyed on the address.
    A colleague who attends forty meetings is one node with forty attendances.
    **One human may still hold several**, because Grain reports whatever the
    calendar carried — the same person arrives as `jane.doe@gmail.com` from a
    personal invite and `jane@client.example` from a work one, both in the
    same recording. That is a `SAME_AS` away from correct, exactly as it is for
    the git author addresses `sync/github` found, several per human.

    A participant with **no** address gets no node from this sync at all. An
    earlier version minted one per recording and produced hundreds of nodes for one
    colleague; measurements killed it. Those participants
    are resolved by a person instead — to an account that already exists, on the
    evidence of who else was in the room and what the graph already knows about
    them.
    """

    uid: str
    workspace: str
    key: str
    name: str
    email: str | None = None
    # `internal` / `external` / `unknown`, from the last recording that mentioned
    # them. Grain derives it from the address against the workspace domain, so it
    # is stable in practice and is the one hint a person resolving identities gets
    # for free.
    scope: str = "unknown"
    # `grain` from this sync, and the only type this lane writes. Every account
    # here is keyed on an address, so `accountType` alone tells a reader what the
    # key is — which is why the recording-scoped variant had to go rather than
    # become a second type.
    account_type: str = "grain"
    active: bool = True
