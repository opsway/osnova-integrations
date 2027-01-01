/** The Worker: Cloudflare Email Routing hands it each email to the deployment's address (README.md). What it does with one is receive.ts's. */
import type { Organization } from "./address.ts";
import { receive } from "./receive.ts";

type Env = {
  /** The organizations it serves, written by the deploy (deploy/config.mjs). */
  readonly ORGANIZATIONS: readonly Organization[];
  readonly PERSON_LIMIT: RateLimit;
};

/** An organization's secret, as deploy/config.mjs `tokenName` names it. */
const tokenName = (organization: string) => `MIND_TOKEN_${organization.toUpperCase().replaceAll("-", "_")}`;

export default {
  async email(message, env): Promise<void> {
    const { refused } = await receive(
      {
        organizations: env.ORGANIZATIONS,
        token: (organization) => (env as unknown as Record<string, string>)[tokenName(organization)]!,
        allowed: async (person) => (await env.PERSON_LIMIT.limit({ key: person })).success,
        fetch: (url, init) => fetch(url, init),
        log: (line) => console.log("mail", line),
        now: Date.now,
      },
      { to: message.to, size: message.rawSize, raw: () => new Response(message.raw).arrayBuffer() },
    );
    if (refused) message.setReject(refused);
  },
} satisfies ExportedHandler<Env>;
