// Incremental SSE parser: preserve partial UTF-8/text frames across reads.
export interface StreamEvent { id?: string; event: string; data: string }
export function parseFrames(buffer: string): { events: StreamEvent[]; rest: string } {
  const events: StreamEvent[] = [];
  let remaining = buffer.replace(/\r\n/g, "\n");
  let end: number;
  while ((end = remaining.indexOf("\n\n")) >= 0) {
    const frame = remaining.slice(0, end);
    remaining = remaining.slice(end + 2);
    const event: StreamEvent = { event: "message", data: "" };
    const data: string[] = [];
    for (const line of frame.split("\n")) {
      const colon = line.indexOf(":");
      if (colon < 0) continue;
      const value = line.slice(colon + 1).replace(/^ /, "");
      if (line.startsWith("id:")) event.id = value;
      if (line.startsWith("event:")) event.event = value;
      if (line.startsWith("data:")) data.push(value);
    }
    if (data.length) events.push({ ...event, data: data.join("\n") });
  }
  return { events, rest: remaining };
}

export function acceptSequence(previous: number, next: number): boolean {
  return Number.isSafeInteger(next) && next > previous;
}
