import assert from "node:assert/strict";
import { describe, it } from "node:test";
import {
  anthropicMessagesReplies,
  anthropicMessagesRequest,
  chatCompletionsReplies,
  chatCompletionsRequest,
  estimateTokens,
  responsesReplies,
  responsesRequest,
} from "../src/formats";
import { ASSISTANT, call, collect, events, image, message, rejectsWith, result, SYSTEM, text, USER, weatherTool } from "./support";
import { LanguageModelDataPart, LanguageModelTextPart, LanguageModelToolCallPart } from "./vscode";

const conversation = [
  message(SYSTEM, text("Be brief.")),
  message(USER, text("Weather?"), image(7)),
  message(ASSISTANT, text("Checking."), call("c1", "get_weather", { city: "Paris" })),
  message(USER, result("c1", text("Sunny"))),
];
const turn = { model: "m", messages: conversation, tools: [weatherTool], toolRequired: true };

const usage = (input: number, output: number, cached: number) =>
  new LanguageModelDataPart(
    new TextEncoder().encode(
      JSON.stringify({ prompt_tokens: input, completion_tokens: output, total_tokens: input + output, prompt_tokens_details: { cached_tokens: cached } }),
    ),
    "usage",
  );

describe("Chat Completions", () => {
  it("sends the conversation, images and tools", () => {
    assert.deepEqual(chatCompletionsRequest(turn), {
      model: "m",
      stream: true,
      stream_options: { include_usage: true },
      messages: [
        { role: "system", content: "Be brief." },
        { role: "user", content: [{ type: "text", text: "Weather?" }, { type: "image_url", image_url: { url: "data:image/png;base64,Bw==" } }] },
        { role: "assistant", content: "Checking.", tool_calls: [{ id: "c1", type: "function", function: { name: "get_weather", arguments: '{"city":"Paris"}' } }] },
        { role: "tool", tool_call_id: "c1", content: "Sunny" },
      ],
      tools: [{ type: "function", function: { name: "get_weather", description: "Weather for a city", parameters: weatherTool.inputSchema } }],
      tool_choice: "required",
    });
  });

  it("sends a tool's images in the user message after its result, since a tool message can't carry them", () => {
    const request = chatCompletionsRequest({ ...turn, messages: [message(USER, result("c1", text("Screenshot:"), image(9)))] });
    assert.deepEqual((request as { messages: unknown[] }).messages, [
      { role: "tool", tool_call_id: "c1", content: "Screenshot:" },
      { role: "user", content: [{ type: "image_url", image_url: { url: "data:image/png;base64,CQ==" } }] },
    ]);
  });

  it("gives a tool without an input schema an empty one, and omits tools when there are none", () => {
    const noSchema = chatCompletionsRequest({ ...turn, tools: [{ name: "list", description: "List", inputSchema: undefined }], toolRequired: false });
    assert.deepEqual((noSchema as { tools: unknown[] }).tools, [
      { type: "function", function: { name: "list", description: "List", parameters: { type: "object", properties: {} } } },
    ]);
    assert.equal("tool_choice" in noSchema, false);
    assert.equal("tools" in chatCompletionsRequest({ ...turn, tools: [] }), false);
  });

  it("streams text and assembles a tool call from its fragments", async () => {
    const replies = await collect(
      chatCompletionsReplies(
        events(
          { choices: [{ delta: { content: "Checking." } }] },
          { choices: [{ delta: { tool_calls: [{ index: 0, id: "c1", function: { name: "get_weather", arguments: '{"ci' } }] } }] },
          { choices: [{ delta: { tool_calls: [{ index: 0, function: { arguments: 'ty":"Paris"}' } }] }, finish_reason: "tool_calls" }] },
        ),
      ),
    );
    assert.deepEqual(replies, [new LanguageModelTextPart("Checking."), new LanguageModelToolCallPart("c1", "get_weather", { city: "Paris" })]);
  });

  it("takes the text out of content blocks and drops a thinking model's reasoning", async () => {
    const replies = await collect(
      chatCompletionsReplies(
        events(
          { choices: [{ delta: { content: [{ type: "reasoning", summary: [{ type: "summary_text", text: "The file may not exist." }] }] } }] },
          { choices: [{ delta: { content: [{ type: "text", text: "Checking." }, { type: "text", text: " Done." }] }, finish_reason: "stop" }] },
        ),
      ),
    );
    assert.deepEqual(replies, [new LanguageModelTextPart("Checking. Done.")]);
  });

  it("reports the last usage the stream sent, after the tool calls", async () => {
    const replies = await collect(
      chatCompletionsReplies(
        events(
          { choices: [{ delta: { content: "Checking." } }], usage: { prompt_tokens: 120, completion_tokens: 1, total_tokens: 121 } },
          {
            choices: [{ delta: { tool_calls: [{ index: 0, id: "c1", function: { name: "get_weather", arguments: "{}" } }] }, finish_reason: "tool_calls" }],
            usage: { prompt_tokens: 120, completion_tokens: 9, total_tokens: 129, prompt_tokens_details: { cached_tokens: 100 } },
          },
          { choices: [], usage: null },
          { choices: [], usage: { prompt_tokens: 120, completion_tokens: 10, total_tokens: 130, prompt_tokens_details: { cached_tokens: 100 } } },
        ),
      ),
    );
    assert.deepEqual(replies, [new LanguageModelTextPart("Checking."), new LanguageModelToolCallPart("c1", "get_weather", {}), usage(120, 10, 100)]);
  });

  it("fails on a length stop and on arguments that aren't an object", async () => {
    await rejectsWith(collect(chatCompletionsReplies(events({ choices: [{ finish_reason: "length" }] }))), "output token limit");
    await rejectsWith(
      collect(
        chatCompletionsReplies(
          events({ choices: [{ delta: { tool_calls: [{ index: 0, id: "c", function: { name: "t", arguments: "[1]" } }] }, finish_reason: "tool_calls" }] }),
        ),
      ),
      "aren't a JSON object",
    );
  });

  it("fails on an error event in the stream", async () => {
    await rejectsWith(collect(chatCompletionsReplies(events({ error: { message: "overloaded" } }))), "overloaded");
    await rejectsWith(collect(chatCompletionsReplies(events({ error: "rate limited" }))), "rate limited");
  });

  it("fails when the model stops for another reason or the stream ends without a finish reason", async () => {
    await rejectsWith(collect(chatCompletionsReplies(events({ choices: [{ finish_reason: "content_filter" }] }))), "stopped by a content filter");
    await rejectsWith(collect(chatCompletionsReplies(events({ choices: [{ finish_reason: "insufficient_system_resource" }] }))), "(insufficient_system_resource)");
    await rejectsWith(collect(chatCompletionsReplies(events({ choices: [{ delta: { content: "Half an ans" } }] }))), "ended before the model finished");
  });
});

