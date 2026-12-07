"""readers/orc's records (`orc-ingested`) as OSNOVA events: trials on OpsWay's AI key
and, further down this module, org API tokens close to expiry, ORC's own expiring certificates,
domains and keys, and task rooms that answered (asking the person who opened the room).

The reader publishes, on every run, each organization with a trial on OpsWay's AI key (or OpsWay's
key in use with no trial), as ORC's AI usage report gave it. What is news is decided here, from
ORC's own figures (never a recomputed day count):

  trial.ending     `trial_end.days_left` is 7 or 1: the trial ends in a week, or tomorrow
  trial.last_day   `days_left` is 0: today is its last day
  trial.over       `flags.trial_over`: the last day passed or the budget is used up; ORC now
                   refuses the turns OpsWay's key would pay for in this organization
  trial.budget     OpsWay's spend reached 80 % of the cap (`used_usd >= 0.8 * cap_usd`), and the
                   trial is not over yet (ORC's own 80 % notice goes to the client's room, not here)
  opsway_key.without_trial
                   `flags.opsway_key_without_trial`: OpsWay's key served requests this week and
                   no cap and no last day limit it (the Account Manager hears it that day)

None of the first four is sent once the trial is over, bar `trial.over` itself.

**Ids name the fact, so a poll that finds nothing new sends ids Mind has seen**, and Mind ignores
an id it has seen (mind/docs/reference.md). The hourly reader is stateless because of it:

  - a threshold (7, 1, 0 days left) is named by the trial's last day and the threshold: it can be
    true on one day only;
  - `trial.over` and `trial.budget` are named by the trial's terms (its last day and cap, its
    cap): Mind takes each once per terms, whenever it turned true (every later run re-sends an id
    it has seen), and a changed date or cap is a new event;
  - `opsway_key.without_trial` has no end of its own, so it is Mind's lasting state: reported
    once a day while it holds (named by the reader's day, in Poland), each report a new id of
    one episode, which Mind presents again and habituates to.

**Each kind has an episode of its own**, so "ends tomorrow" is a new memory at full push and not a
re-presentation of "ends in 7 days". The organization is the ref all of them share, as
sync/orc minted it: `orc:<instance>:org:<uuid>`, with its tenant `orc:<instance>:tenant:<uuid>`.

Every report event is dated when the reader read the report: an alert that a late run finds is
still news to whoever has to act on it. (A task room's event is dated when its turn ended.)
"""

from __future__ import annotations

from datetime import date, datetime

from .email import person_uid

SOURCE = "orc"
TITLE_MAX = 300
LABEL_MAX = 200
EPISODE_MAX = 200
# `trial_end.days_left` values that are news, and how each reads.
THRESHOLDS = {7: "ends in 7 days", 1: "ends tomorrow", 0: "last day"}
BUDGET_SHARE = 0.8
KEY = "OpsWay's AI key"


def _day(iso: str | None) -> str:
    """`2026-11-25` as "Wed 25 Nov 2026"; anything else as it came."""
    try:
        d = date.fromisoformat(iso or "")
    except ValueError:
        return iso or "?"
    return f"{d:%a} {d.day} {d:%b %Y}"


def _usd(value: float | None) -> str:
    return "?" if value is None else f"${value:,.2f}"


def _cap_key(cap: float | None) -> str:
    return "no-cap" if cap is None else f"{cap:.2f}"


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _refs(r: dict) -> list[dict]:
    refs = [{"uid": r["org_uid"], **({"label": _clip(r["organization"], LABEL_MAX)}
                                     if r.get("organization") else {})}]
    if r.get("tenant_uid"):
        refs.append({"uid": r["tenant_uid"],
                     **({"label": _clip(r["tenant"], LABEL_MAX)} if r.get("tenant") else {})})
    return refs


def _who_keeps_working(r: dict) -> str:
    own = r.get("own_keys") or {}
    personal = own.get("members_with_personal_key")
    if own.get("org_key"):
        return "The organization has an AI key of its own, so its turns keep working."
    if personal:
        return (f"The organization has no AI key of its own; {personal} of its members have a "
                "personal key, and only their turns keep working.")
    if personal == 0:
        return "The organization has no AI key of its own and no member has one: its AI work stops."
    return "The organization has no AI key of its own."


