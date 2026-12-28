import { describe, expect, it, vi } from "vitest";
import { MAX_TEXT, type MailEvent } from "../src/event.ts";
import { MAX_BYTES, NO_ADDRESS, receive, TOO_LARGE } from "../src/receive.ts";
import { checked, file, mail, ORGANIZATIONS } from "./mail.ts";

const NOW = Date.parse("2026-12-28T12:00:00Z");
const OLA = "deals+ola=acme.example@in.example";
const BCC = mail(
  [checked("acme.example"), "From: Ola <Ola@acme.example>", "To: Nina Client <Nina@Client.example>", "Cc: Team: jan@acme.example, eva@client.example;", "Subject: Our offer", "Message-ID: <m-1@acme.example>", "Date: Mon, 28 Dec 2026 11:59:00 +0000"],
  "Hi Nina,\r\nthe offer is 4,000 EUR.",
);

/** An email sent to `to`: what came of it, and what Mind was sent. */
async function send(raw: string, { to = OLA, status = 202, allowed = true, size = raw.length } = {}) {
  const calls: { url: string; init: RequestInit; event: MailEvent }[] = [];
  const log = vi.fn<(line: Readonly<Record<string, unknown>>) => void>();
  const asked: string[] = [];
  const mind = async (url: string, init: RequestInit) => {
    calls.push({ url, init, event: (JSON.parse(init.body as string) as { event: MailEvent }).event });
    return new Response(null, { status });
  };
  const deps = { organizations: ORGANIZATIONS, token: (o: string) => `mind_${o}`, allowed: async (p: string) => (asked.push(p), allowed), fetch: mind as typeof fetch, log, now: () => NOW };
  const answer = await receive(deps, { to, size, raw: async () => new TextEncoder().encode(raw).buffer as ArrayBuffer }).catch((e: Error) => ({ failed: e.message }));
  return { answer, calls, asked, logged: log.mock.calls.map(([line]) => line) };
}

describe("an email from the person whose address it is", () => {
  it("is one event in their own organization's Mind, under its token, and the same event when it is sent again", async () => {
    const { answer, calls, logged } = await send(BCC);
    expect(answer).toEqual({});
    expect(calls).toHaveLength(1);
    expect([calls[0]!.url, calls[0]!.init.method, calls[0]!.init.redirect, new Headers(calls[0]!.init.headers).get("authorization")]).toEqual(["https://osnova.acme.example/mind/v1/observe", "POST", "manual", "Bearer mind_acme"]);
    expect(calls[0]!.event).toEqual({
      id: expect.stringMatching(/^mail:acme:[0-9a-f]{32}$/),
      t: "2026-12-28T12:00:00.000Z",
      source: "mail",
      type: "mail.received",
      title: "Our offer",
      summary: expect.stringMatching(/^Sent: .+\nHi Nina,\nthe offer is 4,000 EUR\.$/),
      people: [
        { email: "ola@acme.example", part: "owner", uid: "email:acme:ola@acme.example" },
        { name: "Ola", email: "ola@acme.example", part: "from", uid: "email:acme:ola@acme.example" },
        { name: "Nina Client", email: "nina@client.example", part: "to", uid: "email:acme:nina@client.example" },
        { email: "jan@acme.example", part: "cc", uid: "email:acme:jan@acme.example" },
        { email: "eva@client.example", part: "cc", uid: "email:acme:eva@client.example" },
      ],
    });
    expect((await send(BCC)).calls[0]!.event.id).toBe(calls[0]!.event.id);
    expect(logged).toEqual([{ organization: "acme", outcome: "sent", size: BCC.length }]);
  });

  it("is taken from their mailbox when the address holds their sign-in's +tag, which stays the owner", async () => {
    const { calls } = await send(BCC, { to: "deals+ola+test=acme.example@in.example" });
    expect(calls[0]!.event.people[0]!.email).toBe("ola+test@acme.example");
  });

  it("without a subject is titled by its first line, an empty one too, and a long one is cut", async () => {
    const event = async (body: string) => (await send(mail([checked("acme.example"), "From: ola@acme.example"], body))).calls[0]!.event;
    expect((await event("First line\r\nSecond")).title).toBe("First line");
    expect((await event("")).title).toBe("Email");
    expect((await event("word ".repeat(MAX_TEXT))).summary).toHaveLength(MAX_TEXT);
  });
});

it("takes a recorder's email: its HTML as words, its text files in full with the shortest first, any other by name", async () => {
  const raw = mail(
    [checked("plaud.ai"), "From: PLAUD.AI <no-reply@plaud.ai>", "Subject: Your summary is ready", 'Content-Type: multipart/mixed; boundary="b"'],
    ["--b", "Content-Type: text/html", "", "<style>p{color:red}</style><p>Call with Nina &amp; Eva</p><p>Send the <b>offer</b><br>by Friday</p>", ...file("text/plain", "transcript.txt", "Nina: can you send the offer by Friday?"), ...file("application/octet-stream", "summary.md", "Offer by Friday"), ...file("application/pdf", "notes.pdf", "%PDF"), "--b", "Content-Type: text/plain", "Content-Disposition: attachment", "", "Signed", "--b--"].join("\r\n"),
  );
  const { event } = (await send(raw)).calls[0]!;
  expect(event.summary).toBe("Attached, not kept: notes.pdf\nCall with Nina & Eva\nSend the offer\nby Friday\nAttached, text:\nSigned\nAttached, summary.md:\nOffer by Friday\nAttached, transcript.txt:\nNina: can you send the offer by Friday?");
  expect(event.people.map((p) => [p.part, p.email])).toEqual([["owner", "ola@acme.example"], ["from", "no-reply@plaud.ai"]]);
});

describe("any other email", () => {
  it("from someone else, proven or not, is dropped: nobody is told, and it doesn't count toward the person's limit", async () => {
    const cases = { another_sender: [checked("client.example"), "From: nina@client.example"], unproven_sender: ["From: ola@acme.example"] };
    for (const [outcome, headers] of Object.entries(cases)) {
      const { answer, calls, asked, logged } = await send(mail(headers));
      expect([answer, calls, asked, logged]).toEqual([{}, [], [], [{ organization: "acme", outcome, size: expect.any(Number) }]]);
    }
    // A colleague's, too: the address is one person's.
    expect((await send(mail([checked("acme.example"), "From: jan@acme.example"]))).calls).toEqual([]);
  });

  it("to nobody's address, or too large, is refused with what its sender reads", async () => {
    expect((await send(BCC, { to: "deals@in.example" })).answer).toEqual({ refused: NO_ADDRESS });
    expect((await send(BCC, { size: MAX_BYTES + 1 })).answer).toEqual({ refused: TOO_LARGE });
    expect((await send(BCC, { size: MAX_BYTES })).calls).toHaveLength(1);
  });

  it("over the person's limit, or that Mind doesn't take, fails for now, so that it is sent again", async () => {
    const over = await send(BCC, { allowed: false });
    expect([over.answer, over.asked, over.calls]).toEqual([{ failed: expect.any(String) }, ["ola@acme.example"], []]);
    for (const status of [301, 401, 503]) expect((await send(BCC, { status })).answer, String(status)).toEqual({ failed: `Mind answered ${status}` });
  });
});