describe("estimateTokens", () => {
  it("counts text and gives each image a flat cost instead of its bytes", () => {
    const screenshot = new Uint8Array(400_000);
    const withImage = message(USER, text("abcd".repeat(10)), result("c1", text("ok"), image(1)), new LanguageModelDataPart(screenshot, "image/png"));
    assert.equal(estimateTokens("abcdefgh"), 2);
    assert.equal(estimateTokens(withImage), 11 + 2000);
  });
});

describe("Responses", () => {
  it("sends the whole conversation statelessly", () => {
    assert.deepEqual(responsesRequest(turn), {
      model: "m",
      instructions: "Be brief.",
      stream: true,
      store: false,
      input: [
        { role: "user", content: [{ type: "input_text", text: "Weather?" }, { type: "input_image", image_url: "data:image/png;base64,Bw==", detail: "auto" }] },
        { role: "assistant", content: "Checking." },
        { type: "function_call", call_id: "c1", name: "get_weather", arguments: '{"city":"Paris"}' },
        { type: "function_call_output", call_id: "c1", output: "Sunny" },
      ],
      tools: [{ type: "function", name: "get_weather", description: "Weather for a city", parameters: weatherTool.inputSchema, strict: false }],
      tool_choice: "required",
    });
  });

  it("asks for the picked reasoning effort", () => {
    assert.deepEqual((responsesRequest({ ...turn, effort: "xhigh" }) as { reasoning?: unknown }).reasoning, { effort: "xhigh" });
    assert.equal("reasoning" in responsesRequest(turn), false);
  });

  it("sends a tool's images inside its output", () => {
    const request = responsesRequest({ ...turn, messages: [message(USER, result("c1", text("Screenshot:"), image(9)))] });
    assert.deepEqual((request as { input: unknown[] }).input, [
      {
        type: "function_call_output",
        call_id: "c1",
        output: [
          { type: "input_text", text: "Screenshot:" },
          { type: "input_image", image_url: "data:image/png;base64,CQ==", detail: "auto" },
        ],
      },
    ]);
  });

  it("holds function calls back until the response completes", async () => {
    const seen: unknown[] = [];
    const call = { type: "response.output_item.done", item: { type: "function_call", call_id: "c1", name: "get_weather", arguments: "{}" } };
    await rejectsWith(
      (async () => {
        for await (const reply of responsesReplies(events({ type: "response.output_text.delta", delta: "Checking." }, call))) {
          seen.push(reply);
        }
      })(),
      "ended before the model finished",
    );
    assert.deepEqual(seen, [new LanguageModelTextPart("Checking.")]);
  });

  it("streams text and each finished function call", async () => {
    const replies = await collect(
      responsesReplies(
        events(
          { type: "response.output_text.delta", delta: "Checking." },
          { type: "response.function_call_arguments.delta", delta: '{"city"' },
          { type: "response.output_item.done", item: { type: "function_call", call_id: "c1", name: "get_weather", arguments: '{"city":"Paris"}' } },
          { type: "response.completed", response: {} },
        ),
      ),
    );
    assert.deepEqual(replies, [new LanguageModelTextPart("Checking."), new LanguageModelToolCallPart("c1", "get_weather", { city: "Paris" })]);
  });

  it("reports the completed response's usage", async () => {
    const replies = await collect(
      responsesReplies(
        events(
          { type: "response.output_text.delta", delta: "Hi." },
          { type: "response.completed", response: { usage: { input_tokens: 300, input_tokens_details: { cached_tokens: 256 }, output_tokens: 4, total_tokens: 304 } } },
        ),
      ),
    );
    assert.deepEqual(replies, [new LanguageModelTextPart("Hi."), usage(300, 4, 256)]);
  });

  it("fails on a token-limit stop and on a failed response", async () => {
    await rejectsWith(
      collect(responsesReplies(events({ type: "response.incomplete", response: { incomplete_details: { reason: "max_output_tokens" } } }))),
      "output token limit",
    );
    await rejectsWith(collect(responsesReplies(events({ type: "response.failed", response: { error: { message: "overloaded" } } }))), "overloaded");
  });

  it("fails on every other incomplete reason and on a stream without response.completed", async () => {
    const incomplete = (reason?: string) => ({ type: "response.incomplete", response: { incomplete_details: reason ? { reason } : null } });
    await rejectsWith(collect(responsesReplies(events(incomplete("content_filter")))), "stopped by a content filter");
    await rejectsWith(collect(responsesReplies(events(incomplete()))), "(no reason given)");
    await rejectsWith(collect(responsesReplies(events({ type: "response.output_text.delta", delta: "Half an ans" }))), "ended before the model finished");
  });
});