def summary(r: dict, meaning: str) -> str:
    end, cap, key = r["trial_end"], r["trial_cap"], r["opsway_key"]
    org = r.get("organization") or r["org_id"]
    lines = [f"Organization: {org}" + (f" (tenant {r['tenant']})" if r.get("tenant") else "")]
    if end.get("ends_on"):
        left = end.get("days_left")
        when = ("" if left is None else
                f", {left} days left" if left > 1 else ", ends tomorrow" if left == 1 else
                ", today is its last day" if left == 0 else ", passed")
        lines.append(f"Trial on {KEY}: last day {_day(end['ends_on'])} (in Poland){when}")
    else:
        lines.append(f"Trial on {KEY}: no last day")
    if cap.get("cap_usd") is not None:
        lines.append(f"Budget: {_usd(cap['used_usd'])} of {_usd(cap['cap_usd'])} used, "
                     f"{_usd(cap.get('remaining_usd'))} left")
    else:
        lines.append(f"Budget: no cap ({_usd(cap['used_usd'])} spent on {KEY} so far)")
    use = (f"{KEY} in the last {r.get('window_days') or 7} days: "
           f"{key.get('requests_in_window', 0)} requests")
    if key.get("failed_in_window"):
        use += f", {key['failed_in_window']} refused"
    if key.get("last_used_at"):
        use += f"; last served {key['last_used_at'][:16].replace('T', ' ')} UTC"
    lines.append(use)
    lines += ["", meaning]
    return "\n".join(lines)


def _event(r: dict, eid: str, kind: str, title: str, meaning: str, episode: str) -> dict:
    return {
        "id": eid,
        "t": r["observed_at"],
        "source": SOURCE,
        "type": kind,
        "title": _clip(title, TITLE_MAX),
        "summary": summary(r, meaning),
        "refs": _refs(r),
        "episode": episode[:EPISODE_MAX],
    }


def to_events(r: dict) -> list[dict]:
    """The events one record makes: none, or several."""
    end, cap, flags = r["trial_end"], r["trial_cap"], r["flags"]
    org = r.get("organization") or r["org_id"]
    base = f"orc:trial:{r['org_id']}"
    ends_on, left = end.get("ends_on"), end.get("days_left")
    cap_usd, used = cap.get("cap_usd"), cap.get("used_usd") or 0.0
    refuses = f"ORC refuses the turns {KEY} would pay for in this organization. "
    who = _who_keeps_working(r)
    events: list[dict] = []

    if flags.get("trial_over"):
        why = []
        if end.get("ended") and ends_on:
            why.append(f"its last day, {_day(ends_on)}, has passed")
        if cap.get("reached"):
            why.append(f"its budget of {_usd(cap_usd)} is used up")
        reason = " and ".join(why) or "ORC reports it over"
        episode = f"{base}:over:{ends_on or 'no-end'}:{_cap_key(cap_usd)}"
        events.append(_event(
            r, episode, "trial.over", f"{org}: the trial on {KEY} is over ({reason})",
            f"The trial is over: {reason}. Now {refuses}{who}",
            episode,
        ))
        return events

    if ends_on and left in THRESHOLDS:
        episode = f"{base}:ends:{ends_on}:in:{left}"
        if left == 0:
            title = f"{org}: today is the last day of the trial on {KEY}"
        elif left == 1:
            title = f"{org}: the trial on {KEY} ends tomorrow ({_day(ends_on)} is its last day)"
        else:
            title = f"{org}: the trial on {KEY} ends in 7 days (last day {_day(ends_on)})"
        events.append(_event(r, episode, "trial.last_day" if left == 0 else "trial.ending",
                             title, f"Once it is over, {refuses}{who}", episode))

    # In cents, as ORC's figures are money: 0.8 × 0.30 is 0.24, not 0.24000000000000002.
    if cap_usd and round(used, 2) >= round(BUDGET_SHARE * cap_usd, 2):
        episode = f"{base}:budget:{_cap_key(cap_usd)}:80"
        events.append(_event(
            r, episode, "trial.budget",
            f"{org}: {int(round(100 * used / cap_usd, 6))}% of the trial budget on {KEY} used "
            f"({_usd(used)} of {_usd(cap_usd)})",
            f"ORC posts its own 80 % notice in the client's room. Once the budget is used up, "
            f"{refuses}{who}",
            episode,
        ))

    if flags.get("opsway_key_without_trial"):
        episode = f"{base}:without-trial"
        events.append(_event(
            r, f"{episode}:{r['day']}", "opsway_key.without_trial",
            f"{org}: {KEY} in use with no trial limiting it",
            f"{KEY} served this organization's requests, and no cap and no last day limit what "
            "it costs.",
            episode,
        ))
    return events


