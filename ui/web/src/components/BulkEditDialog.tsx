import { Check, X } from "lucide-react";
import { useMemo, useState, type FormEvent } from "react";

import type { ImageRecord, NamedMetadataChange, Settings } from "../api";
import { bulkChanges, imageCount, messageOf, parsedTags, tagCounts, tagSlot, type CaptionEdit } from "../lib";
import { Dialog } from "./Dialog";
import { focusOnMount } from "../focus";

type CaptionMode = CaptionEdit["mode"];

const CAPTION_MODES: { mode: CaptionMode; label: string }[] = [
  { mode: "keep", label: "Keep as they are" },
  { mode: "replace", label: "Find and replace text" },
  { mode: "set", label: "Give them all one description" },
];

type Props = {
  images: ImageRecord[];
  settings: Settings;
  run: (changes: NamedMetadataChange[]) => Promise<unknown>;
  onClose: () => void;
};

/** Correct the tags and descriptions of many images together, seeing how many it will change. */
export function BulkEditDialog({ images, settings, run, onClose }: Props) {
  const [addText, setAddText] = useState("");
  const [removeTags, setRemoveTags] = useState<string[]>([]);
  const [mode, setMode] = useState<CaptionMode>("keep");
  const [text, setText] = useState("");
  const [find, setFind] = useState("");
  const [replacement, setReplacement] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  const existing = useMemo(() => tagCounts(images), [images]);
  const changes = useMemo(() => {
    const caption: CaptionEdit =
      mode === "set" ? { mode, text } : mode === "replace" ? { mode, find, replacement } : { mode };
    return bulkChanges(images, { addTags: parsedTags(addText), removeTags, caption });
  }, [images, addText, removeTags, mode, text, find, replacement]);

  const toggleRemoval = (tag: string) =>
    setRemoveTags((current) => (current.includes(tag) ? current.filter((item) => item !== tag) : [...current, tag]));

  const submit = async (event: FormEvent) => {
    event.preventDefault();
    setBusy(true);
    setError("");
    try {
      await run(changes);
      onClose();
    } catch (failure) {
      setError(messageOf(failure, "The images could not be updated."));
      setBusy(false);
    }
  };

  return (
    <Dialog title={`Edit ${imageCount(images.length)}`} onClose={onClose}>
      <form className="lv-form" onSubmit={submit}>
        <label className="lv-field">
          <span>Add tags, separated by commas</span>
          <input
            className="lv-input"
            ref={focusOnMount}
            placeholder="holiday, 2026"
            value={addText}
            onChange={(event) => setAddText(event.target.value)}
          />
        </label>

        {existing.length > 0 && (
          <div className="lv-field">
            <span id="lv-remove-tags">Remove tags (the number is how many selected images have it)</span>
            <div className="lv-bulk-tags" role="group" aria-labelledby="lv-remove-tags">
              {existing.map(({ tag, count }) => {
                const removing = removeTags.includes(tag);
                return (
                  <button
                    className={`lv-tag ${removing ? "lv-tag-removing" : `lv-tag-${tagSlot(tag)}`}`}
                    type="button"
                    key={tag}
                    aria-pressed={removing}
                    onClick={() => toggleRemoval(tag)}
                  >
                    {removing && <X size={12} />}
                    {tag} · {count}
                  </button>
                );
              })}
            </div>
          </div>
        )}

        <label className="lv-field">
          <span>Descriptions</span>
          <select className="lv-select" value={mode} onChange={(event) => setMode(event.target.value as CaptionMode)}>
            {CAPTION_MODES.map((option) => (
              <option key={option.mode} value={option.mode}>
                {option.label}
              </option>
            ))}
          </select>
        </label>

        {mode === "set" && (
          <label className="lv-field">
            <span>New description for every selected image</span>
            <input
              className="lv-input"
              maxLength={settings.caption_max_chars}
              value={text}
              onChange={(event) => setText(event.target.value)}
            />
          </label>
        )}

        {mode === "replace" && (
          <div className="lv-form-row">
            <label className="lv-field">
              <span>Find (any capitalization)</span>
              <input className="lv-input" value={find} onChange={(event) => setFind(event.target.value)} />
            </label>
            <label className="lv-field">
              <span>Replace with</span>
              <input className="lv-input" value={replacement} onChange={(event) => setReplacement(event.target.value)} />
            </label>
          </div>
        )}

        {error && <p className="lv-alert lv-alert-error">{error}</p>}
        <p className="lv-caption" role="status">
          This changes {changes.length} of {imageCount(images.length)}.
        </p>

        <div className="lv-confirm-actions">
          <button className="lv-button" type="button" onClick={onClose}>
            Cancel
          </button>
          <button className="lv-button lv-button-primary" type="submit" disabled={busy || !changes.length}>
            <Check size={17} />
            Apply
          </button>
        </div>
      </form>
    </Dialog>
  );
}