describe("Anthropic Messages", () => {
  const cached = { cache_control: { type: "ephemeral" } };

  it("sends the system prompt, conversation, images and tools, with cache points after the system prompt and the last message", () => {
    assert.deepEqual(anthropicMessagesRequest(turn, 32_000), {
      model: "m",
      max_tokens: 32_000,
      stream: true,
      system: [{ type: "text", text: "Be brief.", ...cached }],
      messages: [
        {
          role: "user",
          content: [
            { type: "text", text: "Weather?" },
            { type: "image", source: { type: "base64", media_type: "image/png", data: "Bw==" } },
          ],
        },
        {
          role: "assistant",
          content: [
            { type: "text", text: "Checking." },
            { type: "tool_use", id: "c1", name: "get_weather", input: { city: "Paris" } },
          ],
        },
        { role: "user", content: [{ type: "tool_result", tool_use_id: "c1", content: [{ type: "text", text: "Sunny" }], ...cached }] },
      ],
      tools: [{ name: "get_weather", description: "Weather for a city", input_schema: weatherTool.inputSchema }],
      tool_choice: { type: "any" },
    });
  });

  it("puts a tool's images in its result, results before text, and joins messages of the same role", () => {
    const request = anthropicMessagesRequest(
      {
        ...turn,
        messages: [
          message(ASSISTANT, call("c1", "screenshot", {}), call("c2", "list", {})),
          message(USER, text("Then say."), result("c1", text("Screenshot:"), image(9)), result("c2")),
          message(USER, text("Briefly.")),
        ],
      },
      100,
    );
    assert.deepEqual((request as { messages: unknown[] }).messages, [
      {
        role: "assistant",
        content: [
          { type: "tool_use", id: "c1", name: "screenshot", input: {} },
          { type: "tool_use", id: "c2", name: "list", input: {} },
        ],
      },
      {
        role: "user",
        content: [
          {
            type: "tool_result",
            tool_use_id: "c1",
            content: [
              { type: "text", text: "Screenshot:" },
              { type: "image", source: { type: "base64", media_type: "image/png", data: "CQ==" } },
            ],
          },
          { type: "tool_result", tool_use_id: "c2" },
          { type: "text", text: "Then say." },
          { type: "text", text: "Briefly.", ...cached },
        ],
      },
    ]);
  });

  it("thinks adaptively at the picked effort, without thinking when a tool use is forced", () => {
    const request = anthropicMessagesRequest({ ...turn, toolRequired: false, effort: "max" }, 100) as Record<string, unknown>;
    assert.deepEqual([request.thinking, request.output_config], [{ type: "adaptive" }, { effort: "max" }]);
    const forced = anthropicMessagesRequest({ ...turn, effort: "low" }, 100) as Record<string, unknown>;
    assert.deepEqual([forced.thinking, forced.output_config], [undefined, { effort: "low" }]);
  });

  it("leaves out empty messages, the system prompt and tools when there are none", () => {
    const request = anthropicMessagesRequest({ ...turn, messages: [message(USER, text("Hi")), message(ASSISTANT, text(""))], tools: [] }, 100);
    assert.deepEqual(request, { model: "m", max_tokens: 100, stream: true, messages: [{ role: "user", content: [{ type: "text", text: "Hi", ...cached }] }] });
  });

  it("streams text, drops thinking, and assembles tool calls from their fragments once the message stops", async () => {
    const replies = await collect(
      anthropicMessagesReplies(
        events(
          { type: "message_start", message: {} },
          { type: "content_block_start", index: 0, content_block: { type: "thinking", thinking: "" } },
          { type: "content_block_delta", index: 0, delta: { type: "thinking_delta", thinking: "The user wants the weather." } },
          { type: "content_block_start", index: 1, content_block: { type: "text", text: "" } },
          { type: "content_block_delta", index: 1, delta: { type: "text_delta", text: "Checking." } },
          { type: "content_block_start", index: 2, content_block: { type: "tool_use", id: "c1", name: "get_weather", input: {} } },
          { type: "content_block_delta", index: 2, delta: { type: "input_json_delta", partial_json: '{"ci' } },
          { type: "content_block_delta", index: 2, delta: { type: "input_json_delta", partial_json: 'ty":"Paris"}' } },
          { type: "content_block_start", index: 3, content_block: { type: "tool_use", id: "c2", name: "list", input: {} } },
          { type: "ping" },
          { type: "message_delta", delta: { stop_reason: "tool_use" } },
          { type: "message_stop" },
        ),
      ),
    );
    assert.deepEqual(replies, [
      new LanguageModelTextPart("Checking."),
      new LanguageModelToolCallPart("c1", "get_weather", { city: "Paris" }),
      new LanguageModelToolCallPart("c2", "list", {}),
    ]);
  });

  it("reports the input, cache reads and writes included, and the output from the last message_delta", async () => {
    const replies = await collect(
      anthropicMessagesReplies(
        events(
          { type: "message_start", message: { usage: { input_tokens: 10, cache_creation_input_tokens: 50, cache_read_input_tokens: 1000, output_tokens: 1 } } },
          { type: "content_block_delta", index: 0, delta: { type: "text_delta", text: "Hi." } },
          { type: "message_delta", delta: {}, usage: { output_tokens: 3 } },
          { type: "message_delta", delta: { stop_reason: "end_turn" }, usage: { input_tokens: null, output_tokens: 7 } },
          { type: "message_stop" },
        ),
      ),
    );
    assert.deepEqual(replies, [new LanguageModelTextPart("Hi."), usage(1060, 7, 1000)]);
  });

  it("fails on a token-limit stop, a refusal, any other stop reason, an error event, and a stream without message_stop", async () => {
    const stop = (reason: string) => events({ type: "message_delta", delta: { stop_reason: reason } }, { type: "message_stop" });
    await rejectsWith(collect(anthropicMessagesReplies(stop("max_tokens"))), "output token limit");
    await rejectsWith(collect(anthropicMessagesReplies(stop("refusal"))), "stopped by a content filter");
    await rejectsWith(collect(anthropicMessagesReplies(stop("pause_turn"))), "(pause_turn)");
    await rejectsWith(collect(anthropicMessagesReplies(events({ type: "error", error: { type: "overloaded_error", message: "Overloaded" } }))), "Overloaded");
    const seen: unknown[] = [];
    await rejectsWith(
      (async () => {
        for await (const reply of anthropicMessagesReplies(
          events(
            { type: "content_block_delta", index: 0, delta: { type: "text_delta", text: "Half" } },
            { type: "content_block_start", index: 1, content_block: { type: "tool_use", id: "c1", name: "list", input: {} } },
          ),
        )) {
          seen.push(reply);
        }
      })(),
      "ended before the model finished",
    );
    assert.deepEqual(seen, [new LanguageModelTextPart("Half")]);
  });
});