# --- Org API tokens close to expiry --------------------------------------------
#
# readers/orc publishes every row of ORC's token-expiry report (`kind: "org_token"`) on every
# run. An org token (`orc_`) is an environment's addon token: once it expires, ORC refuses the
# addon. News, from ORC's own figures (`days_left` and `expired` are ORC's database's, against its
# `now()`, and never recomputed here):
#
#   org_token.expiring  the smallest of `TOKEN_THRESHOLDS` that `days_left` has reached: 7 (it
#                       expires in under 8 days; whole days, rounded down) or 1 (under 2 days,
#                       `days_left` 1 or 0)
#   org_token.expired   `expired`: ORC refuses it now
#
# "Reached", not "equal to": a run that misses the day a token crosses 7 still sends the 7-day
# alert the next day, and a token first seen at `days_left` 0 gets the 1-day alert and never the
# 7-day one. **The id names the token, its expiry and the threshold**
# (`orc:org-token:<token_id>:expires:<expires_at>:in:7`, `…:in:1`, `…:expired`), so every hourly
# run re-sends ids Mind has seen until the next threshold, and Mind ignores them: each token and
# threshold reaches Mind once, with no state here. A token whose expiry is moved is a new fact,
# with new ids. Each id is its own episode, as with trials: "expires tomorrow" is a new memory,
# not a re-presentation of "expires in a week".
#
# `newer_token`: a later token on the same environment outlives this one, so the environment has
# probably been rotated already. What becomes of those alerts is the setting
# `ORC_SUPERSEDED_TOKENS`: `SUPERSEDED_LOW` sends them with `SUPERSEDED_IMPORTANCE` (Mind scores
# the others itself), `SUPERSEDED_DROP` does not send them.

TOKEN_KIND = "org_token"
# `days_left` thresholds, ascending: a token's alert is for the smallest it has reached.
TOKEN_THRESHOLDS = (1, 7)
TOKEN_EXPIRED = "expired"
TOKEN_EXPIRING_TYPE = "org_token.expiring"
TOKEN_EXPIRED_TYPE = "org_token.expired"
TOKEN_ID_PREFIX = "orc:org-token"
SUPERSEDED_LOW = "low"
SUPERSEDED_DROP = "drop"
SUPERSEDED_CHOICES = (SUPERSEDED_LOW, SUPERSEDED_DROP)
# Mind's importance runs 0-10 (its own "source resumed" notice is 3); low enough that a token
# already rotated does not compete with one that is not.
SUPERSEDED_IMPORTANCE = 2
# `days_left` 0: ORC's "within 24 hours"; 1: "in 1 day" (ORC's DM to personal-token owners says
# it the same way, whole days rounded down).
WITHIN_A_DAY = 0
SUPERSEDED_NOTE = "a newer token outlives it"


def _instant(iso: str | None) -> str:
    """`2026-11-26T14:00:00.000Z` as "Thu 26 Nov 2026 14:00 UTC"; anything else as it came."""
    try:
        t = datetime.fromisoformat((iso or "").replace("Z", "+00:00"))
    except ValueError:
        return iso or "?"
    return f"{t:%a} {t.day} {t:%b %Y %H:%M} UTC"


def _left(days: int) -> str:
    if days <= WITHIN_A_DAY:
        return "within 24 hours"
    return f"in {days} day" + ("" if days == 1 else "s")


def token_threshold(r: dict) -> int | str | None:
    """The alert a token record has reached: `TOKEN_EXPIRED`, a threshold in days, or None."""
    if r.get("expired"):
        return TOKEN_EXPIRED
    left = r.get("days_left")
    if left is None:
        return None
    return next((t for t in TOKEN_THRESHOLDS if left <= t), None)


