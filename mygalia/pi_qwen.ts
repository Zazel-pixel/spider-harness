import { spawnSync } from "node:child_process";
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";
import { Type } from "typebox";

export default function (pi: ExtensionAPI) {
  pi.registerTool({
    name: "delegate_qwen",
    label: "Delegate a repair to local Qwen",
    description: "Ask local Qwen at most once to attempt a focused repair on this workspace. " +
      "Describe the desired change and relevant evidence. Read any changed files, verify, and finish the task yourself.",
    promptSnippet: "Delegate one focused repair to local Qwen and receive the independent check result",
    promptGuidelines: [
      "If the independent check fails, inspect the project, then use delegate_qwen once for a focused part of the repair. " +
        "Review any changed files and complete the fix and verification yourself.",
    ],
    parameters: Type.Object({ instruction: Type.String({ minLength: 1, maxLength: 1600 }) }),
    executionMode: "sequential",
    async execute(id, { instruction }) {
      const timeout = Number(process.env.GAMMA_PI_WORKER_TIMEOUT);
      const result = spawnSync("/usr/bin/python3", ["-BI", "/pi-entry.py", "delegate_qwen"], {
        input: JSON.stringify({ id, instruction }),
        encoding: "utf8",
        maxBuffer: 16_384,
        timeout: (timeout + 2) * 1000,
      });
      if (result.status !== 0) {
        throw new Error(result.stderr?.trim() || "Local Qwen did not return a result");
      }
      return { content: [{ type: "text", text: result.stdout.trim() }], details: {} };
    },
  });
}
