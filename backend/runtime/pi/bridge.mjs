import { createInterface } from "node:readline";
import { readFileSync } from "node:fs";
import { Agent } from "@earendil-works/pi-agent-core";
import { createAssistantMessageEventStream } from "@earendil-works/pi-ai";
import { validateToolArguments } from "@earendil-works/pi-ai/utils/validation";

const input = createInterface({ input: process.stdin, crlfDelay: Infinity });
const incoming = input[Symbol.asyncIterator]();

function send(message) {
  process.stdout.write(JSON.stringify(message) + "\n");
}

async function receive() {
  const next = await incoming.next();
  if (next.done) throw new Error("platform_disconnected");
  return JSON.parse(next.value);
}

async function request(type, fields) {
  send({ type, ...fields });
  const reply = await receive();
  if (reply.type !== type) throw new Error("unexpected_platform_reply");
  return reply;
}

// The provider stream goes through Sakura's metered Python client. This
// local descriptor is never used to resolve credentials or price a call.
const model = {
  id: "platform",
  name: "Sakura model route",
  api: "openai-completions",
  provider: "sakura-platform",
  baseUrl: "",
  reasoning: false,
  input: ["text", "image"],
};

function parseArguments(raw) {
  try {
    return JSON.parse(raw || "{}");
  } catch {
    // Python keeps the original arguments, and applies its own validation.
    return null;
  }
}

function nativeAssistant(message, stopReason) {
  const content = [];
  if (typeof message.content === "string" && message.content) {
    content.push({ type: "text", text: message.content });
  }
  for (const call of message.tool_calls ?? []) {
    content.push({
      type: "toolCall",
      id: call.id,
      name: call.function.name,
      arguments: parseArguments(call.function.arguments),
    });
  }
  return {
    role: "assistant",
    content,
    api: model.api,
    provider: model.provider,
    model: model.id,
    stopReason:
      stopReason === "length"
        ? "length"
        : content.some((block) => block.type === "toolCall")
          ? "toolUse"
          : "stop",
    timestamp: Date.now(),
  };
}

async function run(configuration) {
  let turns = 0;
  let finishReason = "stop";
  let terminate = false;
  let continued = false;
  let turnCalls = [];
  const batchResults = new Map();
  let tools = nativeTools(configuration.tools);

  function nativeTools(definitions) {
    return definitions.map(({ schema: { function: definition }, parallel }) => ({
      name: definition.name,
      label: definition.name,
      description: definition.description ?? "",
      parameters: definition.parameters ?? { type: "object" },
      parallel,
      async execute(id) {
        if (!batchResults.has(id)) {
          const ids = [id];
          if (parallel && configuration.beforeTool !== true) {
            const index = turnCalls.findIndex((call) => call.id === id);
            for (const call of turnCalls.slice(index + 1)) {
              const tool = tools.find((item) => item.name === call.name);
              if (!tool?.parallel) break;
              try {
                validateToolArguments(tool, call);
              } catch {
                break;
              }
              ids.push(call.id);
            }
          }
          const reply = await request("tool", { ids });
          for (const [key, result] of Object.entries(reply.results)) {
            batchResults.set(key, result);
          }
        }
        const result = batchResults.get(id);
        batchResults.delete(id);
        if (!result) throw new Error("missing_tool_result");
        if (result.terminate) terminate = true;
        return {
          content: [{ type: "text", text: result.content }],
          isError: result.isError,
        };
      },
    }));
  }

  const agent = new Agent({
    initialState: { model, tools },
    toolExecution: "sequential",
    prepareRequest: configuration.refreshTools
      ? async ({ context }) => {
          const reply = await request("tools");
          tools = nativeTools(reply.tools);
          return { context: { ...context, tools } };
        }
      : undefined,
    async streamFn() {
      turns += 1;
      finishReason = "stop";
      const reply = await request("model");
      continued = Boolean(reply.continueWith);
      if (continued) {
        agent.steer({
          role: "user",
          content: reply.continueWith,
          timestamp: Date.now(),
        });
      }
      const result = nativeAssistant(reply.message, reply.stopReason);
      turnCalls = result.content.filter((block) => block.type === "toolCall");
      const stream = createAssistantMessageEventStream();
      stream.push({ type: "done", reason: result.stopReason, message: result });
      return stream;
    },
    async beforeToolCall({ toolCall }) {
      if (terminate) {
        return { block: true, reason: "An earlier tool completed the workflow." };
      }
      if (configuration.beforeTool !== true) return;
      const reply = await request("tool_permission", { id: toolCall.id });
      if (reply.id !== toolCall.id || typeof reply.allowed !== "boolean") {
        throw new Error("invalid_tool_permission");
      }
      if (!reply.allowed) {
        return {
          block: true,
          reason: typeof reply.reason === "string"
            ? reply.reason
            : "Tool execution was not approved.",
        };
      }
    },
    finishTurn({ message }) {
      if (terminate) {
        finishReason = "tool_completed";
        return { action: "end" };
      }
      if (message.stopReason === "error" || message.stopReason === "aborted") {
        finishReason = "error";
        return { action: "end" };
      }
      if (
        configuration.maxTurns !== null &&
        turns >= configuration.maxTurns &&
        (continued || message.content.some((block) => block.type === "toolCall"))
      ) {
        finishReason = "turn_limit";
        return { action: "end" };
      }
      if (message.stopReason === "length") finishReason = "length";
    },
  });
  agent.subscribe(({ type, message }) => {
    if (type === "message_end" && message.role === "toolResult") {
      send({
        type: "tool_result",
        id: message.toolCallId,
        isError: message.isError,
        content: message.content
          .filter((block) => block.type === "text")
          .map((block) => block.text)
          .join("\n"),
      });
    }
  });
  // This starts the native loop. The provider sees the original persisted
  // conversation in the Python callback, including rich messages and metadata.
  await agent.prompt("Start the platform turn.");
  send({
    type: "complete",
    finishReason: agent.state.errorMessage ? "error" : finishReason,
  });
}

try {
  const packageVersion = (name) =>
    JSON.parse(
      readFileSync(
        new URL(`./node_modules/@earendil-works/${name}/package.json`, import.meta.url),
        "utf8",
      ),
    ).version;
  const version = packageVersion("pi-agent-core");
  if (version !== packageVersion("pi-ai")) throw new Error("incompatible_pi_packages");
  send({ type: "ready", protocol: 1, version });
  const configuration = await receive();
  if (configuration.type !== "run") throw new Error("invalid_start");
  await run(configuration);
} catch {
  send({ type: "failure", code: "pi_bridge_failed" });
  process.exitCode = 1;
} finally {
  input.close();
  process.stdin.pause();
}
