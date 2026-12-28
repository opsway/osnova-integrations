# mail-reader

Emails into **OSNOVA's Mind**: each person has an address of their own, and what they send to it, or
their call recorder does, is an event in their company's Mind. A Cloudflare Worker behind
[Email Routing](https://developers.cloudflare.com/email-routing/), the only package here that isn't on
Google Cloud: it receives, and nothing runs between emails.

```
a person's BCC or forward ─┐
Plaud's AutoFlow          ─┴─► deals+ola=acme.example@in.example.com ─► Email Routing ─► mail-reader
                                                                                           │ whose address, who sent it
                                                       POST <their OSNOVA>/mind/v1/observe ◄┘
```

It keeps nothing: no email, no list of people, no cursor. There is no topic either, because the
sending server is the queue: when Mind doesn't answer, the Worker fails, Cloudflare answers that
server with a temporary error, and it sends the email again. The same email is always the same event
id, so Mind takes it once.

## The address

`<MAIL_ADDRESS's name>+<person's work email, its @ as =>@<its domain>`. It is no secret: an app can show
it by itself, and other recipients may see it.

- **Whose:** the work email in it. That person is the event's `owner`.
- **Which OSNOVA:** the one whose `emailDomains` have the email's domain, in osnova-router's
  `instances.json`, among those its `apps.json` gives `APP`. The deploy writes that list into the
  Worker; emails don't pass through the router. A company on shared addresses (gmail.com) has no
  `emailDomains` there and gets no mail.

## What it takes

| From | Taken when |
|---|---|
| The person | The email's one `From` is their address (a `+tag` doesn't matter) and its domain's DKIM signature is good |
| Their recorder | `From` is at a recorder's domain (`src/sender.ts`: `plaud.ai`) and that domain signed it |
| Anyone else | Never: dropped, and nobody is told |

Cloudflare checks the signatures, and `src/sender.ts` reads its verdict from the first
`Authentication-Results` header alone, since a sender can write more of them. So:

- A company whose mail isn't signed by its own domain (Google Workspace and Microsoft 365 until an
  admin turns DKIM on for it) has its emails dropped as `unproven_sender`.
- A mailbox's automatic forwarding keeps the client as the sender, so it is dropped. A forward by hand
  and a BCC are from the person.
- Another user of the same recorder who knows a person's address can send a recording to it. The limit
  of 30 emails a minute for each person bounds how many.

An email to an address that is nobody's, or over 10 MB, is refused with a sentence its sender reads.

## What Mind hears

`mail.received`, source `mail`: the subject, the text (an HTML body's words when there is no text), text
files in full with the shortest first, and other files by name only; 50,000 characters at most. People:
the `owner`, then `from`, `to` and `cc`, as `email:<instance>:<address>`.

The log has one line an email: the organization, the outcome and the size. Never a person, a sender or
a word of it.

## Setting it up

Settings: `settings.example/mail-reader.env`. The scripts need Node 22, `npm ci` and a signed-in
`wrangler`.

1. In the Cloudflare account that has the zone, turn Email Routing on for `MAIL_ADDRESS`'s domain (a
   subdomain has its own MX records) and turn **subaddressing** on. Without it `name+anything@` is
   refused.
2. `./deploy/40_deploy.sh --dry-run` shows the config it makes.
3. For each organization, a Mind token of its own from its OSNOVA, kept in a file:
   `./deploy/20_secret.sh <organization> <file>`. The first one makes the Worker, with nothing in it yet.
4. `./deploy/40_deploy.sh`. It deploys the Worker with its routing rule, and stops while an organization
   has no token.

**A new customer:** once it is in osnova-router's lists, steps 3 and 4 with that checkout up to date.

## Working on it

```sh
npm ci
npm run typecheck
npm test
npm run bundle
```
