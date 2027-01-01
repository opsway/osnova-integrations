import { afterEach, expect, it, vi } from "vitest";
import { baseConfig, configOf, organizationsOf, tokenName } from "../deploy/config.mjs";
import worker from "../src/index.ts";
import { NO_ADDRESS } from "../src/receive.ts";
import { checked, mail, ORGANIZATIONS } from "./mail.ts";

afterEach(() => vi.unstubAllGlobals());

const INSTANCES = [
  { id: "acme", url: "https://osnova.acme.example", emailDomains: ["acme.example"] },
  { id: "shared", url: "https://osnova.shared.example" },
  { id: "other", url: "https://osnova.other.example", emailDomains: ["other.example"] },
];

it("hands an email on with the organization's own secret, as the deploy names it, and refuses one to nobody", async () => {
  vi.spyOn(console, "log").mockImplementation(() => {});
  const mind = vi.fn(async (_url: string, _init: RequestInit) => new Response(null, { status: 202 }));
  vi.stubGlobal("fetch", mind);
  const setReject = vi.fn<(reason: string) => void>();
  const env = { ORGANIZATIONS, PERSON_LIMIT: { limit: async () => ({ success: true }) } as unknown as RateLimit, [tokenName("beta-1")]: "mind_of_beta" };
  const raw = mail([checked("beta.example"), "From: jan@beta.example"]);
  const email = (to: string) => ({ to, rawSize: raw.length, raw: new Response(raw).body!, setReject }) as unknown as ForwardableEmailMessage;
  await worker.email(email("deals+jan=beta.example@in.example"), env);
  expect(new Headers(mind.mock.calls[0]![1].headers).get("authorization")).toBe("Bearer mind_of_beta");
  expect(setReject).not.toHaveBeenCalled();
  await worker.email(email("deals@in.example"), env);
  expect(setReject).toHaveBeenCalledWith(NO_ADDRESS);
});

it("is deployed for the app's organizations that have email domains, at one address", () => {
  const organizations = organizationsOf("portal", [{ name: "portal", instances: ["acme", "shared"] }], INSTANCES);
  expect(organizations).toEqual([{ id: "acme", url: "https://osnova.acme.example", domains: ["acme.example"] }]);
  expect(() => organizationsOf("nobody", [], INSTANCES)).toThrow("nobody");
  expect(() => organizationsOf("portal", [{ name: "portal", instances: ["shared"] }], INSTANCES)).toThrow("email domains");
  const config = configOf(baseConfig(), { account: "a1", address: "deals@in.example.com", organizations });
  expect(config).toMatchObject({ name: "mail-reader", main: "../src/index.ts", account_id: "a1", addresses: ["deals@in.example.com"], vars: { ORGANIZATIONS: organizations } });
  expect(() => configOf(baseConfig(), { account: "a1", address: "deals+x@in.example.com", organizations })).toThrow("MAIL_ADDRESS");
});
