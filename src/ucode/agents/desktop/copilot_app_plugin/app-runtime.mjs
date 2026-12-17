import { readFileSync, renameSync, writeFileSync } from "node:fs";
import { basename, join } from "node:path";
import { fileURLToPath } from "node:url";

import { REFRESH_MARGIN_MS, jwtExpiryMs } from "./ug-plugin.mjs";

// What the last extension start found out about the app's Copilot runtime: its version, how the
// session took ug's providers and models, and which session options it refused. `ug status` reads it.
export const RUNTIME_STATE_FILE = "app-runtime.json";
// The working directory of the hidden session the app starts after each launch to read its
// catalog. Its extension exits without syncing again, so what it found says nothing about the chats.
export const PROBE_SESSION_DIR = "canvas-catalog-probe";

export function isProbeSession(cwd = process.cwd()) {
  return basename(cwd) === PROBE_SESSION_DIR;
}
export const SDK_SPECIFIER = "@github/copilot-sdk/extension";
// The first runtime that refuses joinSession's providers and models from an extension, and its
// token callback with them. From it on, they go to the session through session.rpc.provider.sync.
export const SYNC_SINCE = [1, 0, 119];
export const SYNC_TIMEOUT_MS = 10_000;
export const MIN_RESYNC_MS = 30_000;
export const MIN_EXPIRY_RESYNC_MS = 5_000;
export const RETRY_MS = 60_000;
export const REJECTED_GRACE_MS = 5_000;
// For a token whose expiry isn't readable.
export const UNKNOWN_EXPIRY_RESYNC_MS = 180_000;
const REFUSED_OPTION = /Session option '([^']+)' is not available to extension/;
const SDK_VERSION = /COPILOT_CLI_VERSION\s*=\s*"([^"]+)"/;

export function refusedOption(error) {
  return REFUSED_OPTION.exec(String(error?.message ?? error ?? ""))?.[1] ?? null;
}

// The runtime passes its version to extensions, and ships its SDK with a declaration of it. Null
// when neither can be read.
export function runtimeVersion({
  env = process.env,
  resolve = (specifier) => import.meta.resolve(specifier),
  read = (path) => readFileSync(path, "utf8"),
} = {}) {
  if (env.COPILOT_CLI_BINARY_VERSION) return env.COPILOT_CLI_BINARY_VERSION;
  let entry;
  try {
    entry = new URL(resolve(SDK_SPECIFIER));
  } catch {
    return null;
  }
  if (entry.protocol !== "file:") return null;
  for (const url of [new URL("./cliVersion.d.ts", entry), entry]) {
    try {
      const version = SDK_VERSION.exec(read(fileURLToPath(url)))?.[1];
      if (version) return version;
    } catch {}
  }
  return null;
}

// Null when ``version`` doesn't parse.
export function versionAtLeast(version, floor) {
  const parts = /^(\d+)\.(\d+)\.(\d+)/.exec(version ?? "");
  if (!parts) return null;
  for (const [index, least] of floor.entries()) {
    const part = Number(parts[index + 1]);
    if (part !== least) return part > least;
  }
  return true;
}

export function readRuntimeState(stateDir) {
  try {
    const state = JSON.parse(readFileSync(join(stateDir, RUNTIME_STATE_FILE), "utf8"));
    return state && typeof state === "object" && !Array.isArray(state) ? state : null;
  } catch {
    return null;
  }
}

export function writeRuntimeState(stateDir, state) {
  const path = join(stateDir, RUNTIME_STATE_FILE);
  const temp = `${path}.${process.pid}.tmp`;
  try {
    writeFileSync(temp, `${JSON.stringify(state, null, 1)}\n`);
    renameSync(temp, path);
  } catch {}
}

// "options" hands ug's providers and models to joinSession, as runtimes before 1.0.119 take them;
// "sync" joins without them and syncs them to the session afterwards. With no readable version, an
// earlier start on this runtime that had its options refused decides.
export function joinMode({ version, recorded }) {
  const atLeast = versionAtLeast(version, SYNC_SINCE);
  if (atLeast !== null) return atLeast ? "sync" : "options";
  return recorded?.optionsRefused ? "sync" : "options";
}

export async function within(ms, promise) {
  let timer;
  const bound = new Promise((_, reject) => {
    timer = setTimeout(() => reject(new Error(`no answer within ${ms} ms`)), ms);
  });
  try {
    return await Promise.race([promise, bound]);
  } finally {
    clearTimeout(timer);
  }
}

class TokenFailure extends Error {}
class SyncUnavailable extends Error {}

