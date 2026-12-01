/** Offline checks against the actual pinned Pi SDK and bundled driver. */
import test from "node:test";
import assert from "node:assert/strict";
import { pathToFileURL } from "node:url";
import { createServer } from "node:http";
import { PassThrough } from "node:stream";
import { mkdtempSync, readFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";

assert.ok(process.env.PAPERS_PI_DIRECTORY, "Set PAPERS_PI_DIRECTORY to the installed pinned Pi directory");
const directory = resolve(process.env.PAPERS_PI_DIRECTORY);
function sdkEntry(name) {
  const root = join(directory, "node_modules", name);
  const metadata = JSON.parse(readFileSync(join(root, "package.json"), "utf8"));
  return pathToFileURL(join(root, metadata.exports["."].import));
}
const { SettingsManager } = await import(sdkEntry("@earendil-works/pi-coding-agent"));
const { retryDelayMs } = await import(sdkEntry("@earendil-works/pi-ai"));
const { run } = await import(pathToFileURL(join(directory, "driver.mjs")));

async function throttledAttempt(t, wallSeconds) {
  let calls = 0;
  const server = createServer(async (request, response) => {
    for await (const _chunk of request) { /* Drain the request before replying. */ }
    calls++;
    response.writeHead(429, { "Content-Type": "application/json" });
    response.end(JSON.stringify({ error: {
      message: "Too many requests; rate limit exceeded", type: "rate_limit_error",
      param: null, code: "rate_limit_exceeded",
    } }));
  });
  await new Promise(resolve => server.listen(0, "127.0.0.1", resolve));
  t.after(() => { server.closeAllConnections(); server.close(); });
  const sessionDir = mkdtempSync(join(tmpdir(), "paper-pi-retry-"));
  t.after(() => rmSync(sessionDir, { recursive: true, force: true }));
  const input = new PassThrough();
  const output = new PassThrough();
  t.after(() => { input.destroy(); output.destroy(); });
  const messages = [];
  let buffer = "";
  output.on("data", chunk => {
    buffer += chunk;
    let end;
    while ((end = buffer.indexOf("\n")) >= 0) {
      messages.push(JSON.parse(buffer.slice(0, end)));
      buffer = buffer.slice(end + 1);
    }
  });
  const previousKey = process.env.PAPERS_PI_RETRY_TEST_KEY;
  process.env.PAPERS_PI_RETRY_TEST_KEY = "fake-offline-key";
  t.after(() => {
    if (previousKey === undefined) delete process.env.PAPERS_PI_RETRY_TEST_KEY;
    else process.env.PAPERS_PI_RETRY_TEST_KEY = previousKey;
  });
  const result = await run({
    provider: "openai", model: "gpt-6-luna", reasoning: "high",
    base_url: `http://127.0.0.1:${server.address().port}/v1`,
    api_key_env: "PAPERS_PI_RETRY_TEST_KEY", session_dir: sessionDir,
    prompt: "Offline retry fixture; do not execute tools.",
    budget: { wall_seconds: wallSeconds, output_tokens: 8192, per_request_output_tokens: 32 },
  }, { input, output });
  return { result, messages, calls };
}

test("upstream retry policy is capped and stops after eight retries", async t => {
  const original = SettingsManager.prototype.getRetrySettings;
  const observed = [];
  t.mock.method(SettingsManager.prototype, "getRetrySettings", function () {
    const policy = original.call(this);
    observed.push(policy);
    // Exercise all retry attempts without making the offline suite wait minutes.
    return { ...policy, baseDelayMs: 1, maxAgentDelayMs: 1 };
  });
  const { result, calls } = await throttledAttempt(t, 15);
  assert.ok(observed.length > 0);
  for (const policy of observed) {
    assert.equal(policy.enabled, true);
    assert.equal(policy.maxRetries, 8);
    assert.deepEqual(Array.from({ length: 8 }, (_, i) => retryDelayMs(policy, i + 1)),
      [5000, 10000, 20000, 40000, 60000, 60000, 60000, 60000]);
  }
  assert.equal(calls, 9); // Initial request plus eight retries.
  assert.equal(result.status, "error");
  assert.equal(result.requests, calls);
  assert.equal(result.charged_output_tokens, 32 * calls);
  assert.equal(result.usage.output_tokens, 0); // No invented provider usage.
});

test("the original attempt deadline interrupts minute-scale retry backoff", async t => {
  const { result, messages, calls } = await throttledAttempt(t, 1);
  const retry = messages.find(message => message.event?.type === "auto_retry_start");
  assert.ok(retry, "the fake throttle must enter retry backoff");
  assert.equal(retry.event.delayMs, 5000);
  assert.equal(retry.event.maxAttempts, 8);
  assert.equal(calls, 1);
  assert.equal(result.requests, 1);
  assert.equal(result.status, "time_limit");
  assert.equal(result.charged_output_tokens, 32);
});