def _token_refs(r: dict) -> list[dict]:
    refs = _refs(r)
    env = r.get("environment")
    if env and env.get("uid"):
        label = env.get("name") or env.get("url")
        refs.append({"uid": env["uid"], **({"label": _clip(label, LABEL_MAX)} if label else {})})
    return refs


def _environment(r: dict) -> str:
    env = r.get("environment") or {}
    return env.get("name") or env.get("url") or "no environment"


def token_summary(r: dict, meaning: str) -> str:
    org = r.get("organization") or r["org_id"]
    env = r.get("environment")
    lines = [f"Organization: {org}" + (f" (tenant {r['tenant']})" if r.get("tenant") else "")]
    if env:
        where = " — ".join(x for x in (env.get("name"), env.get("url")) if x)
        lines.append(f"Environment: {where or env.get('id')}")
    else:
        lines.append("Environment: none recorded for this token")
    name, label = r.get("token_name"), r.get("token_label")
    lines.append(f"ORC org token: {name or r['token_id']}" + (f" ({label})" if label else ""))
    if r.get("expired"):
        lines.append(f"Expired: {_instant(r['expires_at'])}")
    else:
        lines.append(f"Expires: {_instant(r['expires_at'])}, {_left(r['days_left'])} "
                     "(ORC's count)")
    lines.append(f"Last used: {_instant(r['last_used'])}" if r.get("last_used")
                 else "Last used: never")
    if r.get("newer_token"):
        lines.append("A later token on this environment outlives this one, so it has probably "
                     "been rotated already. If this token was used recently, the addon may still "
                     "be on it.")
    lines += ["", meaning]
    return "\n".join(lines)


def token_events(r: dict, superseded: str = SUPERSEDED_LOW) -> list[dict]:
    """The event one org-token record makes: none, or one."""
    if superseded not in SUPERSEDED_CHOICES:
        raise ValueError(f"superseded must be one of {SUPERSEDED_CHOICES}, not {superseded!r}")
    reached = token_threshold(r)
    if reached is None or (r.get("newer_token") and superseded == SUPERSEDED_DROP):
        return []
    org = r.get("organization") or r["org_id"]
    env = _environment(r)
    when = _instant(r["expires_at"])
    base = f"{TOKEN_ID_PREFIX}:{r['token_id']}:expires:{r['expires_at']}"
    fix = ("Mint a new org token for the environment in ORC and set it in the environment's "
           "addon.")
    if reached == TOKEN_EXPIRED:
        eid, kind = f"{base}:{TOKEN_EXPIRED}", TOKEN_EXPIRED_TYPE
        title = f"{org}: the ORC org token for {env} has expired ({when})"
        meaning = ("ORC now refuses the environment's addon if it still signs in with this "
                   f"token. {fix}")
    else:
        eid, kind = f"{base}:in:{reached}", TOKEN_EXPIRING_TYPE
        title = f"{org}: the ORC org token for {env} expires {_left(r['days_left'])} ({when})"
        meaning = ("Once it expires, ORC refuses the environment's addon, which signs in with "
                   f"this token. {fix}")
    if r.get("newer_token"):
        title += f" ({SUPERSEDED_NOTE})"
    event = {
        "id": eid,
        "t": r["observed_at"],
        "source": SOURCE,
        "type": kind,
        "title": _clip(title, TITLE_MAX),
        "summary": token_summary(r, meaning),
        "refs": _token_refs(r),
        "episode": eid[:EPISODE_MAX],
    }
    if r.get("newer_token"):
        event["importance"] = SUPERSEDED_IMPORTANCE
    return [event]


