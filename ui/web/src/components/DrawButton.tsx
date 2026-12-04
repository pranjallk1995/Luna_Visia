import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Sparkles } from "lucide-react";
import { useEffect, useState, type FormEvent } from "react";

import { drawings, type DrawingShape } from "../api";
import { DRAWING_POLL_MS, drawingFinished, drawingStage } from "../drawings";
import { focusOnMount } from "../focus";
import { messageOf } from "../lib";
import { Dialog } from "./Dialog";
import { useToast } from "./Toasts";

const SHAPES: { value: DrawingShape; label: string }[] = [
  { value: "landscape", label: "Landscape (3:2)" },
  { value: "square", label: "Square" },
  { value: "portrait", label: "Portrait (2:3)" },
];

/**
 * Draw a new image with Luna Sentia's image model, on this machine: it is drawn in the background (a few minutes),
 * then added to the library like an upload, captioned and tagged.
 */
export function DrawButton() {
  const toast = useToast();
  const client = useQueryClient();
  const [open, setOpen] = useState(false);
  const [drawing, setDrawing] = useState<{ id: string; status: string } | null>(null);
  const availability = useQuery({ queryKey: ["drawing-availability"], queryFn: drawings.availability, enabled: open, staleTime: 30_000 });
  // A check that failed (an older backend without drawings, or one that is restarting) says so, not "Checking" forever.
  const check = availability.isError
    ? { available: false, reason: "Luna could not check its image model; reload the page, or try again in a minute." }
    : availability.data;

  const start = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    const prompt = String(form.get("prompt") ?? "").trim();
    if (!prompt) return;
    setOpen(false);
    try {
      const started = await drawings.start(prompt, String(form.get("shape")) as DrawingShape);
      setDrawing({ id: started.id, status: started.status });
      toast("Luna's image model is drawing it; it takes a few minutes and you can keep browsing");
    } catch (failure) {
      toast(messageOf(failure, "The image could not be drawn."));
    }
  };

  // Follow the drawing until it is in the library or fails.
  useEffect(() => {
    if (!drawing) return;
    const timer = window.setInterval(async () => {
      try {
        const state = await drawings.get(drawing.id);
        if (!drawingFinished(state.status)) {
          setDrawing({ id: drawing.id, status: state.status });
          return;
        }
        setDrawing(null);
        if (state.status === "done") {
          toast(`Luna drew ${state.result?.name ?? "your image"}; it is in the library`);
          void client.invalidateQueries();
        } else {
          toast(state.error || "The image could not be drawn.");
        }
      } catch (failure) {
        setDrawing(null);
        toast(messageOf(failure, "Lost track of the drawing; it may still appear once drawn."));
      }
    }, DRAWING_POLL_MS);
    return () => window.clearInterval(timer);
  }, [drawing?.id, client, toast]);

  const progress = drawing ? `Luna is ${drawingStage(drawing.status)}` : "";

  return (
    <>
      <button className="lv-button" type="button" disabled={drawing !== null} aria-busy={drawing !== null}
        title={progress || "Draw a new image with Luna's own image model"} onClick={() => setOpen(true)}>
        {drawing ? <span className="lv-busy-dot" aria-label={progress} /> : <Sparkles size={17} />}
        {drawing ? "Drawing…" : "Draw"}
      </button>
      {open && (
        <Dialog title="Draw an image" onClose={() => setOpen(false)}>
          <form className="lv-form" onSubmit={start}>
            <p className="lv-draw-note">
              Luna's own image model draws it on this machine, in a few minutes. It is added to the library like an
              upload, captioned and tagged.
            </p>
            <label className="lv-field">
              What it should show
              <textarea className="lv-input lv-draw-prompt" name="prompt" maxLength={2000} rows={4} required ref={focusOnMount}
                placeholder="A quiet harbour at dawn, fishing boats, soft mist, warm light…" />
            </label>
            <label className="lv-field">
              Shape
              <select className="lv-select" name="shape" defaultValue="landscape">
                {SHAPES.map((shape) => <option key={shape.value} value={shape.value}>{shape.label}</option>)}
              </select>
            </label>
            {check && !check.available && <p className="lv-alert lv-alert-error">{check.reason}</p>}
            <button className="lv-button lv-button-primary" type="submit" disabled={!check?.available}>
              <Sparkles size={16} /> {check ? "Draw it" : "Checking the image model…"}
            </button>
          </form>
        </Dialog>
      )}
    </>
  );
}