// Keeps the session's copy of ug's providers on a current Databricks token. A runtime that refuses
// the token callback gets a static bearer token in each provider instead, replaced before it
// expires and after the gateway rejects it. The sync replaces the session's whole BYOK registry,
// so it carries the app's rows' provider names: the picker's rows then select these providers.
export function createProviderSync(
  session,
  {
    providers,
    models,
    token,
    invalidate = () => {},
    now = Date.now,
    schedule = setTimeout,
    cancel = clearTimeout,
    timeoutMs = SYNC_TIMEOUT_MS,
    onSynced = () => {},
    debug = () => {},
  },
) {
  let timer = null;
  let running = null;
  let published = null;
  let publishedAt = 0;
  let runningWhy = null;
  let lastWhy = null;
  let rejectedAgain = false;

  function plan(ms, why) {
    cancel(timer);
    timer = schedule(() => refresh(why), Math.max(ms, 0));
    timer?.unref?.();
  }

  async function publish() {
    let value;
    try {
      value = await token();
    } catch (error) {
      throw new TokenFailure(String(error?.message ?? error));
    }
    const wire = providers.map(({ bearerTokenProvider, ...provider }) => ({ ...provider, bearerToken: value }));
    await within(timeoutMs, Promise.resolve().then(() => session.rpc.provider.sync({ providers: wire, models })));
    publishedAt = now();
    lastWhy = runningWhy;
    published = value;
    const expiry = jwtExpiryMs(value);
    const at = expiry ? expiry - REFRESH_MARGIN_MS : now() + UNKNOWN_EXPIRY_RESYNC_MS;
    // A token handed out close to its expiry is replaced by then, but never in a tight loop.
    const floor = expiry ? Math.min(MIN_RESYNC_MS, Math.max(expiry - now(), MIN_EXPIRY_RESYNC_MS)) : MIN_RESYNC_MS;
    plan(Math.max(at - now(), floor), "expiry");
  }

  function begin(why) {
    // A token with no readable expiry is synced again as it is, rather than forcing a new one.
    if (why === "expiry" && published && jwtExpiryMs(published)) invalidate(published);
    const again = why === "rejected" && lastWhy === "rejected";
    runningWhy = why;
    running = publish()
      .then(
        () => {
          debug("models.sync", { why, ok: true });
          rejectedAgain = again;
          onSynced();
          return true;
        },
        (error) => {
          debug("models.sync", { why, ok: false, error: String(error?.message ?? error) });
          plan(RETRY_MS, "retry");
          return false;
        },
      )
      .finally(() => {
        running = null;
      });
    return running;
  }

  // ``why`` "expiry" asks for a new token even while the cached one is still being reused. After a
  // rejection, a sync already under way may still carry the rejected token, so another follows it;
  // one that just synced a new token already answers it.
  function refresh(why) {
    if (why === "rejected") {
      if (running && runningWhy === "rejected") return running;
      if (running) return running.then(() => running ?? begin("rejected"));
      if (published && now() - publishedAt < REJECTED_GRACE_MS && lastWhy === "rejected") return Promise.resolve(true);
    }
    return running ?? begin(why);
  }

  return {
    // The first sync; throws when it fails, so the caller can tell a refusal from a failed token.
    async start() {
      if (typeof session?.rpc?.provider?.sync !== "function") {
        throw new SyncUnavailable("this Copilot runtime can't sync providers to a session");
      }
      try {
        await publish();
      } catch (error) {
        if (!refusedOption(error)) plan(RETRY_MS, "retry");
        throw error;
      }
    },
    refresh,
    // Whether the last sync answered a rejection of the token an earlier rejection brought in.
    get rejectedAgain() {
      return rejectedAgain;
    },
    stop() {
      cancel(timer);
    },
  };
}

// Joins the session this extension serves and gives it ug's providers and models. ``models`` in the
// result is "options" or "synced" when the session has them, "no_token" when the first sync had no
// Databricks token and "sync_failed" when it failed otherwise (both are retried), "none" when there
// were none to give, and "refused" when the runtime refused them; ``session`` is null only when a
// refused joinSession left this process without one.
export async function joinWithModels(join, { providers, models, mode, token, debug = () => {}, ...syncOptions }) {
  if (!providers.length) return { session: await join(), models: "none" };
  if (mode === "options") {
    try {
      return { session: await join({ providers, models }), models: "options" };
    } catch (error) {
      const refused = refusedOption(error);
      if (!refused) throw error;
      // Every joinSession starts its own client on this process's stdio, and a refused one isn't
      // closed, so this process doesn't join again. The next start syncs them instead.
      return { session: null, models: "refused", refused, error: String(error?.message ?? error) };
    }
  }
  const session = await join();
  const sync = createProviderSync(session, { providers, models, token, debug, ...syncOptions });
  try {
    await sync.start();
    return { session, models: "synced", sync };
  } catch (error) {
    const message = String(error?.message ?? error);
    if (error instanceof TokenFailure) return { session, models: "no_token", sync, error: message };
    const refused = refusedOption(error) ?? (error instanceof SyncUnavailable ? "session.provider.sync" : null);
    if (!refused) return { session, models: "sync_failed", sync, error: message };
    sync.stop();
    return { session, models: "refused", refused, error: message };
  }
}