# --- ORC's own expiring certificates, domains and keys ------------------------
#
# readers/orc publishes every item of ORC's expiry register (`kind: "orc_expiry"`) on every run.
# ORC decides each item's `status` against its own `warn_days` and its own day (UTC); nothing is
# recomputed here. News:
#
#   orc_expiry.due      `status` "due": the smallest of `EXPIRY_THRESHOLDS` that `days_left` has
#                       reached, else ORC's `warn_days` (the item just came inside the window).
#                       So an item is raised when it comes due, again a week out, and again the
#                       day before, whichever runs see it.
#   orc_expiry.expired  `status` "expired": its last valid day has passed.
#   orc_expiry.unknown  `status` "unknown": it expires, but ORC's register has no date for it.
#                       No end of its own, so Mind's lasting state: reported once a week (named by
#                       the ISO week of ORC's `today`), one episode, until the date is recorded.
#
# Statuses `ok`, `auto` and `never` make no event.
#
# **The id names the fact**: `orc:expiry:<item>:expires:<expires_on>:in:<threshold>`,
# `…:expired`, and `orc:expiry:<item>:unknown:<ISO week>`. A renewed item has a new `expires_on`,
# so its next warnings are new ids. Each dated id is its own episode.
#
# **The ref is ORC's platform record**, `osnova:<OSNOVA instance>:platform:<instance>`
# (`platform_uid`, readers/orc's OSNOVA_INSTANCE), the uid ORC's uptime alerts are filed under,
# so the agent that looks after ORC is the one woken. These items belong to no organization.

EXPIRY_KIND = "orc_expiry"
EXPIRY_ID_PREFIX = "orc:expiry"
# `days_left` thresholds below ORC's `warn_days`, ascending: an item's alert is for the smallest
# it has reached.
EXPIRY_THRESHOLDS = (1, 7)
EXPIRY_DUE = "due"
EXPIRY_EXPIRED = "expired"
EXPIRY_UNKNOWN = "unknown"
EXPIRY_DUE_TYPE = "orc_expiry.due"
EXPIRY_EXPIRED_TYPE = "orc_expiry.expired"
EXPIRY_UNKNOWN_TYPE = "orc_expiry.unknown"
PLATFORM_LABEL = "ORC"


def expiry_threshold(r: dict) -> int | None:
    """The `days_left` threshold a due item has reached; None unless ORC says it is due."""
    if r.get("status") != EXPIRY_DUE or r.get("days_left") is None:
        return None
    left = r["days_left"]
    return next((t for t in EXPIRY_THRESHOLDS if left <= t), int(r["warn_days"]))


def _iso_week(iso_day: str) -> str:
    year, week, _ = date.fromisoformat(iso_day).isocalendar()
    return f"{year}-W{week:02d}"


def expiry_summary(r: dict, meaning: str) -> str:
    lines = [f"ORC {r.get('item_kind') or 'item'}: {r['name']}"]
    if r.get("where"):
        lines.append(f"Where: {r['where']}")
    if r.get("expires_on"):
        left = r.get("days_left")
        when = ("" if left is None else
                f", {left} days left" if left > 1 else ", 1 day left" if left == 1 else
                ", last valid day today" if left == 0 else ", passed")
        lines.append(f"Last valid day: {_day(r['expires_on'])} (UTC){when}")
    if r.get("note"):
        lines.append(f"Note: {r['note']}")
    lines.append(f"Renewal: {r['renewal']}")
    lines.append(f"Renewed by: {r['renewed_by']}")
    lines.append(f"Recorded in ORC's register as of {_day(r['verified_on'])}.")
    lines += ["", meaning]
    return "\n".join(lines)


