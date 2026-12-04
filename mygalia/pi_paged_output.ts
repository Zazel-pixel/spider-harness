import { mkdtempSync, writeFileSync } from "node:fs";
import type { ExtensionAPI, ToolResultEvent } from "@earendil-works/pi-coding-agent";

const CONTENT_LIMIT = 8192;

function textContent(text: string) {
  return [{ type: "text" as const, text }];
}

function jsonBytes(value: unknown) {
  return Buffer.byteLength(JSON.stringify(value), "utf8");
}

function completeLines(text: string) {
  // Pi's native read offsets count LF. Keep CRLF and any other characters intact.
  return text.match(/[^\n]*\n|[^\n]+$/g) ?? [];
}

function page(text: string, fromEnd: boolean, footer: (shown: number) => string) {
  const lines = completeLines(text);
  const accepted: string[] = [];
  let bytes = 0;
  for (const line of fromEnd ? lines.reverse() : lines) {
    const lineBytes = jsonBytes(line) - 2;
    if (bytes + lineBytes + jsonBytes(textContent(footer(accepted.length + 1))) > CONTENT_LIMIT) break;
    accepted.push(line);
    bytes += lineBytes;
  }
  if (fromEnd) accepted.reverse();
  return { text: accepted.join("") + footer(accepted.length), shown: accepted.length };
}

function spill(text: string) {
  try {
    const path = mkdtempSync("/tmp/gamma-pi-output-") + "/result.txt";
    writeFileSync(path, text, { encoding: "utf8", mode: 0o600, flag: "wx" });
    return path;
  } catch {
    return undefined;
  }
}

function ranges(path: string) {
  return `read(path="${path}", offset=1, limit=40); set offset to the 1-based line you want. ` +
    `For an overlong line, use bash: dd if='${path}' bs=1 skip=0 count=1024 status=none; ` +
    "increase skip by 1024 for the next byte range.";
}

type PagedTool = Extract<ToolResultEvent, { toolName: "read" | "bash" }>;

function isPagedTool(event: ToolResultEvent): event is PagedTool {
  return event.toolName === "read" || event.toolName === "bash";
}

function nativeText(event: PagedTool, text: string) {
  const nativePrefix = event.details?.truncation?.content;
  if (nativePrefix !== undefined && text.startsWith(nativePrefix + "\n\n")) {
    return { body: nativePrefix, note: text.slice(nativePrefix.length + 2) };
  }
  if (event.toolName === "read" && !event.isError) {
    const offset = event.input.offset ?? 1;
    const limit = event.input.limit;
    const note = /\n\n\[\d+ more lines in file\. Use offset=(\d+) to continue\.\]$/.exec(text);
    if (note && typeof offset === "number" && Number.isSafeInteger(offset) && offset > 0 &&
        typeof limit === "number" && Number.isSafeInteger(limit) && limit > 0 &&
        Number(note[1]) === offset + limit && text.slice(0, note.index).split("\n").length === limit) {
      return { body: text.slice(0, note.index), note: note[0].slice(2) };
    }
  }
  return { body: text, note: "" };
}

function status(originalNote: string) {
  return originalNote && jsonBytes(originalNote) <= 1024 ? "\n\nPi status before paging:\n" + originalNote : "";
}

function pagedText(event: PagedTool, text: string) {
  const { body, note } = nativeText(event, text);
  const nativeStatus = status(note);
  if (event.toolName === "read" && !event.isError && typeof event.input.path === "string") {
    const start = event.input.offset ?? 1;
    if (typeof start === "number" && Number.isSafeInteger(start) && start >= 1) {
      const readPage = page(body, false, shown =>
        `\n\n[Output paged. Read the same path with offset=${start + shown}, limit=40 for the next lines.]` +
        nativeStatus);
      if (readPage.shown > 0 && Number.isSafeInteger(start + readPage.shown)) return readPage.text;
    }
  }
  const nativePath = event.toolName === "bash" ? event.details?.fullOutputPath : undefined;
  // Only a Pi-created temp filename can be interpolated into the sample shell read.
  const path = nativePath && /^\/tmp\/[A-Za-z0-9._-]{1,160}$/.test(nativePath) ? nativePath : spill(text);
  const footer = "\n\n[Output paged. " + (path ? "To recover a range of the captured output, use " + ranges(path) :
    "The captured output could not be saved.") +
    (event.toolName === "bash" ? " The command already ran; read the saved output instead of running it again." : "") +
    "]" + nativeStatus;
  // Pi may already have truncated the first line of its native Bash tail.
  const completeBody = event.toolName === "bash" && event.details?.truncation?.lastLinePartial
    ? body.slice(body.indexOf("\n") < 0 ? body.length : body.indexOf("\n") + 1)
    : body;
  return page(completeBody, event.toolName === "bash", () => footer).text;
}

export default function (pi: ExtensionAPI) {
  pi.on("tool_result", (event) => {
    if (!isPagedTool(event) || jsonBytes(event.content) <= CONTENT_LIMIT) return;
    const block = event.content[0];
    const text = event.content.length === 1 && block?.type === "text"
      ? pagedText(event, block.text)
      : "[Output paged. A non-text attachment exceeds the text transport budget; select a text range instead.]";
    const truncation = event.details?.truncation;
    return {
      content: textContent(text),
      details: {
        ...event.details,
        ...(truncation ? { truncation: { ...truncation, content: "" } } : {}),
        gammaPagedOutput: true,
      },
      isError: event.isError,
      usage: event.usage,
    };
  });
}
