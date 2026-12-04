/** A picture Luna Sentia's image model draws in the background: one to four minutes, followed by polling. */

export const DRAWING_POLL_MS = 4000;

const STAGES: Record<string, string> = {
  queued: "waiting for the image model",
  reading: "reading the description",
  drawing: "drawing",
  storing: "adding it to the library",
};

/** What the drawing is doing now, for the tile's title and the person. */
export function drawingStage(status: string): string {
  return STAGES[status] ?? "working";
}

/** Whether polling can stop. */
export function drawingFinished(status: string): boolean {
  return status === "done" || status === "failed";
}