def expiry_events(r: dict) -> list[dict]:
    """The event one register item makes: none, or one."""
    status, name, item = r.get("status"), r["name"], r["item_id"]
    record = ("Once it is renewed, record the new date in ORC's expiry register "
              "so the warnings stop.")
    if status == EXPIRY_EXPIRED:
        eid = f"{EXPIRY_ID_PREFIX}:{item}:expires:{r['expires_on']}:{EXPIRY_EXPIRED}"
        kind, episode = EXPIRY_EXPIRED_TYPE, eid
        title = f"ORC: {name} expired ({_day(r['expires_on'])} was its last valid day)"
        meaning = f"It has expired. {record}"
    elif (reached := expiry_threshold(r)) is not None:
        eid = f"{EXPIRY_ID_PREFIX}:{item}:expires:{r['expires_on']}:in:{reached}"
        kind, episode = EXPIRY_DUE_TYPE, eid
        left = r["days_left"]
        title = (f"ORC: {name} expires "
                 + ("today" if left == 0 else "tomorrow" if left == 1 else f"in {left} days")
                 + f" (last valid day {_day(r['expires_on'])})")
        meaning = f"It is inside ORC's {r['warn_days']}-day warning window. {record}"
    elif status == EXPIRY_UNKNOWN:
        episode = f"{EXPIRY_ID_PREFIX}:{item}:{EXPIRY_UNKNOWN}"
        eid = f"{episode}:{_iso_week(r['today'])}"
        kind = EXPIRY_UNKNOWN_TYPE
        title = f"ORC: {name} expires on a date nobody recorded"
        meaning = ("It will expire, and ORC cannot warn before it does: find its expiry and write "
                   "it into ORC's expiry register. Reported weekly until then.")
    else:
        return []
    return [{
        "id": eid,
        "t": r["observed_at"],
        "source": SOURCE,
        "type": kind,
        "title": _clip(title, TITLE_MAX),
        "summary": expiry_summary(r, meaning),
        "refs": [{"uid": r["platform_uid"], "label": PLATFORM_LABEL}],
        "episode": episode[:EPISODE_MAX],
    }]


# --- A task room answered: ask the person who opened it ---------------------------------
#
# readers/orc's `orc-task-reader` publishes every row of ORC's task events feed (ADR-126 in
# opsway/odoo-agent-gateway) as `kind: "task_event"`: one task room's `turn.ended`, with the room,
# its environment, its creator and the OAuth client it was opened through. Every row, unfiltered;
# who is asked is decided here (the feature's spec, D4):
#
#   - the creator's address is on one of the organization's domains (`ORG_DOMAINS`). The room's
#     ORC organization plays no part: an OpsWay engineer's room in a client's organization
#     reaches OpsWay's Mind, a client employee's room in an OpsWay organization does not;
#   - the room was opened through OSNOVA (`origin.client_name` in `ORC_TASK_CLIENTS`): a room
#     made in ORC's own UI or from a person's own Claude Code has its person watching already.
#     A client picks its own name, so this is a convenience, not a boundary. OSNOVA's one client
#     serves a held agent's run and Bob in a person's chat alike, so a room opened from Bob's chat
#     asks too (an open question in the spec);
#   - a row with no creator asks nobody.
#
# **The creator is matched by address**, `email:<instance>:<address>`, as every person in Mind
# today; the row's `directory_id` is carried in the summary only (an open question: Mind's people
# uids are not keyed by it). The creator is `mentioned`, so OSNOVA's direct-ask rule wakes the
# agent of theirs whose records hold the room's environment. No `by`: the room's agent made the
# change, not the creator, and Mind never asks a person about their own change.
#
# **The id names the turn**, `orc:task:turn:<turn_id>` (a UUID), so a page published twice adds
# nothing (Mind ignores an id it has seen). Every outcome asks, `wakeup` turns that ended
# `completed` included (another open question): the event says which it was. The event carries no
# free text from the room; the woken turn reads it itself with `orc_read_messages`, as its holder.

TASK_EVENT_KIND = "task_event"
TASK_REPLIED_TYPE = "task.replied"
TASK_ID_PREFIX = "orc:task"
TASK_COMPLETED = "completed"
# OSNOVA core's OAuth client name (its `CLIENT_NAME`): the rooms opened through OSNOVA.
TASK_CLIENTS_DEFAULT = "Bob — personal business assistant"
TASK_IMPORTANCE_DEFAULT = 5
# Why a task record asks nobody (the push's logged outcome).
TASK_NO_CREATOR = "no creator"
TASK_OUTSIDE = "creator outside the organization"
TASK_OTHER_CLIENT = "not opened through OSNOVA"
TRIGGERS = {"message": "a message", "wakeup": "a wake-up", "background": "background work"}


def task_skip(r: dict, domains: tuple[str, ...], clients: tuple[str, ...]) -> str | None:
    """Why a task record asks nobody, or None when it asks its creator."""
    address = ((r.get("creator") or {}).get("email") or "").strip().lower()
    if not address:
        return TASK_NO_CREATOR
    if address.rpartition("@")[2] not in domains:
        return TASK_OUTSIDE
    if ((r.get("origin") or {}).get("client_name") or "") not in clients:
        return TASK_OTHER_CLIENT
    return None


