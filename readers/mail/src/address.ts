/**
 * Whose address an email came to, and which OSNOVA is theirs.
 *
 * A person's address is the deployment's one address with their work email after a `+`, its `@` as `=`:
 * `deals+ola=acme.example@in.example`. It is no secret and nothing is stored for it: what lets an email in is who sent
 * it (sender.ts). The email's domain finds the organization, as it does when the person signs in to an app.
 */

/** An OSNOVA instance: its id, its address, and its people's email domains. From osnova-router's instances.json. */
export type Organization = { readonly id: string; readonly url: string; readonly domains: readonly string[] };

/** The person an address names, by their work email, with their organization. */
export type Owner = { readonly email: string; readonly organization: Organization };

/** A person's part of an address, `+<name>=<domain>`: the name may hold a `+` or a `=` of its own. */
const PERSON = /^[^+@]+\+([^@\s]+)=([a-z0-9.-]+)@/;

/** Whose address `to` is; none when it names no person of a listed organization. */
export function ownerOf(to: string, organizations: readonly Organization[]): Owner | undefined {
  const [, name, domain] = PERSON.exec(to.trim().toLowerCase()) ?? [];
  const organization = organizations.find((o) => o.domains.includes(domain ?? ""));
  return organization && { email: `${name}@${domain}`, organization };
}
