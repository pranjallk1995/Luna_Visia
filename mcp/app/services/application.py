"""Luna Visia use cases, independent of the HTTP and MCP transports."""

from __future__ import annotations

import hashlib
import re
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from app.core import tenancy
from app.core.config import AppConfig
from app.integrations.local_images import LocalDrawings, LocalImageModel
from app.services.analysis_graph import ImageAnalysisGraph
from app.services.downloads import DownloadStore, DownloadTicket
from app.services.inspection import ImageInspector
from app.integrations.embeddings import EmbeddingUnavailableError, SiglipEmbedder
from app.services.media import ImagePayloadDecoder, PreviewRenderer
from app.services.showcase import ShowcaseSorter
from app.core.copies import ALIKE_LIMIT, LOOKS_ALIKE, pixel_hash, same_picture
from app.core.models import ImageAnalysis, ImageRecord, MetadataChange, MetadataRules
from app.data.repositories import ImageRepository, PublicURLRepository, Row
from app.data.storage import ImageStorage
from app.services.uploads import UploadLinkStore
from app.integrations.vision import OllamaVisionAnalyzer

NAMES_NOT_STRINGS = "Every image name must be a string."
NO_IMAGE_NAMES = "Provide at least one image name."


# The compact view of an image returned to LLM clients when listing or searching.
SUMMARY_FIELDS = (
    "name", "caption", "tags", "favorite", "size_bytes", "updated_at", "public_url", "analysis_model"
)


# A preview's text key only needs enough to identify, describe, and link each tile.
PREVIEW_FIELDS = ("name", "caption", "public_url")


def summarize(row: Row, fields: tuple[str, ...] = SUMMARY_FIELDS) -> Row:
    return {key: row[key] for key in fields if key in row}


def page(items: list[Row], total: int, offset: int) -> dict[str, Any]:
    """Wrap one page of results with the offset of the next page, if any."""
    next_offset = offset + len(items)
    return {
        "count": total,
        "offset": offset,
        "next_offset": next_offset if next_offset < total else None,
        "images": items,
    }


def unique_names(names: list[str], empty_message: str) -> list[str]:
    """Return ``names`` deduplicated in order, rejecting an empty selection."""
    if not isinstance(names, list) or not names:
        raise ValueError(empty_message)
    return list(dict.fromkeys(names))


