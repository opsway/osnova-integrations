/**
 * One email: whose address it came to, whether they or their recorder sent it, and its event into their Mind.
 *
 * An email from anyone else is dropped, and nobody is told: neither its sender, who would learn that the address
 * works, nor its owner. What fails for now (the limit, Mind not answering) throws: Cloudflare then answers the sending
 * server with a temporary error, and that server sends the email again. The log names the organization and what came of
 * the email, never a person, a sender or a word of it.
 */
import PostalMime from "postal-mime";
import { ownerOf, type Organization } from "./address.ts";
import { eventOf } from "./event.ts";
import { senderOf, untagged } from "./sender.ts";

/** The most an email may be, in bytes: it is read whole, in a Worker's memory. */
export const MAX_BYTES = 10 * 1024 * 1024;

export const NO_ADDRESS = "There is no such address here. Copy yours again from the app.";
export const TOO_LARGE = "This email is over 10 MB. Send it again without its files.";

export type Deps = {
  readonly organizations: readonly Organization[];
  /** An organization's Mind token; the deploy holds that each one listed has it. */
  token(organization: string): string;
  /** Whether a person may have one more email now. */
  allowed(person: string): Promise<boolean>;
  readonly fetch: typeof fetch;
  log(line: Readonly<Record<string, unknown>>): void;
  now(): number;
};

/** One email: `refused` is what its sender reads; without it the email was taken or dropped. */
export async function receive(deps: Deps, mail: { readonly to: string; readonly size: number; raw(): Promise<ArrayBuffer> }): Promise<{ readonly refused?: string }> {
  const owner = ownerOf(mail.to, deps.organizations);
  if (!owner) {
    deps.log({ outcome: "no_address" });
    return { refused: NO_ADDRESS };
  }
  const { id: organization, url } = owner.organization;
  const ended = (outcome: string) => deps.log({ organization, outcome, size: mail.size });
  if (mail.size > MAX_BYTES) {
    ended("too_large");
    return { refused: TOO_LARGE };
  }
  const email = await PostalMime.parse(await mail.raw());
  const sender = senderOf(email);
  if (!sender || !(sender.recorder || sender.address === untagged(owner.email))) {
    ended(sender ? "another_sender" : "unproven_sender");
    return {};
  }
  if (!(await deps.allowed(owner.email))) {
    ended("over_limit");
    throw new Error("over the person's limit for now");
  }
  const event = await eventOf(owner, email, deps.now());
  // Never on past the organization's own address: a redirect is an event that wasn't taken.
  const answer = await deps.fetch(`${url}/mind/v1/observe`, {
    method: "POST",
    headers: { authorization: `Bearer ${deps.token(organization)}`, "content-type": "application/json" },
    body: JSON.stringify({ event }),
    redirect: "manual",
  });
  ended(answer.ok ? "sent" : `mind_${answer.status}`);
  if (!answer.ok) throw new Error(`Mind answered ${answer.status}`);
  return {};
}
