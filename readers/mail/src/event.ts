/** An email as one event for Mind's ingest API (osnova-platform docs/manual/events-and-records.md). */
import type { Address, Attachment, Email } from "postal-mime";
import type { Owner } from "./address.ts";

/** The most of an email's text, with its text files', in its event. */
export const MAX_TEXT = 50_000;
const MAX_TITLE = 200;
const MAX_PEOPLE = 20;
/** An event id's hash, in hex characters. */
const ID_CHARS = 32;

export type MailEvent = {
  readonly id: string;
  readonly t: string;
  readonly source: "mail";
  readonly type: "mail.received";
  readonly title: string;
  readonly summary: string;
  readonly people: readonly { readonly name?: string; readonly email: string; readonly part: string; readonly uid: string }[];
};

const ENTITIES: Readonly<Record<string, string>> = { nbsp: " ", amp: "&", lt: "<", gt: ">", quot: '"', "#39": "'" };

/** An HTML body's words: its styles and scripts out, each block on its own line. */
function wordsOf(markup: string): string {
  return markup
    .replace(/<(style|script|head)\b[\s\S]*?<\/\1\s*>/gi, "")
    .replace(/<br\b[^>]*>|<\/(p|div|tr|li|h\d)\s*>/gi, "\n")
    .replace(/<[^>]*>/g, "")
    .replace(/&(nbsp|amp|lt|gt|quot|#39);/g, (_, name: string) => ENTITIES[name]!)
    .replace(/[ \t]+/g, " ")
    .replace(/\s*\n\s*/g, "\n")
    .trim();
}

/** A file that is plain text, as a recorder's transcript and summary are: by its type, or by its name when the type says nothing. */
const isTextFile = (a: Attachment) => /^text\/(plain|markdown)$/i.test(a.mimeType) || /\.(txt|md)$/i.test(a.filename ?? "");

/** The text files in full, the shortest first, so a summary isn't cut off behind its transcript. */
function textFiles(attachments: readonly Attachment[]): string[] {
  return attachments
    .filter(isTextFile)
    .map((a) => ({ name: a.filename ?? "text", words: new TextDecoder().decode(a.content as ArrayBuffer).trim() }))
    .sort((a, b) => a.words.length - b.words.length)
    .map((f) => `Attached, ${f.name}:\n${f.words}`);
}

/** The addresses of a header, a group's members among them. */
const mailboxes = (list: readonly Address[] | undefined) => (list ?? []).flatMap((a) => a.group ?? [a]).filter((m) => m.address);

async function hashOf(text: string): Promise<string> {
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(text));
  return [...new Uint8Array(digest)].map((b) => b.toString(16).padStart(2, "0")).join("").slice(0, ID_CHARS);
}

/** The email as an event: the person whose address it came to is its `owner`, the others are as its headers name them. The same email makes the same id. */
export async function eventOf(owner: Owner, email: Email, now: number): Promise<MailEvent> {
  const { id: organization } = owner.organization;
  const person = (address: string, part: string, name?: string) => ({ ...(name ? { name } : {}), email: address.toLowerCase(), part, uid: `email:${organization}:${address.toLowerCase()}` });
  const named = (part: string, list: readonly Address[] | undefined) => mailboxes(list).map((m) => person(m.address!, part, m.name));
  const body = email.text?.trim() || wordsOf(email.html ?? "");
  const others = email.attachments.flatMap((a) => (a.filename && !isTextFile(a) ? [a.filename] : []));
  return {
    id: `mail:${organization}:${await hashOf(JSON.stringify([owner.email, email.messageId ?? [email.date, email.subject, body]]))}`,
    t: new Date(now).toISOString(),
    source: "mail",
    type: "mail.received",
    title: (email.subject?.trim() || body.split("\n")[0] || "Email").slice(0, MAX_TITLE),
    summary: [...(email.date ? [`Sent: ${email.date}`] : []), ...(others.length ? [`Attached, not kept: ${others.join(", ")}`] : []), body, ...textFiles(email.attachments)].join("\n").slice(0, MAX_TEXT),
    people: [person(owner.email, "owner"), ...named("from", email.from && [email.from]), ...named("to", email.to), ...named("cc", email.cc)].slice(0, MAX_PEOPLE),
  };
}
