/**
 * Who really sent an email: the address in its From, when the domain's own DKIM signature proves it.
 *
 * Cloudflare checks each email it receives and puts its results in an `Authentication-Results` header above all the
 * others. A sender can write the same header into the email, so only the first is read, and only when it is
 * Cloudflare's (its docs, "Verify Authentication-Results headers"). A signature proves the From when its domain
 * (`header.d`) is the From's, or one above or below it, as DMARC aligns them.
 */
import type { Email } from "postal-mime";

/** Who writes `Authentication-Results` where the mail arrives. */
const CHECKED_BY = "mx.cloudflare.net";
/** The domains of recorders that email each recording by themselves: Plaud's AutoFlow. */
const RECORDER_DOMAINS = ["plaud.ai"];

/** A proven sender: the address with no `+tag`, and whether it is a recorder's. */
export type Sender = { readonly address: string; readonly recorder: boolean };

/** An address as it is compared. */
const plain = (of: string) => of.trim().toLowerCase();
/** An address without its `+tag`: the same mailbox. */
export const untagged = (of: string) => plain(of).replace(/\+[^@]*(?=@)/, "");

const isUnder = (domain: string, top: string) => domain === top || domain.endsWith(`.${top}`);

/** A field's `;`-separated parts, its comments out, and nothing cut inside a quoted string; none when a quote or a comment doesn't close. */
function partsOf(field: string): string[] | undefined {
  const parts = [""];
  let depth = 0;
  let quoted = false;
  for (let i = 0; i < field.length; i++) {
    const c = field[i]!;
    if (c === "\\" && (quoted || depth)) i++;
    else if (c === '"' && !depth) quoted = !quoted;
    else if (quoted) continue;
    else if (c === "(") depth++;
    else if (c === ")" && depth) depth--;
    else if (depth) continue;
    else if (c === ";") parts.push("");
    else parts[parts.length - 1] += c;
  }
  return quoted || depth ? undefined : parts.map((p) => p.trim().toLowerCase());
}

/** The domains whose DKIM signature on the email Cloudflare found good. */
function signedBy(email: Email): string[] {
  const [by, ...results] = partsOf(email.headers.find((h) => h.key === "authentication-results")?.value ?? "") ?? [];
  if (by !== CHECKED_BY) return [];
  return results.filter((r) => /^dkim\s*=\s*pass(\s|$)/.test(r)).flatMap((r) => /\sheader\.d=([a-z0-9.-]+)(?=\s|$)/.exec(r)?.[1] ?? []);
}

/** The email's sender, when it has one From and the domain of its address signed it. */
export function senderOf(email: Email): Sender | undefined {
  const from = email.headers.filter((h) => h.key === "from").length === 1 ? email.from?.address : undefined;
  if (!from) return undefined;
  const domain = plain(from).split("@").at(-1)!;
  if (!signedBy(email).some((d) => isUnder(d, domain) || isUnder(domain, d))) return undefined;
  return { address: untagged(from), recorder: RECORDER_DOMAINS.some((r) => isUnder(domain, r)) };
}