class PublicURLService:
    """Validate and persist the HTTPS origin that every image URL derives from."""

    def __init__(self, repository: PublicURLRepository) -> None:
        self.repository = repository

    @staticmethod
    def validate(public_base_url: str) -> str:
        """Normalize and validate a public HTTPS origin and optional path prefix."""
        normalized = public_base_url.strip().rstrip("/")
        parsed = urlparse(normalized)
        if (
            parsed.scheme != "https"
            or not parsed.netloc
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError(
                "public_base_url must be an HTTPS URL without credentials, "
                "a query, or a fragment."
            )
        return normalized

    def seed(self, default_url: str) -> str:
        return self.repository.seed(default_url)

    def base_url(self) -> str:
        public_base_url = self.repository.get()
        if not public_base_url:
            raise RuntimeError("The Luna Visia public base URL is not configured.")
        return public_base_url

    def update(self, public_base_url: str) -> dict[str, Any]:
        """Persist a new HTTPS origin and regenerate all stored image URLs."""
        normalized = self.validate(public_base_url)
        return {
            "status": "public_base_url_updated",
            "public_base_url": normalized,
            "updated_image_count": self.repository.replace(normalized),
        }


class ImageIndexer:
    """Generate AI metadata for image bytes and persist it with content identity.

    Analysis runs as the ``ImageAnalysisGraph``: the vision model, the
    provenance check, and the GPU embedding in parallel, then system tagging.
    """

    AI_MODIFIED_TAG = ImageAnalysisGraph.AI_MODIFIED_TAG
    AI_INFO_TAG = ImageAnalysisGraph.AI_INFO_TAG

    def __init__(
        self,
        storage: ImageStorage,
        images: ImageRepository,
        analyzer: OllamaVisionAnalyzer,
        urls: PublicURLService,
        inspector: ImageInspector,
        rules: MetadataRules,
        embedder: SiglipEmbedder | None = None,
    ) -> None:
        self.storage = storage
        self.images = images
        self.analyzer = analyzer
        self.urls = urls
        self.inspector = inspector
        self.rules = rules
        self.embedder = embedder
        self.graph = ImageAnalysisGraph(analyzer, inspector, rules, embedder)

    def analyze(self, data: bytes, modified: bool = False) -> ImageAnalysis:
        """Analyze bytes, tagging replacements and AI-generated images."""
        return self.graph.run(data, modified)

    def store(self, name: str, data: bytes, analysis: ImageAnalysis, hidden: bool = False) -> Row:
        record = ImageRecord(
            name=name,
            size_bytes=len(data),
            content_sha256=hashlib.sha256(data).hexdigest(),
            caption=analysis.caption,
            tags=list(analysis.tags),
            analysis_model=self.analyzer.model,
            embedding=analysis.embedding,
            embedding_model=self.embedder.model_name if analysis.embedding and self.embedder else None,
            hidden=hidden,
            pixel_hash=pixel_hash(data),
        )
        return self.images.upsert(record, self.urls.base_url())

    def _is_current(self, existing: Row | None, data: bytes) -> bool:
        """Whether a record was made from these bytes by the current model."""
        return bool(
            existing
            and existing["content_sha256"] == hashlib.sha256(data).hexdigest()
            and existing["analysis_model"] == self.analyzer.model
        )

    def _embed_current(self, name: str, data: bytes, existing: Row, embedded: list[str]) -> str | None:
        """Embed a current record again if its embedding is stale; the GPU's error when it is unavailable."""
        try:
            if self._embed_if_stale(name, data, existing):
                embedded.append(name)
        except EmbeddingUnavailableError as error:
            return str(error)
        return None

    def _tag_ai_generated(self, name: str, data: bytes, existing: Row) -> bool:
        """Add the ``ai info`` tag to a current record whose file says it is AI-generated."""
        if self.AI_INFO_TAG in existing["tags"] or not self.inspector.is_ai_generated(data):
            return False
        self.images.update_metadata(
            name,
            existing["caption"],
            self.rules.with_tags(existing["tags"], [self.AI_INFO_TAG]),
            hidden=existing["hidden"],
        )
        return True

    def _embed_if_stale(self, name: str, data: bytes, existing: Row) -> bool:
        """Embed a current record again when its embedding came from another model."""
        if not self.embedder or existing.get("embedding_model") == self.embedder.model_name:
            return False
        self.images.save_embedding(name, self.embedder.embed_image(data), self.embedder.model_name)
        return True

    def backfill(self) -> dict[str, Any]:
        """Analyze unindexed, changed, or other-model files while skipping current records.

        A re-analyzed image keeps its ``ai modified`` tag.

        Current records are not re-analyzed, but AI-generated ones missing the
        ``ai info`` tag get it added, and ones without an embedding from the
        current model get one (on the GPU; left for later if it is unavailable).
        """
        indexed = {item["name"]: item for item in self.images.list(hidden=None)}
        analyzed, ai_tagged, embedded = [], [], []
        skipped = 0
        embedding_error = None
        for path in self.storage.image_files():
            data = path.read_bytes()
            existing = indexed.get(path.name)
            if self._is_current(existing, data):
                skipped += 1
                if self._tag_ai_generated(path.name, data, existing):
                    ai_tagged.append(path.name)
                embedding_error = embedding_error or self._embed_current(path.name, data, existing, embedded)
                continue
            modified = bool(existing) and self.AI_MODIFIED_TAG in existing["tags"]
            self.store(path.name, data, self.analyze(data, modified))
            analyzed.append(path.name)
        return {
            "analyzed_count": len(analyzed),
            "skipped_count": skipped,
            "analyzed": analyzed,
            "ai_tagged_count": len(ai_tagged),
            "ai_tagged": ai_tagged,
            "embedded_count": len(embedded),
            **({"embedding_error": embedding_error} if embedding_error else {}),
        }


class ImageCollectionService:
    """Operations shared by the visible library and the Hidden Vault.

    Each subclass is bound to one side of the ``hidden`` flag and refuses to
    touch images that belong to the other side.
    """

    HIDDEN: bool
    WRONG_COLLECTION_MESSAGE: str
    AI_INFO_REQUIRED_MESSAGE = (
        f"The {ImageIndexer.AI_INFO_TAG!r} tag cannot be removed: this image's embedded "
        "metadata marks it as AI-generated."
    )

    def __init__(
        self,
        storage: ImageStorage,
        images: ImageRepository,
        rules: MetadataRules,
        inspector: ImageInspector,
        showcase: ShowcaseSorter | None = None,
    ) -> None:
        self.storage = storage
        self.images = images
        # Slots newly visible images into a saved similarity order, if there is one.
        self.showcase = showcase
        self.rules = rules
        self.inspector = inspector

    def path(self, name: str) -> Path:
        """Return the file for an image in this collection or reject access."""
        path = self.storage.existing_path(name)
        if self.images.is_hidden(name) != self.HIDDEN:
            raise PermissionError(self.WRONG_COLLECTION_MESSAGE)
        return path

    def get(self, name: str) -> Row:
        row = self.images.get(name, hidden=self.HIDDEN)
        if row is None:
            raise FileNotFoundError(f"Image {name!r} was not found.")
        return row

    def list(self) -> list[Row]:
        return self.images.list(hidden=self.HIDDEN)

    def update_metadata(self, name: str, change: MetadataChange) -> Row:
        """Explicitly edit a caption and/or searchable tags.

        AI-generated images always keep the ``ai info`` tag: removing it is
        rejected, and an image that lacks it gets it back on any edit.
        """
        path = self.path(name)
        if change.is_empty:
            raise ValueError("Provide a caption, add_tags, or remove_tags change.")
        current = self.get(name)
        caption = (
            current["caption"] if change.caption is None else self.rules.caption(change.caption)
        )
        tags = self.rules.edited_tags(current["tags"], change.add_tags, change.remove_tags)
        ai_tag = ImageIndexer.AI_INFO_TAG
        if ai_tag not in tags and self.inspector.is_ai_generated(path.read_bytes()):
            if ai_tag in current["tags"]:
                raise ValueError(self.AI_INFO_REQUIRED_MESSAGE)
            tags = self.rules.with_tags(tags, [ai_tag])
        return self.images.update_metadata(name, caption, tags, hidden=self.HIDDEN)

    def remove(self, name: str) -> dict[str, str]:
        """Delete an image and its metadata, restoring the file on failure."""
        with self.storage.removing(self.path(name)):
            self.images.delete(name)
        return {"status": "deleted", "removed_name": name}

    def _apply_batch(
        self, items: list[tuple[str, Callable[[], Row]]], result_key: str
    ) -> dict[str, Any]:
        """Apply each change on its own, reporting failures instead of stopping."""
        if not items:
            raise ValueError("Provide at least one image change.")
        if len(items) > AppConfig.BATCH_MAX_IMAGES:
            raise ValueError(f"Change at most {AppConfig.BATCH_MAX_IMAGES} images at a time.")
        succeeded, failed = [], []
        for name, apply in items:
            try:
                succeeded.append(apply())
            except (FileNotFoundError, FileExistsError, PermissionError, ValueError) as error:
                failed.append({"name": name, "error": str(error)})
        return {
            f"{result_key}_count": len(succeeded),
            "failed_count": len(failed),
            result_key: succeeded,
            "failed": failed,
        }

    def update_metadata_many(self, changes: list[tuple[str, MetadataChange]]) -> dict[str, Any]:
        """Edit captions and tags of many images in this collection in one call."""
        return self._apply_batch(
            [
                (name, lambda name=name, change=change: summarize(self.update_metadata(name, change)))
                for name, change in changes
            ],
            "updated",
        )

    def remove_many(self, names: list[str]) -> dict[str, Any]:
        """Delete many images in this collection, reporting each failure instead of stopping."""
        clean_names = unique_names(names, NO_IMAGE_NAMES)
        return self._apply_batch(
            [(name, lambda name=name: self.remove(name)["removed_name"]) for name in clean_names],
            "removed",
        )


class VisibleImageService(ImageCollectionService):
    """The public library: ingest, rename, favorites, and public delivery."""

    HIDDEN = False
    WRONG_COLLECTION_MESSAGE = "Hidden images require authentication."
    RENAME_STEM_PATTERN = re.compile(r"\w+", re.ASCII)

    def __init__(
        self,
        storage: ImageStorage,
        images: ImageRepository,
        rules: MetadataRules,
        decoder: ImagePayloadDecoder,
        indexer: ImageIndexer,
        inspector: ImageInspector,
        max_fetch_images: int,
        max_fetch_bytes: int,
        showcase: ShowcaseSorter | None = None,
        drawings: LocalDrawings | None = None,
    ) -> None:
        super().__init__(storage, images, rules, inspector, showcase)
        self.decoder = decoder
        self.indexer = indexer
        self.max_fetch_images = max_fetch_images
        self.max_fetch_bytes = max_fetch_bytes
        self.drawings = drawings or LocalDrawings(LocalImageModel(""))

    # The shapes a drawn image can take, as width / height.
    DRAWING_SHAPES = {"landscape": 1.5, "square": 1.0, "portrait": 2 / 3}
    PROMPT_MAX_LENGTH = 2_000
    DRAWING_NAME_WORDS = 6

    def drawing_availability(self) -> dict[str, Any]:
        return self.drawings.availability()

    def draw(self, prompt: str, shape: str = "landscape", name: str | None = None) -> dict[str, Any]:
        """Have Luna Sentia's image model draw ``prompt`` in the background; once drawn it is added to the library
        as an upload is (captioned, tagged, named from the prompt unless ``name`` is given)."""
        prompt = (prompt or "").strip()
        if not prompt:
            raise ValueError("Describe the image to draw.")
        if len(prompt) > self.PROMPT_MAX_LENGTH:
            raise ValueError(f"Describe the image in at most {self.PROMPT_MAX_LENGTH} characters.")
        if shape not in self.DRAWING_SHAPES:
            raise ValueError(f"shape must be one of {', '.join(self.DRAWING_SHAPES)}.")
        words = re.findall(r"[a-z0-9]+", prompt.casefold())[: self.DRAWING_NAME_WORDS]
        requested = (name or "").strip() or "_".join(words or ["drawing"]) + ".png"
        return self.drawings.start(prompt, prompt, lambda picture: self.upload(requested, picture),
                                   self.DRAWING_SHAPES[shape])

    def drawing(self, drawing_id: str) -> dict[str, Any]:
        found = self.drawings.get(drawing_id)
        if found is None:
            raise FileNotFoundError("No such drawing; it may have finished a while ago.")
        return found

    def ingest(self, name: str, content_base64: str, replace: bool = False) -> Row:
        """Create or replace an image from Base64 under exactly ``name``."""
        return self.ingest_bytes(name, self.decoder.decode_base64(content_base64), replace)

    def ingest_bytes(self, name: str, data: bytes, replace: bool = False) -> Row:
        """Create or replace an image and persist matching AI metadata."""
        path = self.storage.path(name)
        self.decoder.validate(name, data)
        exists = path.is_file()
        if replace and not exists:
            raise FileNotFoundError(f"Image {name!r} was not found.")
        if replace and self.images.is_hidden(name):
            raise PermissionError(self.WRONG_COLLECTION_MESSAGE)
        if not replace and exists:
            raise FileExistsError(f"Image {name!r} already exists; use modify_image.")
        analysis = self.indexer.analyze(data, modified=replace)
        with self.storage.writing(path, data):
            stored = self.indexer.store(name, data, analysis)
        # A replacement keeps its place; a new image joins its look-alikes.
        if not replace and self.showcase:
            self.showcase.place(name)
        return stored

    def upload(self, requested_name: str | None, data: bytes) -> dict[str, Any]:
        """Add chat-supplied bytes, adapting the name instead of rejecting it.

        The extension follows the detected format, a taken name gets a numeric
        suffix, and bytes identical to a visible image are reported as a
        duplicate rather than stored twice (LLM clients often retry uploads).
        """
        detected = self.decoder.detect_format(data)
        duplicate = self.images.find_visible_by_content(hashlib.sha256(data).hexdigest())
        if duplicate is not None:
            return {
                "status": "duplicate",
                "message": f"This image is already stored as {duplicate['name']!r}.",
                **duplicate,
            }
        name = self.storage.available_name(self.decoder.name_for(requested_name, detected))
        result = {"status": "created", **self.ingest_bytes(name, data)}
        if requested_name and name != requested_name:
            result["requested_name"] = requested_name
        return result

    def copies(self, data: bytes, hidden: bool = False) -> dict[str, Any]:
        """Whether these bytes are already stored among the visible (or hidden) images.

        ``same`` lists stored images that are this picture: identical bytes, or the same
        picture resized, re-compressed or brightened (a near-identical pixel hash). ``alike``
        lists others that look like it by their SigLIP 2 embedding, such as a crop or
        another shot of the same scene, for a person to judge; it is empty without a GPU.
        """
        self.decoder.detect_format(data)
        same = self._same_pictures(data, hidden)
        alike: list[dict[str, Any]] = []
        note = None
        embedder = self.indexer.embedder
        if embedder is not None:
            try:
                embedding = embedder.embed_image(data)
                taken = {item["name"] for item in same}
                alike = [
                    {**self._copy_fields(row, hidden), "similarity": round(float(row["similarity"]), 3)}
                    for row in self.images.looks_alike(embedding, embedder.model_name, hidden, LOOKS_ALIKE, ALIKE_LIMIT + len(taken))
                    if row["name"] not in taken
                ][:ALIKE_LIMIT]
            except EmbeddingUnavailableError as error:
                note = f"Look-alikes were not checked: {error}"
        result = {"exists": bool(same), "same": same, "alike": alike}
        return {**result, "note": note} if note else result

    def _same_pictures(self, data: bytes, hidden: bool) -> list[dict[str, Any]]:
        """Stored visible (or hidden) images that are this picture: identical bytes first, then near-identical pixels."""
        same: list[dict[str, Any]] = []
        exact = self.images.find_by_content(hashlib.sha256(data).hexdigest(), hidden=hidden)
        if exact is not None:
            same.append({**self._copy_fields(exact, hidden), "how": "identical bytes"})
        mine = pixel_hash(data)
        for row in self.images.pixel_hashes(hidden):
            stored = row["pixel_hash"]
            if stored is None:
                # Stored before pixel hashes existed: made now, once.
                try:
                    stored = pixel_hash(self.storage.existing_path(row["name"]).read_bytes())
                except (OSError, ValueError):
                    continue
                self.images.save_pixel_hash(row["name"], stored)
            if row["name"] != (exact or {}).get("name") and same_picture(mine, bytes(stored)):
                same.append({**self._copy_fields(row, hidden), "how": "same picture, saved differently"})
        return same

    @staticmethod
    def _copy_fields(row: Row, hidden: bool) -> dict[str, Any]:
        """What a match shows: a hidden image only by name, never by link."""
        fields = ("name", "caption") if hidden else ("name", "image_id", "public_url", "caption")
        return {key: (str(row[key]) if key == "image_id" else row[key]) for key in fields if key in row}

    def add_hidden(self, requested_name: str | None, data: bytes, tags: list[str] | None = None) -> dict[str, Any]:
        """Store new bytes straight into the Hidden Vault, never visible for a moment, with extra tags.

        The same picture as a hidden image (identical bytes, or saved differently: resized,
        re-compressed) is reported as that duplicate. The same as a visible image, it is
        stored again as a hidden copy: the visible one stays as it is.
        """
        tags = list(tags or [])
        if not all(isinstance(tag, str) for tag in tags):
            raise ValueError("tags must be a list of strings.")
        detected = self.decoder.detect_format(data)
        # The same picture, even saved differently (resized, re-compressed), is not hidden twice.
        same = self._same_pictures(data, hidden=True)
        if same:
            return {"status": "duplicate", "message": f"This picture is already hidden as {same[0]['name']!r}.", **same[0]}
        name = self.storage.available_name(self.decoder.name_for(requested_name, detected))
        self.decoder.validate(name, data)
        analysis = self.indexer.analyze(data)
        path = self.storage.path(name)
        with self.storage.writing(path, data):
            stored = self.indexer.store(name, data, analysis, hidden=True)
        if tags:
            stored = self.images.update_metadata(
                name, stored["caption"], self.rules.with_tags(stored["tags"], tags), hidden=True
            )
        return {"status": "created", **stored}

    # Tags that say what an image is or who uses it; never dropped to make room for another.
    KEPT_TAGS = frozenset({ImageIndexer.AI_INFO_TAG, ImageIndexer.AI_MODIFIED_TAG})

    def tag_for_app(self, image_ids: list[str], tags: list[str]) -> dict[str, Any]:
        """Add a companion app's tags (e.g. "luna vibia") to the images it uses.

        Each image is tagged in the gallery that holds it, whoever's that is, since
        apps share the owner's placeholders and room pictures. An image that already
        has every tag is left untouched. When an image is at the tag limit, its last
        ordinary tags make room: system and app tags are never dropped.
        """
        if not isinstance(image_ids, list) or not all(isinstance(item, str) for item in image_ids):
            raise ValueError("image_ids must be a list of strings.")
        if not isinstance(tags, list) or not all(isinstance(tag, str) for tag in tags):
            raise ValueError("tags must be a list of strings.")
        MetadataRules.require_lowercase_tags(tags, "tags")
        wanted = self.rules.normalize_tags(tags)
        ids = unique_names([item.strip().lower() for item in image_ids], "Provide at least one image ID.")
        if len(ids) > AppConfig.BATCH_MAX_IMAGES:
            raise ValueError(f"Tag at most {AppConfig.BATCH_MAX_IMAGES} images at a time.")
        tagged, failed = [], []
        for image_id in ids:
            holder = self.images.user_of_image_id(image_id)
            if holder is None:
                failed.append({"image_id": image_id, "error": f"No image has ID {image_id}."})
                continue
            with tenancy.acting_as(holder):
                name = self.images.name_for_image_id(image_id)
                row = self.images.get(name, hidden=self.HIDDEN) if name else None
                if row is None:
                    failed.append({"image_id": image_id, "error": "The image is hidden or gone."})
                    continue
                missing = [tag for tag in wanted if tag not in row["tags"]]
                if missing:
                    row = self.images.update_metadata(
                        name, row["caption"], self._with_kept_tags(row["tags"], missing), hidden=self.HIDDEN
                    )
            tagged.append({"image_id": image_id, "name": row["name"], "tags": row["tags"], "added": missing})
        return {"tagged_count": len(tagged), "failed_count": len(failed), "tagged": tagged, "failed": failed}

    def _with_kept_tags(self, current: list[str], extra: list[str]) -> list[str]:
        """``current`` plus ``extra``, dropping trailing ordinary tags past the limit."""
        tags = list(current)
        kept = self.KEPT_TAGS | {tag for tag in tags if tag.startswith("luna ")}
        while len(tags) + len(extra) > self.rules.max_tags:
            droppable = [index for index, tag in enumerate(tags) if tag not in kept]
            if not droppable:
                raise ValueError(f"Images can have at most {self.rules.max_tags} tags.")
            del tags[droppable[-1]]
        return [*tags, *extra]

    def rename(self, name: str, new_name: str) -> dict[str, Any]:
        """Rename an image, keeping its extension, immutable ID, and public URL."""
        source = self.path(name)
        destination = self.storage.path(new_name)
        if not self.RENAME_STEM_PATTERN.fullmatch(destination.stem):
            raise ValueError(
                "The new filename may contain only letters, numbers, and "
                "underscores before the image extension."
            )
        if source == destination:
            raise ValueError("The new image name must be different from the current name.")
        if source.suffix.lower() != destination.suffix.lower():
            raise ValueError("Renaming cannot change the image file extension.")
        if destination.exists():
            raise FileExistsError(f"Image {new_name!r} already exists.")
        with self.storage.renaming(source, destination):
            metadata = self.images.rename(name, new_name)
        return {"status": "renamed", "old_name": name, **metadata}

    def metadata(self, name: str) -> dict[str, Any]:
        """Return the stored record plus everything embedded in the image file."""
        path = self.path(name)
        return {**self.get(name), **self.inspector.inspect(path.read_bytes())}

    def _describe(self, row: Row, detail: str) -> Row:
        """Combine one record with its embedded metadata at the requested detail."""
        try:
            inspected = self.inspector.inspect(self.storage.existing_path(row["name"]).read_bytes())
        except (OSError, ValueError, SyntaxError):
            return {**summarize(row), "embedded": {"error": "The image file could not be read."}}
        if detail == "full":
            return {**row, **inspected}
        return {**summarize(row), "embedded": self.inspector.summarize(inspected)}

    def metadata_page(
        self,
        limit: int,
        offset: int,
        max_limit: int,
        names: list[str] | None = None,
        detail: str = "summary",
    ) -> dict[str, Any]:
        """Return stored and embedded metadata for a page or an explicit batch.

        Full detail is capped at ``AppConfig.FULL_DETAIL_MAX_IMAGES`` because complete
        EXIF and C2PA output is large; summaries allow up to ``max_limit``.
        """
        if detail not in ("summary", "full"):
            raise ValueError('detail must be "summary" or "full".')
        max_limit = min(max_limit, AppConfig.FULL_DETAIL_MAX_IMAGES) if detail == "full" else max_limit
        if names is None:
            rows = self.list()
            limit, offset = min(max(limit, 1), max_limit), max(offset, 0)
            selected = rows[offset : offset + limit]
            return page([self._describe(row, detail) for row in selected], len(rows), offset)
        if any(not isinstance(name, str) for name in names):
            raise ValueError(NAMES_NOT_STRINGS)
        clean_names = unique_names(names, NO_IMAGE_NAMES)
        if len(clean_names) > max_limit:
            raise ValueError(f"Request metadata for at most {max_limit} images at a time.")
        rows = [self.images.get(name, hidden=False) for name in clean_names]
        result = page(
            [self._describe(row, detail) for row in rows if row is not None],
            len(clean_names),
            0,
        )
        unavailable = [name for name, row in zip(clean_names, rows) if row is None]
        if unavailable:
            result["unavailable"] = unavailable
        return result

    def rename_many(self, renames: list[tuple[str, str]]) -> dict[str, Any]:
        """Rename many visible images in order, so chained renames work."""

        def rename(name: str, new_name: str) -> Row:
            renamed = self.rename(name, new_name)
            return {"old_name": name, "name": renamed["name"], "public_url": renamed["public_url"]}

        return self._apply_batch(
            [
                (name, lambda name=name, new_name=new_name: rename(name, new_name))
                for name, new_name in renames
            ],
            "renamed",
        )

    def favorites(self) -> list[Row]:
        return self.images.list_favorites()

    def stats(self, top_tags: int = 10) -> dict[str, Any]:
        """Summarize the visible library from stored metadata, without opening files.

        AI counts follow the system tags: ``ai info`` marks images whose embedded
        provenance says AI made them, ``ai modified`` marks replaced images.
        """
        rows = self.list()
        total_bytes = sum(row["size_bytes"] for row in rows)
        formats = Counter(Path(row["name"]).suffix.lstrip(".").lower() or "unknown" for row in rows)
        tags = Counter(tag for row in rows for tag in row["tags"])
        largest = max(rows, key=lambda row: row["size_bytes"], default=None)
        updated = sorted(str(row["updated_at"]) for row in rows)
        return {
            "total_images": len(rows),
            "favorite_count": sum(1 for row in rows if row["favorite"]),
            "ai_generated_count": sum(1 for row in rows if ImageIndexer.AI_INFO_TAG in row["tags"]),
            "ai_modified_count": sum(
                1 for row in rows if ImageIndexer.AI_MODIFIED_TAG in row["tags"]
            ),
            "total_size_bytes": total_bytes,
            "total_size": self.human_bytes(total_bytes),
            "average_size_bytes": total_bytes // len(rows) if rows else 0,
            "largest_image": (
                {
                    "name": largest["name"],
                    "size_bytes": largest["size_bytes"],
                    "size": self.human_bytes(largest["size_bytes"]),
                }
                if largest
                else None
            ),
            "formats": dict(formats.most_common()),
            "unique_tag_count": len(tags),
            "top_tags": [
                {"tag": tag, "count": count}
                for tag, count in tags.most_common(max(top_tags, 0))
            ],
            "oldest_updated_at": updated[0] if updated else None,
            "newest_updated_at": updated[-1] if updated else None,
        }

    @staticmethod
    def human_bytes(size: int) -> str:
        """Format a byte count with the largest binary unit that keeps it >= 1."""
        value = float(size)
        for unit in ("B", "KiB", "MiB", "GiB"):
            if value < 1024:
                return f"{size} B" if unit == "B" else f"{value:.1f} {unit}"
            value /= 1024
        return f"{value:.1f} TiB"

    def list_page(self, limit: int, offset: int, max_limit: int) -> dict[str, Any]:
        """Return one page of compact image summaries, newest first."""
        rows = self.list()
        limit, offset = min(max(limit, 1), max_limit), max(offset, 0)
        return page([summarize(row) for row in rows[offset : offset + limit]], len(rows), offset)

    def set_favorite(self, names: list[str], favorite: bool) -> dict[str, Any]:
        """Add visible images to Favorites or remove them."""
        clean_names = unique_names(names, "Select at least one image.")
        for name in clean_names:
            self.path(name)
        changed = self.images.set_favorite(clean_names, favorite)
        return {
            "status": "favorited" if favorite else "unfavorited",
            "names": changed,
            "count": len(changed),
        }

    def public_url(self, name: str) -> str:
        self.path(name)
        return self.get(name)["public_url"]

    def public_path(self, identifier: str) -> Path:
        """Resolve a stable image ID, with legacy filename compatibility."""
        return self.path(self.images.name_for_image_id(identifier) or identifier)

    def select_paths(
        self,
        names: list[str],
        max_images: int | None = None,
        max_bytes: int | None = None,
    ) -> list[Path]:
        """Resolve a bounded, deduplicated batch of visible image paths.

        Limits default to the chat-display bounds; callers that do not embed
        image bytes in a tool result (such as ZIP downloads) pass larger ones.
        """
        max_images = max_images or self.max_fetch_images
        max_bytes = max_bytes or self.max_fetch_bytes
        if isinstance(names, list) and any(not isinstance(name, str) for name in names):
            raise ValueError(NAMES_NOT_STRINGS)
        clean_names = unique_names(names, NO_IMAGE_NAMES)
        if len(clean_names) > max_images:
            raise ValueError(f"Fetch at most {max_images} images at a time.")
        paths = [self.path(name) for name in clean_names]
        if sum(path.stat().st_size for path in paths) > max_bytes:
            raise ValueError(
                f"Selected images exceed the {self.format_bytes(max_bytes)} limit; "
                "request fewer images."
            )
        return paths

    @staticmethod
    def format_bytes(size: int) -> str:
        if size >= 1024**3 and size % 1024**3 == 0:
            return f"{size // 1024**3} GiB"
        return f"{size / 1024**2:.0f} MiB"


@dataclass(frozen=True)
class PreviewResult:
    """A rendered preview plus the text an LLM needs to describe and link it."""

    jpeg: bytes
    items: list[Row]
    unavailable: list[str] = field(default_factory=list)

    def summary(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "previewed": [
                {"number": number, **summarize(item, PREVIEW_FIELDS)}
                for number, item in enumerate(self.items, start=1)
            ],
        }
        if len(self.items) > 1:
            result["note"] = "Numbers match the labels on the contact sheet."
        if self.unavailable:
            result["unavailable"] = self.unavailable
            result["unavailable_reason"] = "Not found, renamed, or not visible; re-run search_images."
        return result


class ImagePreviewService:
    """Render chat previews of visible images, skipping names that cannot be shown.

    A stale or hidden name is reported rather than failing the batch, and the
    original files' combined size is not limited because only downscaled
    copies are sent, decoded one image at a time.
    """

    def __init__(self, visible: VisibleImageService, renderer: PreviewRenderer, max_images: int) -> None:
        self.visible = visible
        self.renderer = renderer
        self.max_images = max_images

    def preview(self, names: list[str]) -> PreviewResult:
        if isinstance(names, list) and any(not isinstance(name, str) for name in names):
            raise ValueError(NAMES_NOT_STRINGS)
        clean_names = unique_names(names, NO_IMAGE_NAMES)
        if len(clean_names) > self.max_images:
            raise ValueError(
                f"Preview at most {self.max_images} images at a time; "
                "use delivery='zip' to download more."
            )
        paths, items, unavailable = [], [], []
        for name in clean_names:
            try:
                path, item = self.visible.path(name), self.visible.get(name)
            except (FileNotFoundError, PermissionError, ValueError):
                unavailable.append(name)
                continue
            paths.append(path)
            items.append(item)
        if not paths:
            raise FileNotFoundError(
                f"None of the requested images are available: {', '.join(unavailable)}. "
                "Re-run search_images or list_images for current names."
            )
        return PreviewResult(self.renderer.render(paths), items, unavailable)


class ImageDownloadService:
    """Package visible images as a ZIP behind a short-lived public download link.

    Archives are never embedded in tool results: MCP clients reject large
    messages, and chat apps cannot hand an embedded blob to the user as a file.
    """

    DOWNLOAD_PATH = "/api/downloads/"

    def __init__(
        self,
        visible: VisibleImageService,
        store: DownloadStore,
        urls: PublicURLService,
        max_images: int,
        max_bytes: int,
    ) -> None:
        self.visible = visible
        self.store = store
        self.urls = urls
        self.max_images = max_images
        self.max_bytes = max_bytes

    def create_zip(self, names: list[str]) -> dict[str, Any]:
        """Archive the named visible images and return their download link."""
        base_url = self.urls.base_url()
        paths = self.visible.select_paths(names, self.max_images, self.max_bytes)
        ticket = self.store.create(paths)
        return {
            "status": "zip_ready",
            "download_url": f"{base_url}{self.DOWNLOAD_PATH}{ticket.token}",
            "file_name": ticket.file_name,
            "image_count": ticket.image_count,
            "size_bytes": ticket.size_bytes,
            "expires_at": ticket.expires_at_iso,
            "names": [path.name for path in paths],
        }

    def archive(self, token: str) -> tuple[DownloadTicket, Path]:
        """Return the live ticket and archive file for a download token."""
        return self.store.resolve(token), self.store.archive_path(token)


class UploadLinkService:
    """Let HTTP-capable clients upload file bytes instead of Base64 tool arguments.

    LLMs cannot emit megabytes of Base64, but agents with a shell or code
    sandbox can POST a local file to a single-use link.
    """

    UPLOAD_PATH = "/api/uploads/"

    def __init__(
        self,
        visible: VisibleImageService,
        store: UploadLinkStore,
        urls: PublicURLService,
        max_bytes: int,
    ) -> None:
        self.visible = visible
        self.store = store
        self.urls = urls
        self.max_bytes = max_bytes

    def create_link(self, name: str, replace: bool = False) -> dict[str, Any]:
        if replace:
            self.visible.path(name)
        ticket = self.store.create(name, replace)
        url = f"{self.urls.base_url()}{self.UPLOAD_PATH}{ticket.token}"
        return {
            "status": "upload_link_ready",
            "upload_url": url,
            "method": "POST",
            "name": name,
            "replace": replace,
            "max_bytes": self.max_bytes,
            "expires_at": ticket.expires_at_iso,
            "usage": (
                "POST the raw file bytes or a multipart form field named 'file'. "
                "The link works once."
            ),
            "curl_example": f"curl -fsS -F 'file=@/path/to/image' '{url}'",
        }

    def receive(self, token: str, data: bytes, file_name: str | None = None) -> dict[str, Any]:
        """Store the uploaded bytes for a claimed ticket; failed attempts can retry."""
        ticket = self.store.claim(token)
        with tenancy.acting_as(ticket.user):
            try:
                if ticket.replace:
                    return {"status": "modified", **self.visible.ingest_bytes(ticket.name, data, replace=True)}
                return self.visible.upload(ticket.name or file_name, data)
            except BaseException:
                self.store.release(ticket)
                raise


class HiddenImageService(ImageCollectionService):
    """The authenticated Hidden Vault: list, edit, delete, hide, and restore."""

    HIDDEN = True
    WRONG_COLLECTION_MESSAGE = "Only hidden images can use this route."

    def set_hidden(self, names: list[str], hidden: bool) -> dict[str, Any]:
        """Move images into or out of the logical Hidden Vault."""
        clean_names = unique_names(names, "Select at least one image.")
        for name in clean_names:
            self.storage.existing_path(name)
        changed = self.images.set_hidden(clean_names, hidden)
        if not hidden and self.showcase:
            for name in changed:
                self.showcase.place(name)
        return {
            "status": "hidden" if hidden else "restored",
            "names": changed,
            "count": len(changed),
        }


class SearchService:
    """Search visible metadata with normalized text and tags."""

    def __init__(
        self,
        images: ImageRepository,
        rules: MetadataRules,
        limit_max: int,
        embedder: SiglipEmbedder | None = None,
    ) -> None:
        self.images = images
        self.rules = rules
        self.limit_max = limit_max
        self.embedder = embedder

    def search(
        self,
        query: str,
        tags: list[str] | None,
        match_all_tags: bool,
        limit: int,
        offset: int,
        exclude_tags: list[str] | None = None,
    ) -> dict[str, Any]:
        normalized_query = self.rules.search_query(query)
        normalized_tags = self.rules.normalize_tags(tags) if tags else []
        normalized_excluded = self.rules.normalize_tags(exclude_tags) if exclude_tags else []
        if not normalized_query and not normalized_tags and not normalized_excluded:
            raise ValueError("Provide a meaningful query, at least one tag, or tags to exclude.")
        limit, offset = min(max(limit, 1), self.limit_max), max(offset, 0)
        count, results = self.images.search(
            normalized_query, normalized_tags, match_all_tags, limit, offset, normalized_excluded
        )
        next_offset = offset + len(results)
        return {
            "query": query,
            "normalized_query": normalized_query,
            "count": count,
            "next_offset": next_offset if next_offset < count else None,
            "results": results,
        }

    def semantic(self, query: str, limit: int, offset: int) -> dict[str, Any]:
        """Rank visible images by how close their embeddings are to the query's."""
        query = query.strip()
        if not query:
            raise ValueError("Describe what to look for.")
        if self.embedder is None:
            raise ValueError("Semantic search is not available: no embedding model is configured.")
        limit, offset = min(max(limit, 1), self.limit_max), max(offset, 0)
        try:
            embedding = self.embedder.embed_text(query)
        except EmbeddingUnavailableError as error:
            raise ValueError(f"Semantic search is not available right now: {error}") from error
        count, results = self.images.semantic_search(
            embedding, self.embedder.model_name, limit, offset
        )
        next_offset = offset + len(results)
        return {
            "query": query,
            "model": self.embedder.model_name,
            "count": count,
            "next_offset": next_offset if next_offset < count else None,
            "results": results,
        }


class VisiaService:
    """Facade grouping every Luna Visia use case for the transport adapters."""

    def __init__(
        self,
        visible: VisibleImageService,
        hidden: HiddenImageService,
        search: SearchService,
        indexer: ImageIndexer,
        urls: PublicURLService,
        downloads: ImageDownloadService,
        uploads: UploadLinkService,
        previews: ImagePreviewService,
        showcase: ShowcaseSorter,
    ) -> None:
        self.visible = visible
        self.hidden = hidden
        self.search = search
        self.indexer = indexer
        self.urls = urls
        self.downloads = downloads
        self.uploads = uploads
        self.previews = previews
        self.showcase = showcase
        # The owner's images that everyone starts with; set once the database is ready.
        self.starter = None

    @classmethod
    def create(
        cls,
        config: AppConfig,
        images: ImageRepository,
        public_urls: PublicURLRepository,
        analyzer: OllamaVisionAnalyzer,
        embedder: SiglipEmbedder | None = None,
    ) -> "VisiaService":
        """Wire the use cases around the given persistence and analysis adapters."""
        rules = MetadataRules(config.max_tags, config.search_stop_words)
        storage = ImageStorage(config.image_dir, set(config.allowed_formats))
        urls = PublicURLService(public_urls)
        # Public links are served by this backend, so without a set address they start at it.
        urls.seed(config.public_base_url or config.mcp_public_url)
        inspector = ImageInspector()
        indexer = ImageIndexer(storage, images, analyzer, urls, inspector, rules, embedder)
        showcase = ShowcaseSorter(images)
        visible = VisibleImageService(
            storage,
            images,
            rules,
            ImagePayloadDecoder(config.allowed_formats, config.max_image_bytes),
            indexer,
            inspector,
            config.max_fetch_images,
            config.max_fetch_bytes,
            showcase,
            LocalDrawings(LocalImageModel(config.imagegen_url)),
        )
        return cls(
            visible=visible,
            hidden=HiddenImageService(storage, images, rules, inspector, showcase),
            search=SearchService(images, rules, config.search_limit_max, embedder),
            indexer=indexer,
            urls=urls,
            downloads=ImageDownloadService(
                visible,
                DownloadStore(
                    config.download_dir,
                    config.download_ttl_seconds,
                    config.max_download_store_bytes,
                ),
                urls,
                config.max_archive_images,
                config.max_archive_bytes,
            ),
            uploads=UploadLinkService(
                visible, UploadLinkStore(config.upload_ttl_seconds), urls, config.max_image_bytes
            ),
            previews=ImagePreviewService(
                visible, PreviewRenderer(config.display_max_edge), config.max_fetch_images
            ),
            showcase=showcase,
        )
