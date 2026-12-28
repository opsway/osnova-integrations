#!/usr/bin/env node
// The Worker's config for one deployment: wrangler.jsonc with the account, the address and the organizations.
//
//   node deploy/config.mjs            writes .deploy/wrangler.json
//   node deploy/config.mjs --secrets  prints the secrets the Worker must have, one a line (their names, never a value)
//
// The organizations are osnova-router's: those its app APP reaches (apps.json) that have email domains (instances.json),
// so a customer is added there and nowhere else. One without email domains, whose people use shared addresses such as
// gmail.com, gets no mail: nothing says which organization such an address is of.
import { mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const PACKAGE = join(dirname(fileURLToPath(import.meta.url)), "..");
/** The deployment's address: no `+`, which each person's own part comes after. */
const ADDRESS = /^[a-z0-9.-]+@[a-z0-9.-]+\.[a-z]{2,}$/;

/** The organizations an app of osnova-router's reaches, as the Worker takes them (src/address.ts `Organization`). */
export function organizationsOf(app, apps, instances) {
  const ids = apps.find((a) => a.name === app)?.instances;
  if (!ids) throw new Error(`osnova-router's apps.json has no app ${app}`);
  const organizations = instances.filter((i) => ids.includes(i.id) && i.emailDomains?.length).map((i) => ({ id: i.id, url: i.url, domains: i.emailDomains }));
  if (!organizations.length) throw new Error(`no instance of ${app} has email domains`);
  return organizations;
}

/** An organization's secret, its Mind token (src/index.ts reads it by the same name). */
export const tokenName = (organization) => `MIND_TOKEN_${organization.toUpperCase().replaceAll("-", "_")}`;

/** The whole config: `base` is wrangler.jsonc's. */
export function configOf(base, { account, address, organizations }) {
  if (!ADDRESS.test(address)) throw new Error(`MAIL_ADDRESS is an address in lower case with no "+", like deals@in.example.com`);
  return { ...base, account_id: account, main: join("..", base.main), addresses: [address], vars: { ORGANIZATIONS: organizations } };
}

/** wrangler.jsonc, whose comments are whole lines. */
export const baseConfig = () => JSON.parse(readFileSync(join(PACKAGE, "wrangler.jsonc"), "utf8").replace(/^\s*\/\/.*$/gm, ""));

if (import.meta.url === pathToFileURL(process.argv[1] ?? "").href) {
  const { ACCOUNT_ID: account, MAIL_ADDRESS: address, ROUTER_DIR: router, APP: app } = process.env;
  const list = (file) => JSON.parse(readFileSync(join(router, file), "utf8"));
  const organizations = organizationsOf(app, list("apps.json"), list("instances.json"));
  if (process.argv.includes("--secrets")) {
    for (const o of organizations) console.log(tokenName(o.id));
  } else {
    mkdirSync(join(PACKAGE, ".deploy"), { recursive: true });
    const { $schema, ...config } = configOf(baseConfig(), { account, address, organizations });
    writeFileSync(join(PACKAGE, ".deploy", "wrangler.json"), `${JSON.stringify(config, null, 2)}\n`);
    console.log(`mail-reader: ${address}, for ${organizations.map((o) => o.id).join(", ")}`);
  }
}