def task_event_id(r: dict) -> str:
    """`orc:task:turn:<turn_id>`; a row whose turn ORC did not record is named by its event:
    `orc:task:<instance>:event:<id>` (ORC's event ids are its own, so the instance is in it)."""
    if r.get("turn_id"):
        return f"{TASK_ID_PREFIX}:turn:{r['turn_id']}"
    return f"{TASK_ID_PREFIX}:{r['instance']}:event:{r['event_id']}"


def _task_where(r: dict) -> str:
    env = r.get("environment") or {}
    key = (r.get("room") or {}).get("jira_issue_key")
    return ", ".join(x for x in (env.get("name") or "An ORC room without an environment", key) if x)


def task_title(r: dict) -> str:
    outcome = r.get("outcome")
    title = f"{_task_where(r)}: ORC's agent replied"
    if outcome != TASK_COMPLETED:
        title += f" ({outcome or 'outcome unknown'})"
    return _clip(title, TITLE_MAX)


def task_summary(r: dict) -> str:
    room, env = r["room"], r.get("environment")
    creator, origin = r.get("creator") or {}, r.get("origin") or {}
    outcome, trigger = r.get("outcome"), r.get("trigger")
    lines = []
    if env:
        org = env.get("organization")
        lines.append(f"Environment: {env.get('name') or env['id']}"
                     + (f" (ORC organization {org})" if org else ""))
    else:
        lines.append("Environment: none recorded for this room")
    if room.get("jira_issue_key"):
        lines.append(f"Jira issue: {room['jira_issue_key']}")
    lines.append(f"Turn: started by {TRIGGERS.get(trigger, trigger or 'an unrecorded trigger')}, "
                 f"ended {outcome or 'with no outcome recorded'}")
    who = creator.get("email") or "?"
    if creator.get("directory_id"):
        who += f" (directory id {creator['directory_id']})"
    lines.append(f"Room opened by {who} through {origin.get('client_name') or '?'}")
    lines.append(f"Ended at {_instant(r.get('created_at'))}")
    lines.append("")
    if outcome == TASK_COMPLETED:
        lines.append("ORC's agent in the room finished its turn and its reply is in the room.")
    else:
        lines.append("ORC's agent in the room stopped without completing its turn: there may be "
                     "no reply, only what went wrong.")
    lines.append(f"Read it with orc_read_messages on room {room['id']}, then answer with "
                 "orc_send_message or archive the room.")
    return "\n".join(lines)


def _task_refs(r: dict, jira_site: str) -> list[dict]:
    room, env = r["room"], r.get("environment")
    where = (env or {}).get("name")
    refs = [{"uid": room["uid"],
             "label": _clip("ORC task room" + (f" on {where}" if where else ""), LABEL_MAX)}]
    if env:
        refs.append({"uid": env["uid"], **({"label": _clip(where, LABEL_MAX)} if where else {})})
        if env.get("org_uid"):
            org = env.get("organization")
            refs.append({"uid": env["org_uid"],
                         **({"label": _clip(org, LABEL_MAX)} if org else {})})
    if room.get("jira_issue_key") and jira_site:
        # jira-sync's uid. No label: a bare key would overwrite the issue's name in Mind.
        refs.append({"uid": f"jira:{jira_site}:issue:{room['jira_issue_key']}"})
    return refs


def task_events(r: dict, instance: str, jira_site: str, domains: tuple[str, ...],
                clients: tuple[str, ...],
                importance: int = TASK_IMPORTANCE_DEFAULT) -> tuple[list[dict], str | None]:
    """The event one task record makes, asking the room's creator; or none, and why."""
    why = task_skip(r, domains, clients)
    if why:
        return [], why
    address = r["creator"]["email"].strip().lower()
    return [{
        "id": task_event_id(r),
        "t": r["created_at"],
        "source": SOURCE,
        "type": TASK_REPLIED_TYPE,
        "title": task_title(r),
        "summary": task_summary(r),
        "people": [{"email": address, "part": "mentioned",
                    "uid": person_uid(instance, address)}],
        "refs": _task_refs(r, jira_site),
        "importance": importance,
    }], None
