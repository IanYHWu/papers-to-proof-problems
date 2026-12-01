import test from "node:test";
import assert from "node:assert/strict";
import { PassThrough } from "node:stream";
import { createServer } from "node:http";
import { mkdtempSync, readFileSync, readdirSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { BudgetMeter, NoticeLedger, ToolBridge, bridgeTools, compactEvent, modelConfig, meteredStream, run, wireOutputLimit } from "./driver.mjs";

test("notice ledger replays each notice after its anchor and refreshes a retried context", () => {
  const texts = messages => messages.map(message => message.content[0].text);
  const text = (role, value, timestamp, extra = {}) => ({ role, content: [{ type: "text", text: value }], timestamp, ...extra });
  const ledger = new NoticeLedger();
  const prompt = text("user", "task", 1);
  const first = ledger.extend([prompt], "notice one", 10);
  assert.deepEqual(texts(first.messages), ["task", "notice one"]);
  assert.equal(first.replayed, 0);
  // A retry repeats the same context: its unanswered notice is refreshed, never stacked.
  const retry = ledger.extend([structuredClone(prompt)], "notice retry", 11);
  assert.deepEqual(texts(retry.messages), ["task", "notice retry"]);
  assert.equal(retry.replayed, 0);
  const answer = text("assistant", "call", 12);
  const tool = text("toolResult", "out", 13, { toolCallId: "call_1" });
  // Anchors are message content, so rebuilt message objects still carry their notice.
  const second = ledger.extend([structuredClone(prompt), answer, tool], "notice two", 14);
  assert.deepEqual(second.messages.slice(0, retry.messages.length), retry.messages);
  assert.deepEqual(texts(second.messages), ["task", "notice retry", "call", "out", "notice two"]);
  assert.equal(second.replayed, 1);
  // Compaction removes summarized anchors and their notices; kept messages keep theirs.
  const later = [text("assistant", "call 2", 15), text("toolResult", "out 2", 16, { toolCallId: "call_2" })];
  const compacted = ledger.extend([text("user", "summary", 17), tool, ...later], "notice three", 18);
  assert.deepEqual(texts(compacted.messages), ["summary", "out", "notice two", "call 2", "out 2", "notice three"]);
  assert.equal(compacted.replayed, 1);
});

test("private evaluator is explicit and bridges only the candidate path", async () => {
  const seen = [];
  const bridge = { request: (...args) => { seen.push(args); return { content: [] }; } };
  assert.deepEqual(bridgeTools(bridge).map(tool => tool.name).sort(), ["bash", "edit", "read", "write"]);
  const tools = bridgeTools(bridge, true);
  assert.deepEqual(tools.map(tool => tool.name).sort(), ["bash", "edit", "evaluate", "read", "write"]);
  const evaluate = tools.find(tool => tool.name === "evaluate");
  assert.deepEqual(Object.keys(evaluate.parameters.properties), ["submission_path"]);
  assert.equal(evaluate.parameters.additionalProperties, false);
  await evaluate.execute("candidate", { submission_path: "solution.json" }, undefined);
  assert.deepEqual(seen, [["candidate", "evaluate", { submission_path: "solution.json" }, undefined]]);
});

test("authoring exposes only staged file tools and explicit research tools", async () => {
  const seen = [];
  const bridge = { request: (...args) => { seen.push(args); return { content: [] }; } };
  const tools = bridgeTools(bridge, false, true);
  assert.deepEqual(tools.map(tool => tool.name).sort(), ["bash", "edit", "fetch_url", "read", "web_search", "write"]);
  assert.ok(!tools.some(tool => tool.name === "evaluate"));
  const search = tools.find(tool => tool.name === "web_search");
  const fetch = tools.find(tool => tool.name === "fetch_url");
  assert.deepEqual(Object.keys(search.parameters.properties), ["query"]);
  assert.deepEqual(Object.keys(fetch.parameters.properties), ["url", "save_as"]);
  assert.equal(search.parameters.additionalProperties, false);
  assert.equal(fetch.parameters.additionalProperties, false);
  await search.execute("search", { query: "primary source" }, undefined);
  await fetch.execute("fetch", { url: "https://example.org/paper.pdf", save_as: "paper.pdf" }, undefined);
  assert.deepEqual(seen, [
    ["search", "web_search", { query: "primary source" }, undefined],
    ["fetch", "fetch_url", { url: "https://example.org/paper.pdf", save_as: "paper.pdf" }, undefined],
  ]);
  assert.deepEqual(bridgeTools(bridge, false, false).map(tool => tool.name).sort(), ["bash", "edit", "read", "write"]);
  assert.deepEqual(bridgeTools(bridge, true, false).map(tool => tool.name).sort(), ["bash", "edit", "evaluate", "read", "write"]);
  assert.throws(() => bridgeTools(bridge, true, true), /cannot be combined/);
});

test("meter uses completed totals once, keeps reasoning inclusive, and caps the next call", async () => {
  let now = 100;
  const meter = new BudgetMeter({ wall_seconds: 10, output_tokens: 40, per_request_output_tokens: 32 }, () => now);
  const response = { usage: { input: 19, output: 17, reasoning: 11, cacheRead: 8, cacheWrite: 3 } };
  const source = {
    async *[Symbol.asyncIterator]() {
      yield { type: "text_delta", partial: { usage: { output: 5 } } };
      yield { type: "text_delta", partial: { usage: { output: 12 } } };
      yield { type: "done", message: response };
    },
    result: async () => response,
  };
  const stream = meteredStream(source, message => meter.record(message.usage));
  for await (const _event of stream) { /* Consume the same final response via both APIs. */ }
  await stream.result();
  assert.deepEqual(meter.usage, { output_tokens: 17, input_tokens: 19, cache_read_tokens: 8, cache_write_tokens: 3 });
  assert.equal(meter.nextRequestLimit(100), 23);
  // A summary is another request, independent of the mutable session history.
  await meteredStream({ result: async () => ({ usage: { output: 23 } }) }, message => meter.record(message.usage)).result();
  assert.equal(meter.status(), "token_limit");
  now += 10001;
  assert.equal(meter.status(), "time_limit");
  assert.match(meter.notice(), /Finalize and save/);
});

test("model profiles preserve native xhigh and reject incompatible effort/API", () => {
  const qwen = modelConfig({ model: "Qwen/Qwen3.8-27B", reasoning: "xhigh", base_url: "http://127.0.0.1:8000/v1" });
  assert.equal(qwen.thinkingLevelMap.xhigh, "xhigh");
  assert.equal(qwen.api, "openai-completions");
  assert.equal(modelConfig({ model: "gpt-6-luna", reasoning: "high" }).api, "openai-responses");
  assert.throws(() => modelConfig({ model: "gpt-6-luna", reasoning: "xhigh" }), /requires reasoning high/);
  assert.throws(() => modelConfig({ model: "gpt-6-luna", reasoning: "high", api: "openai-completions" }), /API/);
  assert.throws(() => modelConfig({ model: "gpt-6-luna", reasoning: "high", base_url: "https://key@example.com" }), /credentials/);
  assert.throws(() => modelConfig({ model: "gpt-6-luna", reasoning: "high", thinking_level_map: { high: "low" } }), /cannot be changed/);
});

test("adapter budgets accept future experiment limits and reject unsafe token integers", () => {
  const meter = new BudgetMeter({ wall_seconds: 7200, output_tokens: 5000000, per_request_output_tokens: 65536 });
  assert.equal(meter.nextRequestLimit(131072), 65536);
  assert.throws(() => new BudgetMeter({ output_tokens: Number.MAX_SAFE_INTEGER + 1 }), /safe integers/);
  assert.throws(() => new BudgetMeter({ per_request_output_tokens: 1.5 }), /safe integers/);
  assert.match(new BudgetMeter({ evaluation_artifact_bytes: 67108864 }).notice(), /67108864 bytes.*unavailable/);
  assert.throws(() => new BudgetMeter({ evaluation_artifact_bytes: 67108865 }), /feedback storage budget/);
});

test("unknown failed output keeps the full reservation charged across retries", async () => {
  const meter = new BudgetMeter({ output_tokens: 50, per_request_output_tokens: 32 });
  const first = meter.reserve(meter.nextRequestLimit(100));
  assert.equal(meter.remainingTokens(), 18);
  meter.settle(first, { output: 0 }, { failed: true });
  meter.settle(first, { output: 0 }, { failed: true });
  assert.equal(meter.chargedOutputTokens, 32);
  assert.equal(meter.usage.output_tokens, 0);
  assert.equal(meter.unreportedRequests, 1);
  assert.equal(meter.nextRequestLimit(100), 18);
  const retry = meter.reserve(18);
  const source = { async *[Symbol.asyncIterator]() { throw new Error("stream dropped"); } };
  const stream = meteredStream(source, response => meter.settle(retry, response?.usage, { failed: true }));
  await assert.rejects(async () => { for await (const _event of stream) { /* no terminal event */ } }, /stream dropped/);
  assert.equal(meter.status(), "token_limit");
  assert.equal(meter.reservedOutputTokens, 0);
  assert.deepEqual(meter.accounting(), { charged_output_tokens: 50, unreported_requests: 2 });
});

test("wire output caps retain provider context clamps and reject invalid limits", () => {
  assert.equal(wireOutputLimit(100, 32768), 100);
  assert.equal(wireOutputLimit(32768, 10), 10);
  for (const invalid of [undefined, 0, -1, 1.5, Infinity, NaN, Number.MAX_SAFE_INTEGER + 1]) {
    assert.throws(() => wireOutputLimit(invalid, 100), /Invalid/);
    assert.throws(() => wireOutputLimit(100, invalid), /Invalid/);
  }
});

test("generic models require an explicit protocol and supported reasoning map", () => {
  const config = { provider: "future", model: "future-model", api: "openai-completions", reasoning: "xhigh", thinking_level_map: { xhigh: "deep" }, base_url: "http://127.0.0.1:8000/v1", max_output_tokens: 65536 };
  const model = modelConfig(config);
  assert.equal(model.thinkingLevelMap.xhigh, "deep");
  assert.equal(model.maxTokens, 65536);
  assert.equal(model.api, "openai-completions");
  assert.equal(modelConfig({ ...config, api: "openai-responses" }).api, "openai-responses");
  assert.throws(() => modelConfig({ model: "future-model", reasoning: "high" }), /require explicit/);
  assert.throws(() => modelConfig({ ...config, api: "unknown" }), /Unsupported model API/);
  assert.throws(() => modelConfig({ ...config, thinking_level_map: { xhigh: null } }), /explicit supported/);
  assert.throws(() => modelConfig({ ...config, thinking_level_map: { high: "high" } }), /explicit supported/);
});

test("screen profiles retain Luna medium and Gemini native medium without catalog discovery", () => {
  assert.equal(modelConfig({ model: "gpt-6-luna", reasoning: "medium", thinking_level_map: { medium: "medium" } }).thinkingLevelMap.medium, "medium");
  const config = { provider: "google", model: "gemini-4-argon", api: "google-generative-ai", reasoning: "medium", thinking_level_map: { medium: "medium" }, base_url: "https://generativelanguage.googleapis.com/v1beta" };
  assert.equal(modelConfig(config).api, "google-generative-ai");
  assert.throws(() => modelConfig({ ...config, thinking_level_map: { medium: "high" } }), /native discrete/);
});

test("stream event serialization retains deltas and tool identity without cumulative snapshots", () => {
  const usage = { input: 3, output: 5 };
  const message = { role: "assistant", usage, content: [{ type: "text", text: "growing response" }] };
  const event = { type: "message_update", message, assistantMessageEvent: { type: "text_delta", delta: "response", contentIndex: 0, partial: message } };
  assert.deepEqual(compactEvent(event), { type: "message_update", usage, assistantMessageEvent: { type: "text_delta", delta: "response", contentIndex: 0 } });
  const tool = { ...message, content: [{ type: "toolCall", id: "call_id", name: "read", arguments: {} }] };
  assert.deepEqual(compactEvent({ type: "message_update", message: tool, assistantMessageEvent: { type: "toolcall_start", contentIndex: 0, partial: tool } }).assistantMessageEvent, { type: "toolcall_start", contentIndex: 0, id: "call_id", toolName: "read" });
  const end = { type: "message_end", message };
  assert.equal(compactEvent(end), end);
  assert.deepEqual(compactEvent({ type: "agent_end", messages: [message], willRetry: false }), { type: "agent_end", willRetry: false });
  assert.deepEqual(compactEvent({ type: "turn_end", message, toolResults: [{ content: "large tool output" }] }), { type: "turn_end" });
  const giant = { ...message, content: [{ type: "text", text: "x".repeat(4 * 1024 * 1024 + 1) }] };
  assert.ok(JSON.stringify(compactEvent({ type: "agent_end", messages: [giant], willRetry: false })).length < 128);
  assert.ok(JSON.stringify(compactEvent({ type: "turn_end", message: giant, toolResults: [giant] })).length < 128);
});

test("bridge reports tool errors and clears pending tools on abort", async () => {
  const abort = new AbortController();
  const emitted = [];
  const bridge = new ToolBridge(message => emitted.push(message), abort.signal);
  const failed = bridge.request("bad", "edit", { path: "x", oldText: "a", newText: "b" });
  bridge.receive({ id: "bad", isError: true, result: { content: [{ type: "text", text: "No unique match" }] } });
  await assert.rejects(failed, /No unique match/);
  const pending = bridge.request("wait", "bash", { command: "sleep 100" });
  abort.abort();
  await assert.rejects(pending, /aborted/);
  assert.equal(bridge.pending.size, 0);
  assert.equal(emitted.length, 2);
});

async function mockAttempt(t, respond, options = {}) {
  const payloads = [];
  const server = createServer(async (request, response) => {
    let body = "";
    for await (const chunk of request) body += chunk;
    const payload = JSON.parse(body);
    payloads.push({ path: request.url, payload });
    response.writeHead(200, { "Content-Type": "text/event-stream" });
    await respond(payload, response, payloads.length);
  });
  await new Promise(resolve => server.listen(0, "127.0.0.1", resolve));
  t.after(() => server.close());
  const directory = mkdtempSync(join(tmpdir(), "pi-driver-test-"));
  t.after(() => rmSync(directory, { recursive: true, force: true }));
  const input = new PassThrough();
  const output = new PassThrough();
  const messages = [];
  let buffer = "";
  output.on("data", chunk => {
    buffer += chunk;
    let newline;
    while ((newline = buffer.indexOf("\n")) >= 0) {
      const message = JSON.parse(buffer.slice(0, newline));
      buffer = buffer.slice(newline + 1);
      messages.push(message);
      if (message.kind === "tool_request") {
        const toolResult = options.toolResult?.(message) ?? {
          result: { content: [{ type: "text", text: options.toolText ?? "fixture contents" }] },
          isError: options.toolError ?? false,
        };
        input.write(JSON.stringify({ kind: "tool_result", id: message.id, ...toolResult }) + "\n");
      }
    }
  });
  process.env.PI_DRIVER_TEST_KEY = "fake-key-for-offline-tests";
  const config = {
    provider: "local", model: "Qwen/Qwen3.8-27B", reasoning: "xhigh",
    base_url: `http://127.0.0.1:${server.address().port}/v1`, api_key_env: "PI_DRIVER_TEST_KEY",
    session_dir: directory, prompt: "Offline protocol fixture: inspect the supplied file.",
    budget: { wall_seconds: options.wallSeconds ?? 15, output_tokens: options.tokens ?? 80, per_request_output_tokens: options.requestTokens ?? 32 },
    ...options.config,
  };
  const result = await run(config, { input, output });
  input.destroy();
  output.destroy();
  return { result, payloads, messages, directory };
}

function completion(response, delta, usage, finishReason = "stop") {
  response.write(`data: ${JSON.stringify({ id: "chat-test", object: "chat.completion.chunk", created: 1, model: "Qwen/Qwen3.8-27B", choices: [{ index: 0, delta, finish_reason: null }] })}\n\n`);
  response.write(`data: ${JSON.stringify({ id: "chat-test", object: "chat.completion.chunk", created: 1, model: "Qwen/Qwen3.8-27B", choices: [{ index: 0, delta: {}, finish_reason: finishReason }], usage })}\n\n`);
  response.end("data: [DONE]\n\n");
}

test("authoring and private evaluation reject before any provider request", async t => {
  await assert.rejects(() => mockAttempt(t, async () => assert.fail("Provider must not be contacted"), {
    config: { authoring: true, private_evaluation: true },
  }), /Authoring cannot access evaluated task tools/);
});

test("real SDK authoring returns visible final text and charges hosted search reasoning once", async t => {
  const finalText = '{"decision":"revise","source":"https://example.org/paper"}';
  const calls = [
    ["web_search", { query: "primary source evidence" }],
    ["fetch_url", { url: "https://example.org/paper", save_as: "paper.txt" }],
  ];
  const { result, payloads, messages, directory } = await mockAttempt(t, async (_payload, response, call) => {
    if (call === 1) completion(response, {
      role: "assistant", content: "Inspecting the evidence first.",
      tool_calls: calls.map(([name, args], index) => ({ index, id: `authoring_${index}`, type: "function", function: { name, arguments: JSON.stringify(args) } })),
    }, { prompt_tokens: 20, completion_tokens: 9, completion_tokens_details: { reasoning_tokens: 4 } }, "tool_calls");
    else completion(response, { role: "assistant", reasoning_content: "Private reasoning is not the stage result.", content: finalText },
      { prompt_tokens: 30, completion_tokens: 12, completion_tokens_details: { reasoning_tokens: 7 } });
  }, { tokens: 50, config: { authoring: true }, toolResult: message => ({ result: {
    content: [{ type: "text", text: "SOURCE BODY: evidence, not assistant output" }],
    ...(message.tool === "web_search" ? { details: { provider_usage: {
      input_tokens: 19, cached_input_tokens: 3, output_tokens: 17, reasoning_tokens: 11,
    } } } : {}),
  } }) });
  assert.equal(result.status, "completed", JSON.stringify(result));
  assert.equal(result.final_text, finalText);
  assert.equal(messages.at(-1).final_text, finalText);
  assert.deepEqual(result.usage, { output_tokens: 38, input_tokens: 66, cache_read_tokens: 3, cache_write_tokens: 0 });
  assert.equal(result.charged_output_tokens, 38);
  assert.equal(result.unreported_requests, 0);
  assert.equal(result.requests, 3); // Two session requests and one hosted search.
  assert.deepEqual(payloads.map(({ payload }) => payload.max_tokens), [32, 24]);
  const actualTools = ["bash", "edit", "fetch_url", "read", "web_search", "write"];
  const effective = messages.find(message => message.event?.type === "effective_model").event;
  assert.deepEqual(effective.tools, actualTools);
  assert.match(effective.system_prompt, /private pipeline authoring stage/);
  for (const { payload } of payloads) {
    assert.deepEqual(payload.tools.map(tool => tool.function.name).sort(), actualTools);
    assert.ok(!JSON.stringify(payload.tools).includes('"evaluate"'));
  }
  assert.deepEqual(messages.filter(message => message.kind === "tool_request").map(message => [message.tool, message.arguments]), [
    ["web_search", { query: calls[0][1].query, max_output_tokens: 32 }], calls[1],
  ]);
  const auxiliary = messages.filter(message => message.event?.type === "request_budget" && message.event.source === "web_search");
  assert.equal(auxiliary.length, 1);
  assert.equal(auxiliary[0].event.max_output_tokens, 32);
  assert.equal(auxiliary[0].event.request, 2);
  const persisted = JSON.parse(readFileSync(join(directory, "meter.json")));
  assert.equal(persisted.usage.output_tokens, 38);
  assert.equal(persisted.charged_output_tokens, 38);
});

for (const badUsage of [undefined, { input_tokens: 5, cached_input_tokens: 0, output_tokens: 22 }]) {
  test(`authoring search ${badUsage ? "out-of-reservation" : "unknown"} usage keeps full shared reservation charged`, async t => {
    const { result, payloads, messages } = await mockAttempt(t, async (_payload, response, call) => {
      assert.equal(call, 1, "Search exhaustion must prevent another session request");
      completion(response, { role: "assistant", tool_calls: [{ index: 0, id: "unknown_search", type: "function",
        function: { name: "web_search", arguments: '{"query":"bounded evidence"}' } }] },
      { prompt_tokens: 10, completion_tokens: 9, completion_tokens_details: { reasoning_tokens: 4 } }, "tool_calls");
    }, { tokens: 30, config: { authoring: true }, toolResult: () => ({ result: {
      content: [{ type: "text", text: "Unmetered search text must not create uncharged output." }],
      ...(badUsage ? { details: { provider_usage: badUsage } } : {}),
    } }) });
    assert.equal(result.status, "token_limit", JSON.stringify(result));
    assert.equal(result.usage.output_tokens, 9);
    assert.equal(result.charged_output_tokens, 30);
    assert.equal(result.unreported_requests, 1);
    assert.equal(result.requests, 2);
    assert.equal(payloads.length, 1);
    const search = messages.find(message => message.kind === "tool_request");
    assert.equal(search.tool, "web_search");
    assert.equal(search.arguments.max_output_tokens, 21);
    const meters = messages.filter(message => message.event?.type === "usage_meter");
    assert.equal(meters.at(-1).event.charged_output_tokens, 30);
  });
}

test("opaque Pi sessions activate and bridge the evaluator tool", async t => {
  const feedback = { valid: true, raw_score: 42, score_direction: "minimize", status: "valid" };
  const { result, payloads, messages } = await mockAttempt(t, async (_payload, response, call) => {
    if (call === 1) completion(response, { role: "assistant", tool_calls: [{ index: 0, id: "evaluate_candidate", type: "function", function: { name: "evaluate", arguments: '{"submission_path":"candidate.json"}' } }] }, { prompt_tokens: 20, completion_tokens: 9 }, "tool_calls");
    else completion(response, { role: "assistant", content: "Candidate evaluated." }, { prompt_tokens: 30, completion_tokens: 12 });
  }, { config: { private_evaluation: true }, toolText: JSON.stringify(feedback) });
  assert.equal(result.status, "completed", JSON.stringify(result));
  assert.equal(Object.hasOwn(result, "final_text"), false);
  assert.deepEqual(messages.find(message => message.event?.type === "effective_model").event.tools,
    ["bash", "edit", "evaluate", "read", "write"]);
  assert.deepEqual(messages.filter(message => message.kind === "tool_request").map(message => [message.tool, message.arguments]),
    [["evaluate", { submission_path: "candidate.json" }]]);
  for (const { payload } of payloads) {
    assert.deepEqual(payload.tools.map(tool => tool.function.name).sort(), ["bash", "edit", "evaluate", "read", "write"]);
  }
});

test("Gemini native transport enforces medium and output cap and accounts thought tokens once", async t => {
  const { result, payloads, messages } = await mockAttempt(t, async (_payload, response, call) => {
    const parts = call === 1
      ? [{ functionCall: { id: "read_google_fixture", name: "read", args: { path: "/app/fixture.txt" } }, thoughtSignature: "dGVzdA==" }]
      : [{ text: "Private fixture reasoning", thought: true }, { text: "Fixture read successfully." }];
    response.end(`data: ${JSON.stringify({ candidates: [{ content: { role: "model", parts }, finishReason: "STOP" }], usageMetadata: { promptTokenCount: 20, candidatesTokenCount: 7, thoughtsTokenCount: 11, totalTokenCount: 38 } })}\n\n`);
  }, { config: { provider: "google", model: "gemini-4-argon", api: "google-generative-ai", reasoning: "medium", thinking_level_map: { medium: "medium" } } });
  assert.equal(result.status, "completed");
  assert.equal(result.usage.output_tokens, 36);
  assert.equal(result.charged_output_tokens, 36);
  assert.equal(result.unreported_requests, 0);
  assert.equal(payloads.length, 2);
  for (const { path, payload } of payloads) {
    assert.match(path, /models\/gemini-4-argon:streamGenerateContent/);
    assert.equal(payload.generationConfig.thinkingConfig.thinkingLevel, "MEDIUM");
    assert.equal(payload.generationConfig.maxOutputTokens, 32);
    assert.deepEqual(payload.tools[0].functionDeclarations.map(tool => tool.name).sort(), ["bash", "edit", "read", "write"]);
  }
  assert.equal(messages.filter(message => message.kind === "tool_request").length, 1);
  assert.equal(messages.find(message => message.event?.type === "effective_model").event.resource_discovery, false);
});

test("real Pi loop bridges tools and sends fresh native reasoning/budget on every request", async t => {
  const { result, payloads, messages, directory } = await mockAttempt(t, async (_payload, response, call) => {
    if (call === 1) completion(response, { role: "assistant", tool_calls: [{ index: 0, id: "read_fixture", type: "function", function: { name: "read", arguments: '{"path":"/app/fixture.txt"}' } }] }, { prompt_tokens: 20, completion_tokens: 9, completion_tokens_details: { reasoning_tokens: 4 } }, "tool_calls");
    else completion(response, { role: "assistant", content: "Fixture read successfully." }, { prompt_tokens: 30, completion_tokens: 12 });
  });
  assert.equal(result.status, "completed");
  assert.equal(Object.hasOwn(result, "final_text"), false);
  assert.equal(result.usage.output_tokens, 21);
  assert.equal(result.charged_output_tokens, 21);
  assert.equal(result.unreported_requests, 0);
  assert.equal(payloads.length, 2);
  assert.equal(payloads[0].path, "/v1/chat/completions");
  for (const { payload } of payloads) {
    assert.equal(payload.reasoning_effort, "xhigh");
    assert.deepEqual(payload.chat_template_kwargs, { reasoning_effort: "xhigh", enable_thinking: true });
    assert.equal(payload.max_tokens, 32);
    assert.deepEqual(payload.tools.map(tool => tool.function.name).sort(), ["bash", "edit", "read", "write"]);
    assert.match(JSON.stringify(payload.messages.at(-1)), /Harness budget/);
    assert.ok(!JSON.stringify(payload).includes(directory));
    assert.match(JSON.stringify(payload.messages), /<cwd>\\n\/app\\n<\/cwd>/);
  }
  assert.match(JSON.stringify(payloads[1].payload.messages.at(-1)), /71 output tokens/);
  assert.equal(messages.filter(message => message.kind === "tool_request").length, 1);
  assert.ok(messages.some(message => message.event?.type === "agent_settled"));
  assert.equal(messages.at(-1).kind, "result");
  const updates = messages.filter(message => message.event?.type === "message_update");
  assert.ok(updates.some(message => message.event.assistantMessageEvent.type === "text_delta"));
  for (const { event } of updates) {
    assert.ok(!Object.hasOwn(event, "message"));
    assert.ok(!Object.hasOwn(event.assistantMessageEvent, "partial"));
  }
  assert.ok(messages.some(message => message.event?.type === "message_end" && message.event.message.content.length));
  const completeMessages = messages.filter(message => message.event?.type === "message_end");
  assert.equal(completeMessages.filter(message => message.event.message.role === "assistant").length, 2);
  assert.equal(completeMessages.filter(message => message.event.message.role === "toolResult").length, 1);
  for (const { event } of messages.filter(message => ["agent_end", "turn_end"].includes(message.event?.type))) {
    assert.ok(!Object.hasOwn(event, "messages"));
    assert.ok(!Object.hasOwn(event, "message"));
    assert.ok(!Object.hasOwn(event, "toolResults"));
  }
  assert.equal(messages.find(message => message.event?.type === "effective_model").event.reasoning, "xhigh");
  assert.equal(JSON.parse(readFileSync(join(directory, "meter.json"))).usage.output_tokens, 21);
});

test("remaining output cap shrinks and exhaustion is a normal attempt result", async t => {
  const { result, payloads } = await mockAttempt(t, async (_payload, response, call) => {
    completion(response, call === 1 ? { role: "assistant", tool_calls: [{ index: 0, id: "r", type: "function", function: { name: "read", arguments: '{"path":"f"}' } }] } : { role: "assistant", content: "done" }, { prompt_tokens: 1, completion_tokens: call === 1 ? 15 : 5 }, call === 1 ? "tool_calls" : "stop");
  }, { tokens: 20 });
  assert.equal(result.status, "token_limit");
  assert.equal(result.usage.output_tokens, 20);
  assert.deepEqual(payloads.map(p => p.payload.max_tokens), [20, 5]);
});

test("native length at the full model cap resumes the same session and bridges a saved result", async t => {
  const { result, payloads, messages, directory } = await mockAttempt(t, async (_payload, response, call) => {
    if (call === 1) completion(response, { role: "assistant", reasoning_content: "Partial reasoning before truncation." }, { prompt_tokens: 20, completion_tokens: 32768, completion_tokens_details: { reasoning_tokens: 32768 } }, "length");
    else if (call === 2) completion(response, { role: "assistant", tool_calls: [{ index: 0, id: "save_after_length", type: "function", function: { name: "write", arguments: '{"path":"/app/solution.json","content":"fixture result"}' } }] }, { prompt_tokens: 30, completion_tokens: 9 }, "tool_calls");
    else completion(response, { role: "assistant", content: "Saved the required result." }, { prompt_tokens: 40, completion_tokens: 12 });
  }, { tokens: 100000, requestTokens: 32768 });
  assert.equal(result.status, "completed");
  assert.equal(payloads.length, 3);
  assert.equal(result.usage.output_tokens, 32789);
  assert.equal(result.charged_output_tokens, 32789);
  assert.equal(result.unreported_requests, 0);
  assert.match(JSON.stringify(payloads[1].payload.messages), /per-request output limit/);
  assert.match(JSON.stringify(payloads[1].payload.messages.at(-1)), /67232 output tokens remaining/);
  const nudges = messages.filter(m => m.event?.type === "truncation_continue");
  assert.equal(nudges.length, 1);
  assert.equal(nudges[0].event.after_request, 1);
  assert.equal(nudges[0].event.charged_output_tokens, 32768);
  assert.equal(nudges[0].event.remaining_output_tokens, 67232);
  assert.match(nudges[0].event.nudge, /Harness budget/);
  assert.deepEqual(messages.filter(m => m.kind === "tool_request").map(m => [m.tool, m.arguments]), [["write", { path: "/app/solution.json", content: "fixture result" }]]);
  assert.equal(messages.filter(m => m.event?.type === "agent_settled").length, 2);
  assert.equal(messages.filter(m => m.kind === "result").length, 1);
  assert.equal(JSON.parse(readFileSync(join(directory, "meter.json"))).usage.output_tokens, 32789);
});

test("repeated native truncations halt at the unchanged cumulative output budget", async t => {
  const { result, payloads, messages } = await mockAttempt(t, async (payload, response) => {
    completion(response, { role: "assistant", reasoning_content: "Still reasoning." }, { prompt_tokens: 1, completion_tokens: payload.max_tokens }, "length");
  }, { tokens: 32773, requestTokens: 32768 });
  assert.equal(result.status, "token_limit");
  assert.equal(result.usage.output_tokens, 32773);
  assert.equal(result.charged_output_tokens, 32773);
  assert.equal(payloads.length, 2);
  assert.deepEqual(payloads.map(p => p.payload.max_tokens), [32768, 5]);
  assert.equal(messages.filter(m => m.event?.type === "truncation_continue").length, 1);
});

test("a continued request still aborts at the original wall deadline", async t => {
  const { result, payloads, messages } = await mockAttempt(t, async (_payload, response, call) => {
    if (call === 1) completion(response, { role: "assistant", reasoning_content: "Partial." }, { prompt_tokens: 1, completion_tokens: 32768 }, "length");
    // Second stream remains open until the original attempt deadline cancels it.
  }, { tokens: 100000, requestTokens: 32768, wallSeconds: 0.5 });
  assert.equal(result.status, "time_limit");
  assert.equal(payloads.length, 2);
  assert.equal(result.usage.output_tokens, 32768);
  assert.ok(result.charged_output_tokens >= 32768);
  assert.ok(result.elapsed_seconds < 3);
  assert.equal(messages.filter(m => m.event?.type === "truncation_continue").length, 1);
});

test("normal final stop at the full per-request cap finishes without a continuation", async t => {
  const { result, payloads, messages } = await mockAttempt(t, async (_payload, response) => {
    completion(response, { role: "assistant", content: "Final answer." }, { prompt_tokens: 1, completion_tokens: 32768 }, "stop");
  }, { tokens: 100000, requestTokens: 32768 });
  assert.equal(result.status, "completed");
  assert.equal(payloads.length, 1);
  assert.ok(!messages.some(m => m.event?.type === "truncation_continue"));
});

test("compaction after truncation continuation remains charged to the original meter", async t => {
  const { result, payloads, messages } = await mockAttempt(t, async (_payload, response, call) => {
    if (call === 1) completion(response, { role: "assistant", reasoning_content: "Partial." }, { prompt_tokens: 1, completion_tokens: 32768 }, "length");
    else if (call === 2) completion(response, { role: "assistant", tool_calls: [{ index: 0, id: "large_after_length", type: "function", function: { name: "read", arguments: '{"path":"fixture"}' } }] }, { prompt_tokens: 1, completion_tokens: 15 }, "tool_calls");
    else completion(response, { role: "assistant", content: call === 3 ? "Final result." : "Fixture summary." }, { prompt_tokens: call === 3 ? 50000 : 20000, completion_tokens: call === 3 ? 2 : 20 });
  }, { tokens: 32910, requestTokens: 32768, toolText: "data ".repeat(20000), config: { context_window: 65536 } });
  assert.equal(result.status, "completed");
  // These two turns require two SDK summary calls, both charged once.
  assert.equal(result.usage.output_tokens, 32825);
  assert.equal(result.charged_output_tokens, 32825);
  assert.equal(payloads.length, 5);
  assert.deepEqual(payloads.map(p => p.payload.max_tokens), [32768, 142, 127, 125, 105]);
  assert.ok(messages.some(m => m.event?.type === "compaction_end"));
  assert.equal(messages.filter(m => m.event?.type === "truncation_continue").length, 1);
});

test("deadline aborts an in-flight request with a time_limit result", async t => {
  const { result } = await mockAttempt(t, async () => { /* Leave stream open until cancellation. */ }, { wallSeconds: 0.1 });
  assert.equal(result.status, "time_limit");
  assert.ok(result.elapsed_seconds < 3);
});

test("real Pi Responses profile sends high effort and inclusive reasoning usage", async t => {
  const { result, payloads, messages } = await mockAttempt(t, async (_payload, response) => {
    const data = {
      id: "resp_fixture", object: "response", status: "completed",
      model: "gpt-6-luna", output: [{ id: "msg_fixture", type: "message", role: "assistant", status: "completed", content: [{ type: "output_text", text: "Ready.", annotations: [] }] }],
      usage: { input_tokens: 10, output_tokens: 15, input_tokens_details: { cached_tokens: 2 }, output_tokens_details: { reasoning_tokens: 9 } },
    };
    response.end(`event: response.completed\ndata: ${JSON.stringify({ type: "response.completed", response: data })}\n\n`);
  }, { config: { provider: "openai", model: "gpt-6-luna", reasoning: "high" } });
  assert.equal(result.status, "completed");
  assert.equal(result.usage.output_tokens, 15);
  assert.equal(result.usage.cache_read_tokens, 2);
  assert.equal(payloads[0].path, "/v1/responses");
  assert.equal(payloads[0].payload.reasoning.effort, "high");
  assert.equal(payloads[0].payload.max_output_tokens, 32);
  assert.match(JSON.stringify(payloads[0].payload.input.at(-1)), /Harness budget/);
  assert.equal(messages.find(m => m.event?.type === "effective_model").event.reasoning, "high");
});

function responsesTurn(response, call, items, usage) {
  const events = items.flatMap((item, index) => [
    { type: "response.output_item.added", output_index: index, item: item.type === "function_call" ? { ...item, arguments: "" } : item },
    { type: "response.output_item.done", output_index: index, item },
  ]);
  events.push({ type: "response.completed", response: { id: `resp_cache_${call}`, object: "response", status: "completed", model: "gpt-6-luna", output: items, usage } });
  response.end(events.map(event => `event: ${event.type}\ndata: ${JSON.stringify(event)}\n\n`).join(""));
}

test("Responses requests extend the previous input exactly and record cached input separately", async t => {
  const { result, payloads, messages, directory } = await mockAttempt(t, async (_payload, response, call) => {
    const reasoning = { id: `rs_cache_${call}`, type: "reasoning", summary: [], encrypted_content: `encrypted-fixture-${call}` };
    const action = call < 3
      ? { id: `fc_cache_${call}`, type: "function_call", status: "completed", call_id: `call_cache_${call}`, name: "read", arguments: JSON.stringify({ path: `/app/part${call}.txt` }) }
      : { id: "msg_cache", type: "message", role: "assistant", status: "completed", content: [{ type: "output_text", text: "Done.", annotations: [] }] };
    responsesTurn(response, call, [reasoning, action], {
      input_tokens: 100 * call, output_tokens: 7, total_tokens: 100 * call + 7,
      input_tokens_details: { cached_tokens: call === 1 ? 0 : 90 * (call - 1), cache_write_tokens: call === 1 ? 97 : 10 },
      output_tokens_details: { reasoning_tokens: 3 },
    });
  }, { tokens: 1000, config: { provider: "openai", model: "gpt-6-luna", reasoning: "high" } });
  assert.equal(result.status, "completed");
  assert.equal(payloads.length, 3);
  const isNotice = item => item.role === "user" && /Harness budget/.test(JSON.stringify(item.content));
  for (let index = 1; index < payloads.length; index++) {
    const previous = payloads[index - 1].payload;
    const current = payloads[index].payload;
    // The provider can reuse the whole previous input only if it is an exact prefix.
    assert.deepEqual(current.input.slice(0, previous.input.length), previous.input);
    assert.ok(current.input.length > previous.input.length);
    for (const key of ["model", "tools", "reasoning", "include", "store", "prompt_cache_key", "prompt_cache_retention"]) {
      assert.deepEqual(current[key], previous[key], key);
    }
  }
  const last = payloads[2].payload;
  assert.equal(typeof last.prompt_cache_key, "string");
  assert.ok(last.prompt_cache_key.length > 0);
  assert.equal(last.store, false);
  assert.deepEqual(last.include, ["reasoning.encrypted_content"]);
  assert.ok(isNotice(last.input.at(-1)));
  assert.equal(last.input.filter(isNotice).length, 3);
  assert.deepEqual(last.input.filter(item => item.type === "reasoning").map(item => item.encrypted_content), ["encrypted-fixture-1", "encrypted-fixture-2"]);
  const budgets = messages.filter(m => m.event?.type === "request_budget").map(m => m.event);
  assert.deepEqual(budgets.map(event => event.replayed_notices), [0, 1, 2]);
  assert.deepEqual(budgets.map(event => event.notice), last.input.filter(isNotice).map(item => item.content[0].text));
  // Uncached input excludes both cache reads and writes; neither is dropped.
  assert.deepEqual(result.usage, { output_tokens: 21, input_tokens: 3 + 100 + 110, cache_read_tokens: 270, cache_write_tokens: 117 });
  assert.equal(result.charged_output_tokens, 21);
  assert.equal(result.unreported_requests, 0);
  assert.deepEqual(JSON.parse(readFileSync(join(directory, "meter.json"))).usage, result.usage);
  // Notices are request context only; the trusted Pi session never persists them.
  const session = readdirSync(directory).filter(name => name.endsWith(".jsonl")).map(name => readFileSync(join(directory, name), "utf8")).join("");
  assert.ok(session.includes("call_cache_2"));
  assert.ok(!session.includes("Harness budget"));
});

test("authoring hosted search between session requests keeps exact input extension", async t => {
  const calls = [["web_search", { query: "primary source evidence" }], ["fetch_url", { url: "https://example.org/paper" }]];
  const { result, payloads, messages } = await mockAttempt(t, async (_payload, response, call) => {
    if (call <= calls.length) {
      const [name, args] = calls[call - 1];
      completion(response, { role: "assistant", tool_calls: [{ index: 0, id: `authoring_cache_${call}`, type: "function", function: { name, arguments: JSON.stringify(args) } }] },
        { prompt_tokens: 20, completion_tokens: 3 }, "tool_calls");
    } else completion(response, { role: "assistant", content: '{"decision":"revise"}' }, { prompt_tokens: 30, completion_tokens: 4 });
  }, { tokens: 200, config: { authoring: true }, toolResult: message => ({ result: {
    content: [{ type: "text", text: "SOURCE BODY: evidence, not assistant output" }],
    ...(message.tool === "web_search" ? { details: { provider_usage: { input_tokens: 9, cached_input_tokens: 0, output_tokens: 5 } } } : {}),
  } }) });
  assert.equal(result.status, "completed", JSON.stringify(result));
  assert.equal(result.requests, 4); // Three session requests and one hosted search.
  assert.equal(payloads.length, 3);
  for (let index = 1; index < payloads.length; index++) {
    const previous = payloads[index - 1].payload.messages;
    assert.deepEqual(payloads[index].payload.messages.slice(0, previous.length), previous);
  }
  const budgets = messages.filter(m => m.event?.type === "request_budget").map(m => m.event);
  // Hosted search is metered in the same request sequence but adds no context notice.
  assert.deepEqual(budgets.map(event => [event.request, event.source ?? "session", event.replayed_notices]),
    [[1, "session", 0], [2, "web_search", undefined], [3, "session", 1], [4, "session", 2]]);
  assert.ok(budgets.every(event => (event.source === "web_search") === (event.notice === undefined)));
  assert.match(JSON.stringify(payloads[2].payload.messages.at(-1)), /Harness budget/);
});

test("native Responses max_output_tokens truncation resumes before a genuine final stop", async t => {
  const { result, payloads, messages } = await mockAttempt(t, async (_payload, response, call) => {
    const truncated = call === 1;
    const event = truncated ? "response.incomplete" : "response.completed";
    response.end(`event: ${event}\ndata: ${JSON.stringify({ type: event, response: {
      id: `resp_truncation_${call}`, status: truncated ? "incomplete" : "completed",
      ...(truncated ? { incomplete_details: { reason: "max_output_tokens" } } : {}),
      output: truncated ? [] : [{ id: "msg_final", type: "message", role: "assistant", status: "completed", content: [{ type: "output_text", text: "Finished.", annotations: [] }] }],
      usage: { input_tokens: 10, output_tokens: truncated ? 32768 : 10, output_tokens_details: { reasoning_tokens: truncated ? 32768 : 2 } },
    } })}\n\n`);
  }, { tokens: 100000, requestTokens: 32768, config: { provider: "openai", model: "gpt-6-luna", reasoning: "high" } });
  assert.equal(result.status, "completed");
  assert.equal(payloads.length, 2);
  assert.equal(result.usage.output_tokens, 32778);
  assert.equal(result.charged_output_tokens, 32778);
  assert.match(JSON.stringify(payloads[1].payload.input), /per-request output limit/);
  assert.equal(messages.filter(m => m.event?.type === "truncation_continue").length, 1);
});

test("all four tools use the bridge, including arbitrary host-looking paths and shell", async t => {
  const calls = [
    ["write", { path: "/tmp/no-host-write", content: "fixture" }],
    ["edit", { path: "/tmp/no-host-write", oldText: "fixture", newText: "changed" }],
    ["read", { path: "/etc/hostname" }],
    ["bash", { command: "echo must-only-be-bridged", timeout: 1 }],
  ];
  const { result, messages } = await mockAttempt(t, async (_payload, response, call) => {
    if (call === 1) completion(response, { role: "assistant", tool_calls: calls.map(([name, args], index) => ({ index, id: `fixture_${index}`, type: "function", function: { name, arguments: JSON.stringify(args) } })) }, { prompt_tokens: 1, completion_tokens: 4 }, "tool_calls");
    else completion(response, { role: "assistant", content: "done" }, { prompt_tokens: 1, completion_tokens: 1 });
  });
  assert.equal(result.status, "completed");
  assert.deepEqual(messages.filter(m => m.kind === "tool_request").map(m => [m.tool, m.arguments]), calls);
});

test("automatic Pi compaction shares the cumulative meter and remaining request cap", async t => {
  const { result, payloads, messages } = await mockAttempt(t, async (payload, response, call) => {
    if (call === 1) completion(response, { role: "assistant", tool_calls: [{ index: 0, id: "large_fixture", type: "function", function: { name: "read", arguments: '{"path":"fixture"}' } }] }, { prompt_tokens: 1, completion_tokens: 15 }, "tool_calls");
    else completion(response, { role: "assistant", content: call === 2 ? "Saved the fixture." : "Fixture summary." }, { prompt_tokens: call === 2 ? 50000 : 20000, completion_tokens: call === 2 ? 2 : Math.min(20, payload.max_tokens) });
  }, { tokens: 40, toolText: "data ".repeat(20000), config: { context_window: 65536 } });
  assert.equal(result.status, "completed");
  assert.equal(result.usage.output_tokens, 37);
  assert.equal(result.charged_output_tokens, 37);
  assert.equal(payloads.length, 3);
  assert.deepEqual(payloads.map(p => p.payload.max_tokens), [32, 25, 23]);
  assert.ok(messages.some(message => message.event?.type === "compaction_end"));
  assert.match(JSON.stringify(payloads[2].payload.messages.at(-1)), /23 output tokens remaining/);
});

test("generic explicit profile sends its mapped effort without Qwen-specific template fields", async t => {
  const { result, payloads } = await mockAttempt(t, async (_payload, response) => {
    completion(response, { role: "assistant", content: "done" }, { prompt_tokens: 1, completion_tokens: 3 });
  }, { config: { provider: "future-local", model: "future-model", api: "openai-completions", reasoning: "xhigh", thinking_level_map: { xhigh: "deep" } } });
  assert.equal(result.status, "completed");
  assert.equal(payloads[0].payload.reasoning_effort, "deep");
  assert.ok(!Object.hasOwn(payloads[0].payload, "chat_template_kwargs"));
});

test("a dropped provider stream conservatively exhausts its reservation without reporting invented usage", async t => {
  const { result, payloads, directory } = await mockAttempt(t, async (_payload, response) => {
    response.destroy();
  }, { tokens: 20 });
  assert.equal(result.status, "token_limit");
  assert.equal(result.usage.output_tokens, 0);
  assert.equal(result.charged_output_tokens, 20);
  assert.equal(result.unreported_requests, 1);
  assert.equal(payloads.length, 1);
  const persisted = JSON.parse(readFileSync(join(directory, "meter.json")));
  assert.equal(persisted.charged_output_tokens, 20);
  assert.equal(persisted.unreported_requests, 1);
});

for (const api of ["openai-completions", "openai-responses"]) {
  test(`real SDK ${api} context clamp survives the budget wrapper`, async t => {
    const { result, payloads, messages } = await mockAttempt(t, async (_payload, response) => {
      if (api === "openai-completions") completion(response, { role: "assistant", content: "done" }, { prompt_tokens: 9500, completion_tokens: 1 });
      else response.end(`event: response.completed\ndata: ${JSON.stringify({ type: "response.completed", response: {
        id: "resp_context", status: "completed", output: [{ id: "msg_context", type: "message", role: "assistant", status: "completed", content: [{ type: "output_text", text: "done", annotations: [] }] }],
        usage: { input_tokens: 9500, output_tokens: 1, total_tokens: 9501, output_tokens_details: { reasoning_tokens: 0 } },
      } })}\n\n`);
    }, { tokens: 32768, requestTokens: 32768, config: {
      ...(api === "openai-responses" ? { provider: "openai", model: "gpt-6-luna", reasoning: "high" } : {}),
      context_window: 16384, prompt: "data".repeat(9000),
    } });
    assert.equal(result.status, "completed");
    assert.equal(payloads.length, 1);
    const wireCap = payloads[0].payload[api === "openai-completions" ? "max_tokens" : "max_output_tokens"];
    assert.ok(wireCap > 0 && wireCap < 32768);
    const event = messages.find(message => message.event?.type === "request_budget").event;
    assert.equal(event.wire_max_output_tokens, wireCap);
    assert.equal(event.max_output_tokens, 32768);
    assert.equal(result.charged_output_tokens, 1);
    assert.equal(result.unreported_requests, 0);
  });
}

test("a dropped context-clamped call keeps its full conservative reservation", async t => {
  const { result, payloads, messages } = await mockAttempt(t, async (_payload, response) => response.destroy(), {
    tokens: 32768, requestTokens: 32768,
    config: { context_window: 16384, prompt: "data".repeat(9000) },
  });
  assert.equal(result.status, "token_limit");
  assert.equal(payloads.length, 1);
  assert.ok(payloads[0].payload.max_tokens < 32768);
  assert.equal(messages.find(message => message.event?.type === "request_budget").event.max_output_tokens, 32768);
  assert.equal(result.charged_output_tokens, 32768);
  assert.equal(result.usage.output_tokens, 0);
  assert.equal(result.unreported_requests, 1);
});
