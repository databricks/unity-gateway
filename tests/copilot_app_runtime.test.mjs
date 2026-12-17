import assert from "node:assert/strict";
import { existsSync, mkdtempSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import { pathToFileURL } from "node:url";

import { LOCK_FILE, releaseHeldLocks, tryLock } from "../src/ucode/agents/desktop/copilot_app_plugin/app-rows.mjs";
import {
  MIN_EXPIRY_RESYNC_MS,
  MIN_RESYNC_MS,
  REJECTED_GRACE_MS,
  RETRY_MS,
  RUNTIME_STATE_FILE,
  joinMode,
  joinWithModels,
  readRuntimeState,
  refusedOption,
  runtimeVersion,
  versionAtLeast,
  writeRuntimeState,
} from "../src/ucode/agents/desktop/copilot_app_plugin/app-runtime.mjs";
import { REFRESH_MARGIN_MS } from "../src/ucode/agents/desktop/copilot_app_plugin/ug-plugin.mjs";

const REFUSAL = new Error(
  "Request session.resume failed with message: Session option 'inference.models' is not available to extension connections.",
);

test("refusedOption names the session option the runtime refused, and nothing else", () => {
  assert.equal(refusedOption(REFUSAL), "inference.models");
  assert.equal(refusedOption(new Error("Session option 'github.copilotUrl' is not available to extensions")), "github.copilotUrl");
  assert.equal(refusedOption(new Error("connection closed")), null);
  assert.equal(refusedOption(undefined), null);
});

test("runtimeVersion prefers the runtime's variable, then its SDK's version declaration", () => {
  const dir = mkdtempSync(join(tmpdir(), "ug-copilot-sdk-"));
  writeFileSync(join(dir, "extension.js"), 'var COPILOT_CLI_VERSION = "1.0.115-7";\n');
  const resolve = () => pathToFileURL(join(dir, "extension.js")).href;

  assert.equal(runtimeVersion({ env: { COPILOT_CLI_BINARY_VERSION: "1.0.119-3" }, resolve }), "1.0.119-3");
  assert.equal(runtimeVersion({ env: {}, resolve }), "1.0.115-7");
  writeFileSync(join(dir, "cliVersion.d.ts"), 'export declare const COPILOT_CLI_VERSION = "1.0.119-3";\n');
  assert.equal(runtimeVersion({ env: {}, resolve }), "1.0.119-3");
  assert.equal(runtimeVersion({ env: {}, resolve: () => { throw new Error("no module"); } }), null);
  assert.equal(runtimeVersion({ env: {}, resolve: () => "node:fs" }), null);
});

test("versionAtLeast compares the numeric version and ignores the build suffix", () => {
  const floor = [1, 0, 119];
  assert.equal(versionAtLeast("1.0.119-3", floor), true);
  assert.equal(versionAtLeast("1.0.120", floor), true);
  assert.equal(versionAtLeast("1.1.0", floor), true);
  assert.equal(versionAtLeast("1.0.115-7", floor), false);
  assert.equal(versionAtLeast("1.0.106-8.unstable.r1", floor), false);
  assert.equal(versionAtLeast("unknown", floor), null);
  assert.equal(versionAtLeast(null, floor), null);
});

test("joinMode hands models to joinSession before 1.0.119, and remembers a refusal when the version is unknown", () => {
  assert.equal(joinMode({ version: "1.0.106-8" }), "options");
  assert.equal(joinMode({ version: "1.0.119-3" }), "sync");
  assert.equal(joinMode({ version: null }), "options");
  assert.equal(joinMode({ version: null, recorded: { optionsRefused: true } }), "sync");
  assert.equal(joinMode({ version: "1.0.106-8", recorded: { optionsRefused: true } }), "options");
});

function fakeJoin({ refuse = false } = {}) {
  const calls = [];
  const join = async (options) => {
    calls.push(options ?? null);
    if (refuse && options) throw REFUSAL;
    return { id: "session" };
  };
  return { join, calls };
}

test("an older runtime gets ug's providers and models in joinSession", async () => {
  const { join, calls } = fakeJoin();
  const providers = [{ name: "p", bearerTokenProvider: async () => "t" }];
  const joined = await joinWithModels(join, { providers, models: [{ id: "m" }], mode: "options" });
  assert.deepEqual(joined.session, { id: "session" });
  assert.equal(joined.models, "options");
  assert.deepEqual(calls, [{ providers, models: [{ id: "m" }] }]);
});

test("a refused joinSession is reported instead of thrown, and isn't tried again in the process", async () => {
  const { join, calls } = fakeJoin({ refuse: true });
  const joined = await joinWithModels(join, { providers: [{ name: "p" }], models: [{ id: "m" }], mode: "options" });
  assert.equal(joined.session, null);
  assert.equal(joined.models, "refused");
  assert.equal(joined.refused, "inference.models");
  assert.equal(calls.length, 1);
});

function fakeSession({ sync } = {}) {
  const syncs = [];
  return {
    syncs,
    session: {
      rpc: {
        provider: {
          sync: async (request) => {
            syncs.push(request);
            if (sync) return sync(request);
            return { models: [] };
          },
        },
      },
    },
  };
}

function jwt(expMs) {
  const part = (value) => Buffer.from(JSON.stringify(value)).toString("base64url");
  return `${part({ alg: "none" })}.${part({ exp: Math.floor(expMs / 1000) })}.sig`;
}

function fakeTimers() {
  const timers = [];
  return {
    timers,
    schedule: (fn, ms) => {
      const timer = { fn, ms, cancelled: false };
      timers.push(timer);
      return timer;
    },
    cancel: (timer) => {
      if (timer) timer.cancelled = true;
    },
    live: () => timers.filter((timer) => !timer.cancelled),
  };
}

test("a runtime from 1.0.119 on joins without models and syncs ug's providers with a bearer token", async () => {
  const { join, calls } = fakeJoin({ refuse: true });
  const { session, syncs } = fakeSession();
  const now = 1_000_000;
  const token = jwt(now + 3_600_000);
  const timers = fakeTimers();
  const joined = await joinWithModels(async (options) => (await join(options), session), {
    providers: [{ name: "p", baseUrl: "https://ws/p", headers: { h: "1" }, bearerTokenProvider: async () => "unused" }],
    models: [{ id: "m", provider: "p" }],
    mode: "sync",
    token: async () => token,
    now: () => now,
    ...timers,
  });
  assert.equal(joined.models, "synced");
  assert.deepEqual(calls, [null]);
  assert.deepEqual(syncs, [
    { providers: [{ name: "p", baseUrl: "https://ws/p", headers: { h: "1" }, bearerToken: token }], models: [{ id: "m", provider: "p" }] },
  ]);
  const [next] = timers.live();
  assert.equal(next.ms, 3_600_000 - REFRESH_MARGIN_MS);
});

test("the sync runs again with a new token before the old one expires and after a rejection", async () => {
  const { session, syncs } = fakeSession();
  const now = 1_000_000;
  const tokens = [jwt(now + 600_000), jwt(now + 1_200_000), jwt(now + 1_800_000)];
  const invalidated = [];
  const timers = fakeTimers();
  const joined = await joinWithModels(async () => session, {
    providers: [{ name: "p", baseUrl: "u" }],
    models: [{ id: "m", provider: "p" }],
    mode: "sync",
    token: async () => tokens[syncs.length],
    invalidate: (rejected) => invalidated.push(rejected),
    now: () => now,
    ...timers,
  });
  await timers.live()[0].fn();
  assert.deepEqual(invalidated, [tokens[0]]);
  assert.equal(syncs[1].providers[0].bearerToken, tokens[1]);
  assert.equal(await joined.sync.refresh("rejected"), true);
  assert.equal(syncs[2].providers[0].bearerToken, tokens[2]);
  assert.equal(timers.live().length, 1);
});

test("a first sync without a Databricks token keeps the session's models pending and syncs them once there is one", async () => {
  const { session, syncs } = fakeSession();
  const timers = fakeTimers();
  let signedIn = false;
  let synced = 0;
  const joined = await joinWithModels(async () => session, {
    providers: [{ name: "p", baseUrl: "u" }],
    models: [{ id: "m", provider: "p" }],
    mode: "sync",
    token: async () => {
      if (!signedIn) throw new Error("ug auth-token failed: not logged in");
      return "t";
    },
    onSynced: () => synced++,
    ...timers,
  });
  assert.equal(joined.models, "no_token");
  assert.equal(syncs.length, 0);
  const [retry] = timers.live();
  assert.equal(retry.ms, RETRY_MS);
  assert.equal(await retry.fn(), false);
  assert.equal(synced, 0);

  signedIn = true;
  assert.equal(await timers.live()[0].fn(), true);
  assert.equal(syncs[0].providers[0].bearerToken, "t");
  assert.equal(synced, 1);
});

test("a runtime that refuses the sync too reports the models refused", async () => {
  const refusal = new Error("Session option 'inference.providers' is not available to extension connections.");
  const { session } = fakeSession({
    sync: () => {
      throw refusal;
    },
  });
  const timers = fakeTimers();
  const joined = await joinWithModels(async () => session, {
    providers: [{ name: "p", baseUrl: "u" }],
    models: [{ id: "m", provider: "p" }],
    mode: "sync",
    token: async () => "t",
    ...timers,
  });
  assert.equal(joined.models, "refused");
  assert.equal(joined.refused, "inference.providers");
  assert.equal(timers.live().length, 0);

  const bare = await joinWithModels(async () => ({ rpc: {} }), {
    providers: [{ name: "p", baseUrl: "u" }],
    models: [],
    mode: "sync",
    token: async () => "t",
    ...timers,
  });
  assert.equal(bare.models, "refused");
  assert.equal(bare.refused, "session.provider.sync");
});

test("with nothing to serve the session is joined without options on any runtime", async () => {
  const { join, calls } = fakeJoin({ refuse: true });
  const joined = await joinWithModels(join, { providers: [], models: [], mode: "options" });
  assert.equal(joined.models, "none");
  assert.deepEqual(calls, [null]);
});

test("a joinSession failure that isn't a refusal still throws", async () => {
  const join = async () => {
    throw new Error("connection closed");
  };
  await assert.rejects(joinWithModels(join, { providers: [{ name: "p" }], models: [], mode: "options" }), /connection closed/);
});

test("the runtime state round-trips, and an unreadable one reads as none", () => {
  const dir = mkdtempSync(join(tmpdir(), "ug-copilot-state-"));
  assert.equal(readRuntimeState(dir), null);
  writeRuntimeState(dir, { models: "refused", refused: ["inference.models"] });
  assert.deepEqual(readRuntimeState(dir), { models: "refused", refused: ["inference.models"] });
  writeFileSync(join(dir, RUNTIME_STATE_FILE), "[]");
  assert.equal(readRuntimeState(dir), null);
});

test("a lock whose owner has exited is taken over at once; a live owner's is not", () => {
  const dir = mkdtempSync(join(tmpdir(), "ug-copilot-lock-"));
  const lock = join(dir, LOCK_FILE);
  const other = process.pid + 1;
  writeFileSync(lock, `${other}-dead`);
  const release = tryLock(lock, Date.now, { alive: (pid) => pid !== other });
  assert.ok(release);
  release();

  writeFileSync(lock, `ug-${other}-live`);
  assert.equal(tryLock(lock, Date.now, { alive: () => true }), null);
  writeFileSync(lock, `ug-${other}-gone`);
  assert.ok(tryLock(lock, Date.now, { alive: () => false }));
});

test("releaseHeldLocks frees every lock this process still holds", () => {
  const dir = mkdtempSync(join(tmpdir(), "ug-copilot-lock-"));
  const lock = join(dir, LOCK_FILE);
  assert.ok(tryLock(lock, Date.now));
  releaseHeldLocks();
  assert.equal(existsSync(lock), false);
});

test("a first sync that fails without a refusal is retried, not reported as refused", async () => {
  const { session } = fakeSession({ sync: () => new Promise(() => {}) });
  const timers = fakeTimers();
  const joined = await joinWithModels(async () => session, {
    providers: [{ name: "p", baseUrl: "u" }],
    models: [{ id: "m", provider: "p" }],
    mode: "sync",
    token: async () => "t",
    timeoutMs: 10,
    ...timers,
  });
  assert.equal(joined.models, "sync_failed");
  assert.match(joined.error, /no answer/);
  assert.equal(timers.live()[0].ms, RETRY_MS);
});

test("a rejection while a sync is still using the old token syncs once more after it", async () => {
  const now = 1_000_000;
  let release;
  const gate = new Promise((resolve) => (release = resolve));
  const { session, syncs } = fakeSession({ sync: () => (syncs.length === 2 ? gate : { models: [] }) });
  const tokens = [jwt(now + 600_000), jwt(now + 700_000), jwt(now + 800_000)];
  const timers = fakeTimers();
  const joined = await joinWithModels(async () => session, {
    providers: [{ name: "p", baseUrl: "u" }],
    models: [{ id: "m", provider: "p" }],
    mode: "sync",
    token: async () => tokens[syncs.length],
    now: () => now,
    ...timers,
  });
  const expiry = timers.live()[0].fn();
  await new Promise((resolve) => setImmediate(resolve));
  const rejected = joined.sync.refresh("rejected");
  const again = joined.sync.refresh("rejected");
  release({ models: [] });
  assert.equal(await expiry, true);
  assert.equal(await rejected, true);
  assert.equal(await again, true);
  assert.deepEqual(syncs.map((sync) => sync.providers[0].bearerToken), tokens);
  assert.equal(await joined.sync.refresh("rejected"), true);
  assert.equal(syncs.length, 3);
});

test("a token that expires before the resync floor is synced again by its expiry", async () => {
  const { session } = fakeSession();
  const now = 1_000_000;
  const timers = fakeTimers();
  await joinWithModels(async () => session, {
    providers: [{ name: "p", baseUrl: "u" }],
    models: [{ id: "m", provider: "p" }],
    mode: "sync",
    token: async () => jwt(now + MIN_RESYNC_MS / 2),
    now: () => now,
    ...timers,
  });
  assert.equal(timers.live()[0].ms, MIN_RESYNC_MS / 2);
});

test("a token that has already expired is not synced again in a tight loop", async () => {
  const { session } = fakeSession();
  const now = 1_000_000;
  const timers = fakeTimers();
  await joinWithModels(async () => session, {
    providers: [{ name: "p", baseUrl: "u" }],
    models: [{ id: "m", provider: "p" }],
    mode: "sync",
    token: async () => jwt(now - 1_000),
    now: () => now,
    ...timers,
  });
  assert.equal(timers.live()[0].ms, MIN_EXPIRY_RESYNC_MS);
});

test("a rejection of the token an earlier rejection brought in is told apart", async () => {
  const { session } = fakeSession();
  let now = 1_000_000;
  const timers = fakeTimers();
  const joined = await joinWithModels(async () => session, {
    providers: [{ name: "p", baseUrl: "u" }],
    models: [{ id: "m", provider: "p" }],
    mode: "sync",
    token: async () => jwt(now + 3_600_000),
    now: () => now,
    ...timers,
  });
  assert.equal(await joined.sync.refresh("rejected"), true);
  assert.equal(joined.sync.rejectedAgain, false);
  // Another event of the same failure, within the grace, keeps the answer.
  assert.equal(await joined.sync.refresh("rejected"), true);
  assert.equal(joined.sync.rejectedAgain, false);

  now += REJECTED_GRACE_MS;
  assert.equal(await joined.sync.refresh("rejected"), true);
  assert.equal(joined.sync.rejectedAgain, true);
  now += REJECTED_GRACE_MS;
  await timers.live()[0].fn();
  assert.equal(joined.sync.rejectedAgain, false);
});
