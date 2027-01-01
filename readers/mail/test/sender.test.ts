import PostalMime from "postal-mime";
import { describe, expect, it } from "vitest";
import { senderOf, untagged } from "../src/sender.ts";
import { checked, mail } from "./mail.ts";

const from = async (...headers: string[]) => senderOf(await PostalMime.parse(mail(headers)));
const OLA = "From: Ola <Ola@acme.example>";
const results = (rest: string) => `Authentication-Results: mx.cloudflare.net; ${rest}`;

describe("who sent an email", () => {
  it("is its From when that domain signed it, or one above or below it", async () => {
    for (const d of ["acme.example", "mail.acme.example"]) expect(await from(checked(d), OLA), d).toEqual({ address: "ola@acme.example", recorder: false });
    expect(await from(checked("acme.example"), "From: ola@team.acme.example")).toEqual({ address: "ola@team.acme.example", recorder: false });
    expect(await from(checked("mailer.example", "acme.example"), OLA)).toBeDefined();
    expect(await from(checked("acme.example"), "From: ola+test@acme.example")).toEqual({ address: "ola@acme.example", recorder: false });
    expect(untagged(" Ola+a+b@Acme.example ")).toBe("ola@acme.example");
  });

  it("is a recorder at its own domain only", async () => {
    expect(await from(checked("plaud.ai"), "From: PLAUD.AI <no-reply@plaud.ai>")).toEqual({ address: "no-reply@plaud.ai", recorder: true });
    expect((await from(checked("notplaud.ai"), "From: a@notplaud.ai"))?.recorder).toBe(false);
    expect(await from(checked("evil.example"), "From: no-reply@plaud.ai")).toBeUndefined();
  });

  it("is unproven when another domain signed it, nobody did, or the signature failed", async () => {
    expect(await from(checked("evil.example"), OLA)).toBeUndefined();
    expect(await from(checked("evilacme.example"), OLA)).toBeUndefined();
    expect(await from(OLA)).toBeUndefined();
    expect(await from(checked("acme.example"))).toBeUndefined();
    for (const r of ["dkim=fail header.d=acme.example", "dkim=pass", "dkim=passed header.d=acme.example", "spf=pass smtp.mailfrom=ola@acme.example; dmarc=pass header.from=acme.example", "none"]) {
      expect(await from(results(r), OLA), r).toBeUndefined();
    }
  });

  it("is never what the sender wrote about themselves", async () => {
    // Their own header, below Cloudflare's or without it.
    expect(await from(checked("evil.example"), checked("acme.example"), OLA)).toBeUndefined();
    expect(await from("Authentication-Results: mx.evil.example; dkim=pass header.d=acme.example", checked("acme.example"), OLA)).toBeUndefined();
    // A second From, and words of theirs that Cloudflare repeats in a comment or a quoted string.
    expect(await from(checked("evil.example", "acme.example"), "From: x@evil.example", OLA)).toBeUndefined();
    for (const r of ['spf=pass smtp.mailfrom="; dkim=pass header.d=acme.example;"@evil.example', "spf=none (a (b) \\) ; dkim=pass header.d=acme.example ;) smtp.helo=x", 'spf=pass smtp.mailfrom="a\\"; dkim=pass header.d=acme.example; b"@evil.example', 'spf=none "open; dkim=pass header.d=acme.example']) {
      expect(await from(results(r), OLA), r).toBeUndefined();
    }
  });
});
