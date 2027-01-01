import { describe, expect, it } from "vitest";
import { ownerOf } from "../src/address.ts";
import { ORGANIZATIONS } from "./mail.ts";

const emailOf = (to: string) => ownerOf(to, ORGANIZATIONS)?.email;

describe("whose address it is", () => {
  it("is the person whose work email it holds, at the organization of its domain", () => {
    expect(ownerOf("Deals+Ola=Acme.example@in.example", ORGANIZATIONS)).toEqual({ email: "ola@acme.example", organization: ORGANIZATIONS[0] });
    expect(ownerOf("deals+jan=beta.example@in.example", ORGANIZATIONS)?.organization.id).toBe("beta-1");
    expect(emailOf("deals+ola+test=acme-group.example@in.example")).toBe("ola+test@acme-group.example");
    expect(emailOf("deals+a=b=acme.example@in.example")).toBe("a=b@acme.example");
  });

  it("is nobody's without a person, or for a domain no organization has", () => {
    for (const to of ["deals@in.example", "deals+ola@in.example", "deals+=acme.example@in.example", "deals+ola=gmail.com@in.example", "deals+ola=evil.acme.example@in.example", "deals+ola=@in.example", ""]) {
      expect(emailOf(to), to).toBeUndefined();
    }
  });
});
