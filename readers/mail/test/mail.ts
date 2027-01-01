import type { Organization } from "../src/address.ts";

export const ORGANIZATIONS: readonly Organization[] = [
  { id: "acme", url: "https://osnova.acme.example", domains: ["acme.example", "acme-group.example"] },
  { id: "beta-1", url: "https://osnova.beta.example", domains: ["beta.example"] },
];

/** Cloudflare's own header on an email signed by `d`. */
export const checked = (...d: string[]) =>
  ["Authentication-Results: mx.cloudflare.net;", ...d.map((x) => ` dkim=pass header.d=${x} header.s=s1 header.b=AbC/12;`), " dmarc=pass header.from=x policy.dmarc=none;", " spf=pass (mx.cloudflare.net: domain of x@y designates 192.0.2.1 as permitted sender) smtp.mailfrom=x@y"].join("\r\n");

export const mail = (headers: readonly string[], body = "Hi") => [...headers, "", body].join("\r\n");
export const file = (type: string, name: string, body: string) => ["--b", `Content-Type: ${type}`, `Content-Disposition: attachment; filename="${name}"`, "", body];
