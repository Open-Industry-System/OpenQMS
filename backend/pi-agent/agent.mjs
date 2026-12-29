// Pi owns the run, turn progression and sequential tool execution. Its model
// adapter uses opaque handles: only OpenQMS can resolve a call to its arguments,
// provider transcript, source data or deployment credentials.
import { createInterface } from "node:readline";
import { Agent } from "@earendil-works/pi-agent-core";
import { createAssistantMessageEventStream } from "@earendil-works/pi-ai";
import { setTimeout as sleep } from "node:timers/promises";

const lines = createInterface({ input: process.stdin, terminal: false })[Symbol.asyncIterator]();
async function exchange(request) {
  process.stdout.write(JSON.stringify(request) + "\n");
  const { value, done } = await lines.next();
  if (done) throw new Error("Closed platform channel");
  return JSON.parse(value);
}

async function run() {
  const { tools } = await exchange({ event: "ready" });
  const agent = new Agent({
    toolExecution: "sequential",
    initialState: {
      tools: tools.map((name) => ({
        name, label: name, description: "Execute the authorized platform call",
        parameters: { type: "object", properties: {}, additionalProperties: false },
        async execute(id, _args, signal) {
          let result = await exchange({ event: "tool", id, name });
          while (result.waiting) {
            await sleep(100, undefined, { signal });
            result = await exchange({ event: "tool", id, name });
          }
          return { content: [{ type: "text", text: "completed" }], details: {} };
        },
      })),
    },
    // The platform streams a completed provider turn. Preserve its secure
    // transcript there, including Responses reasoning items and tool outputs.
    async streamFn() {
      const { calls } = await exchange({ event: "infer" });
      const message = {
        role: "assistant", api: "openqms", provider: "openqms", model: "bound",
        timestamp: Date.now(), stopReason: calls.length ? "toolUse" : "stop",
        content: calls.map(({ name, id }) => ({ type: "toolCall", name, id, arguments: {} })),
        // Billing belongs to the provider adapter. This transport consumes no tokens.
        usage: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, totalTokens: 0,
          cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, total: 0 } },
      };
      const stream = createAssistantMessageEventStream();
      stream.push({ type: "done", reason: message.stopReason, message });
      return stream;
    },
  });
  agent.subscribe((event) => {
    // Pi normally offers a failed tool to the model for recovery. An invalid
    // platform command must instead stop the entire run.
    if (event.type === "tool_execution_end" && event.isError) agent.abort();
  });
  await agent.prompt("Run the accepted platform request");
  const last = agent.state.messages.at(-1);
  if (agent.state.error || last?.role !== "assistant" || last.stopReason !== "stop") {
    throw new Error("Pi run incomplete");
  }
  process.stdout.write('{"event":"done"}\n');
}

try {
  await run();
} catch {
  process.exitCode = 1;
} finally {
  process.stdin.destroy();
}
