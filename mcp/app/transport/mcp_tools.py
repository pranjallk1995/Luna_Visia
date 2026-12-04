"""MCP tools that let LLM clients manage Luna Visia images."""

from collections.abc import Callable
from typing import Annotated, Any, Literal

import anyio
from mcp.server.fastmcp import FastMCP, Image as MCPImage
from pydantic import BaseModel, ConfigDict, WithJsonSchema

from app.core.models import MetadataChange, MetadataRules
from app.integrations.remote import ImageSourceResolver
from app.services.application import VisiaService


# ChatGPT passes attachments to parameters listed here as {download_url, file_id}.
FILE_PARAMS_META = {"openai/fileParams": ["file"]}


class FileReference(BaseModel):
    """A client-hosted attachment, as passed by ChatGPT for file parameters."""

    model_config = ConfigDict(extra="allow")

    download_url: str
    file_id: str | None = None


# Inline (no $ref) so every LLM client can read the parameter shape.
FileInput = Annotated[
    FileReference | None,
    WithJsonSchema(
        {
            "anyOf": [
                {
                    "type": "object",
                    "properties": {
                        "download_url": {"type": "string"},
                        "file_id": {"type": "string"},
                    },
                    "required": ["download_url"],
                },
                {"type": "null"},
            ],
            "description": "An attached image file passed by the chat client.",
        }
    ),
]


class MetadataUpdate(BaseModel):
    """One image's caption and tag change within a batch."""

    name: str
    caption: str | None = None
    add_tags: list[str] | None = None
    remove_tags: list[str] | None = None


class RenameRequest(BaseModel):
    """One image rename within a batch."""

    name: str
    new_name: str


TAG_LIST_SCHEMA = {"type": "array", "items": {"type": "string"}}

MetadataUpdates = Annotated[
    list[MetadataUpdate],
    WithJsonSchema(
        {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "caption": {"type": "string"},
                    "add_tags": TAG_LIST_SCHEMA,
                    "remove_tags": TAG_LIST_SCHEMA,
                },
                "required": ["name"],
            },
            "description": "One entry per image: its exact name and the changes to apply.",
        }
    ),
]

RenameRequests = Annotated[
    list[RenameRequest],
    WithJsonSchema(
        {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"name": {"type": "string"}, "new_name": {"type": "string"}},
                "required": ["name", "new_name"],
            },
            "description": "One entry per image: its exact current name and the new name.",
        }
    ),
]


async def offload[Result](function: Callable[..., Result], *args: Any) -> Result:
    """Run slow, blocking work (vision analysis, archives) off the event loop.

    FastMCP calls synchronous tools on the event loop, so a blocking tool would
    stall every other request, including the web UI and health checks.
    """
    return await anyio.to_thread.run_sync(function, *args)


class VisiaMCPTools:
    """Register Luna Visia's MCP tool surface on a FastMCP server.

    Hidden images are never reachable through these public tools.
    """

    def __init__(
        self,
        server: FastMCP,
        service: VisiaService,
        sources: ImageSourceResolver,
    ) -> None:
        self.server = server
        self.service = service
        self.sources = sources
        self._register_library_tools()
        self._register_delivery_tools()
        self._register_mutation_tools()

    def preview(self, names: list[str]) -> list:
        """Render a preview as image content plus a JSON key to its tiles."""
        result = self.service.previews.preview(names)
        return [MCPImage(data=result.jpeg, format="jpeg"), result.summary()]

    async def with_preview(self, listing: dict[str, Any], items_key: str, include_preview: bool):
        """Return ``listing``, adding a contact sheet of its first images on request."""
        names = [item["name"] for item in listing[items_key]][: self.service.previews.max_images]
        if not include_preview or not names:
            return listing
        image, summary = await offload(self.preview, names)
        return [listing, image, {"preview": summary}]

    def _register_library_tools(self) -> None:
        server, visible, search, indexer = (
            self.server,
            self.service.visible,
            self.service.search,
            self.service.indexer,
        )

        @server.tool()
        async def list_images(limit: int = 50, offset: int = 0, include_preview: bool = False):
            """List visible images in gallery order, one page at a time.

            Gallery order is newest first, or the showcase order saved by
            sort_images.

            Each image has its exact name, caption, tags, favorite flag, size, and
            public_url. Follow next_offset for the next page (it is null on the
            last page). Set include_preview=true to also get a numbered contact
            sheet of the first 20 images on the page.
            """
            listing = visible.list_page(limit, offset, self.service.search.limit_max)
            return await self.with_preview(listing, "images", include_preview)

        @server.tool()
        async def search_images(
            query: str = "",
            tags: list[str] | None = None,
            match_all_tags: bool = False,
            limit: int = 50,
            offset: int = 0,
            include_preview: bool = False,
            exclude_tags: list[str] | None = None,
        ):
            """Search visible filenames, captions, and tags without opening files.

            exclude_tags leaves out images carrying any of those tags; it can be
            the only filter, e.g. exclude_tags=["ai info"] finds every image not
            marked as AI-generated.
            Images other Luna apps use carry that app's tag: "luna vibia" (track
            cover art), "luna vita" (food images), "luna lumia" (room and light
            pictures); e.g. tags=["luna vibia"] lists every cover, and
            update_images_metadata edits many of them at once.
            Tags must be lowercase; a tag containing capital letters is rejected.
            Results include each image's public_url; follow next_offset for more.
            Set include_preview=true to also get a numbered contact sheet of the
            first 20 results.
            """
            MetadataRules.require_lowercase_tags(tags, "tags")
            MetadataRules.require_lowercase_tags(exclude_tags, "exclude_tags")
            results = search.search(query, tags, match_all_tags, limit, offset, exclude_tags)
            return await self.with_preview(results, "results", include_preview)

        @server.tool()
        async def semantic_search_images(
            query: str,
            limit: int = 30,
            offset: int = 0,
            include_preview: bool = False,
        ):
            """Find visible images by meaning, comparing what they look like with a description.

            Embeds the query with SigLIP 2 and ranks every embedded image by the
            cosine similarity of its image embedding, so it finds images whose
            filename, caption, and tags never use the query's words. Use it for
            concepts and moods ("italian food", "a quiet rainy evening"); use
            search_images for exact words and tags.
            Results are ranked best first with a "similarity" score and no cutoff,
            so the list always runs past the real matches: read the captions and
            keep only those that fit. Scores only compare results of one query.
            Images without an embedding yet are not searched; backfill_metadata
            adds them. Follow next_offset for more; include_preview=true adds a
            numbered contact sheet of the first 20 results. To hand the matches
            over as a file, pass their names to fetch_images with delivery="zip".
            """
            results = await offload(search.semantic, query, limit, offset)
            return await self.with_preview(results, "results", include_preview)

        @server.tool()
        async def get_image_metadata(name: str) -> dict[str, Any]:
            """Return all metadata for one visible image: stored and embedded.

            Includes the stored caption, tags, favorite flag, size, SHA-256,
            analysis model, timestamps, and public_url, plus what the file itself
            carries: format, dimensions, EXIF (camera, software, dates, GPS),
            PNG text chunks, XMP, and its C2PA content-credentials manifest.
            ai_generated and ai_signals say whether embedded provenance marks the
            image as made by generative AI; such images carry the "ai info" tag.
            C2PA signatures are reported, not verified, and missing provenance
            does not prove an image is not AI-generated (re-saving strips it).
            """
            return await offload(visible.metadata, name)

        @server.tool()
        async def list_image_metadata(
            limit: int = 50,
            offset: int = 0,
            names: list[str] | None = None,
            detail: Literal["summary", "full"] = "summary",
        ) -> dict[str, Any]:
            """Return metadata for many visible images at once, for bulk search and classification.

            Pages newest first like list_images (follow next_offset; null on the
            last page), or pass names for an exact batch; missing or hidden names
            are listed under "unavailable".
            - summary (up to 100 per call): name, caption, tags, favorite, size,
              updated_at, public_url, and an "embedded" object with format,
              dimensions, ai_generated, ai_signals, generator, camera, lens,
              captured_at, software, and gps when present.
            - full (up to 20 per call): the complete get_image_metadata output
              for each image, including all EXIF, XMP, and C2PA details.
            Prefer summary for scanning a library; fetch full only for images
            that need closer inspection.
            """
            return await offload(
                visible.metadata_page, limit, offset, search.limit_max, names, detail
            )

        @server.tool()
        async def get_gallery_stats(top_tags: int = 10) -> dict[str, Any]:
            """Return statistics for the visible library, computed from stored metadata.

            Includes total_images, favorite_count, ai_generated_count (images
            tagged "ai info" because embedded provenance marks them as AI-made),
            ai_modified_count (images replaced via modify_image), total and
            average size, the largest image, a count per file format,
            unique_tag_count, the top_tags most used tags, and the oldest and
            newest updated_at. Hidden images are not counted.
            """
            return await offload(visible.stats, top_tags)

        @server.tool()
        async def sort_images(
            order: Literal["similarity", "newest"] = "similarity", start: str | None = None
        ) -> dict[str, Any]:
            """Arrange the visible gallery for showcasing, or return it to newest first.

            - similarity: orders every visible image so neighbors look alike,
              by the cosine similarity of their SigLIP image embeddings, so
              alike images form runs. It starts from start (an exact image
              name) or the newest image. Images without an embedding yet are
              listed and shown first; backfill_metadata embeds them. The
              order is saved: the web gallery, Favorites, and list_images follow
              it. Images added or restored later are slotted in next to their
              most similar neighbors; sort again now and then to tidy the order.
            - newest: clears the saved order.
            Takes well under a second.
            """
            return await offload(self.service.showcase.sort, order, start)

        @server.tool()
        async def backfill_metadata() -> dict[str, Any]:
            """Analyze files missing current metadata; idempotent by hash/model.

            Also adds the "ai info" tag to already-indexed AI-generated images,
            and a SigLIP embedding (made on the GPU) to images missing one.
            """
            return await offload(indexer.backfill)

    def _register_delivery_tools(self) -> None:
        server, visible, urls, downloads = (
            self.server,
            self.service.visible,
            self.service.urls,
            self.service.downloads,
        )

        @server.tool()
        async def view_image(name: str):
            """Show a preview of one visible image, with its caption and public_url."""
            return await offload(self.preview, [name])

        @server.tool()
        def get_image_url(name: str) -> dict[str, str]:
            """Return the public HTTPS URL for one non-hidden stored image."""
            return {"name": name, "url": visible.public_url(name)}

        @server.tool()
        def set_public_base_url(public_base_url: str) -> dict[str, Any]:
            """Change the public HTTPS origin used by all Luna Visia image URLs.

            Supply the full externally reachable base, including any path prefix,
            for example https://device.tailnet.ts.net/vault. Every stored image URL
            is regenerated immediately; no service restart is required.
            """
            return urls.update(public_base_url)

        @server.tool()
        async def fetch_images(names: list[str], delivery: Literal["display", "zip"] = "display"):
            """Show visible images in chat, or package them as a downloadable ZIP.

            Use exact filenames returned by list_images or search_images.
            - display: one preview, or a numbered contact sheet for up to 20
              images, plus each image's caption and public_url. Names that are no
              longer available are listed under "unavailable" instead of failing.
            - zip: packages the original files on the server and returns a
              download_url (at most 200 images, 2 GiB). Give the user that link
              exactly as returned; it expires at expires_at (24 hours) and the
              ZIP is not embedded in this result.
            Hidden images are never available through this public tool.
            """
            if delivery == "zip":
                return await offload(downloads.create_zip, names)
            return await offload(self.preview, names)

    def _register_mutation_tools(self) -> None:
        server, visible, sources, uploads = (
            self.server,
            self.service.visible,
            self.sources,
            self.service.uploads,
        )

        def upload(name: str | None, base64_data=None, image_url=None, file=None) -> dict[str, Any]:
            source = sources.resolve(base64_data, image_url, file.model_dump() if file else None)
            return visible.upload(name or source.suggested_name, source.data)

        @server.tool(meta=FILE_PARAMS_META)
        async def upload_image(
            name: str | None = None,
            file: FileInput = None,
            image_url: str | None = None,
            content_base64: str | None = None,
        ) -> dict[str, Any]:
            """Add an image to Luna Visia; it is analyzed for a caption and tags.

            Provide exactly one source:
            - file: an image the user attached in chat (ChatGPT supplies it).
            - image_url: a public HTTPS image URL or an image data URL.
            - content_base64: Base64 image bytes; only practical for small images.
            To upload a local file from a shell or code sandbox, use
            create_upload_link instead of Base64.

            When you generate an image to store here, make it landscape with a
            3:2 aspect ratio (4.5 x 3, e.g. 1536x1024) unless the user asks for
            another shape.

            name is optional. The extension is corrected to match the image
            format, a taken name gets a numeric suffix, and an exact duplicate of a
            stored image returns status "duplicate" instead of a second copy.
            Maximum image size: 50 MiB.
            """
            return await offload(upload, name, content_base64, image_url, file)

        def copies(content_base64=None, image_url=None, file=None) -> dict[str, Any]:
            source = sources.resolve(content_base64, image_url, file.model_dump() if file else None)
            return visible.copies(source.data)

        @server.tool(meta=FILE_PARAMS_META)
        async def check_image_exists(
            file: FileInput = None,
            image_url: str | None = None,
            content_base64: str | None = None,
        ) -> dict[str, Any]:
            """Check whether an image is already in Luna Visia before adding it.

            Provide exactly one source, as for upload_image. "same" lists stored images that
            are this picture: identical bytes, or the same picture saved differently (resized,
            re-compressed, brightened), found by a pixel hash. "exists" is true when "same" has
            any. "alike" lists others that only look like it (a crop, another shot of the same
            scene), by SigLIP 2 similarity, closest first: judge those from their captions or
            with view_image. Only visible images are checked.
            """
            return await offload(copies, content_base64, image_url, file)

        @server.tool()
        async def add_image(name: str, content_base64: str) -> dict[str, Any]:
            """Add a small image from Base64. Prefer upload_image for attachments and URLs."""
            return await offload(upload, name, content_base64)

        @server.tool()
        async def draw_image(
            prompt: str, shape: Literal["landscape", "square", "portrait"] = "landscape", name: str | None = None
        ) -> dict[str, Any]:
            """Have Luna's own image model (on Luna Sentia, this machine's GPU) draw a new image for the library.

            Use it when the user asks for an image drawn locally, or wants a new image
            and you cannot generate images yourself. prompt describes the picture in
            detail; shape is landscape (3:2), square or portrait (2:3); name is the
            file name to store it under (else words from the prompt). It draws in
            the background, in one to four minutes, then is added like an upload:
            captioned, tagged and searchable. Tell the user it is being drawn;
            get_image_drawing says how it is going and gives the stored image.
            """
            return await offload(visible.draw, prompt, shape, name)

        @server.tool()
        def get_image_drawing(drawing_id: str) -> dict[str, Any]:
            """How a draw_image drawing is going: queued, reading, drawing, storing,
            done (with the stored image under result) or failed (with error)."""
            return visible.drawing(drawing_id)

        @server.tool()
        def create_upload_link(name: str, replace: bool = False) -> dict[str, Any]:
            """Create a single-use HTTPS link for uploading a local image file.

            Use this when you can run commands (a shell or code sandbox) and have
            the image as a file: POST its bytes to upload_url, for example with the
            returned curl_example. The link expires after 15 minutes. With
            replace=true, name must be an existing visible image to overwrite.
            """
            return uploads.create_link(name, replace)

        @server.tool(meta=FILE_PARAMS_META)
        async def modify_image(
            name: str,
            content_base64: str | None = None,
            image_url: str | None = None,
            file: FileInput = None,
        ) -> dict[str, Any]:
            """Analyze and atomically replace a non-hidden image and its metadata.

            Provide exactly one of file, image_url, or content_base64; the new image
            must have the same format as the existing file's extension.
            """

            def replace() -> dict[str, Any]:
                source = sources.resolve(content_base64, image_url, file.model_dump() if file else None)
                return {"status": "modified", **visible.ingest_bytes(name, source.data, replace=True)}

            return await offload(replace)

        @server.tool()
        def update_image_metadata(
            name: str,
            caption: str | None = None,
            add_tags: list[str] | None = None,
            remove_tags: list[str] | None = None,
        ) -> dict[str, Any]:
            """Edit a visible image caption and add or remove searchable tags.

            Tags must be lowercase; a tag containing capital letters is rejected
            and nothing is changed. The "ai info" tag cannot be removed from
            images whose embedded metadata marks them as AI-generated.
            """
            MetadataRules.require_lowercase_tags(add_tags, "add_tags")
            MetadataRules.require_lowercase_tags(remove_tags, "remove_tags")
            change = MetadataChange(caption, add_tags, remove_tags)
            return {"status": "metadata_updated", **visible.update_metadata(name, change)}

        @server.tool()
        async def update_images_metadata(updates: MetadataUpdates) -> dict[str, Any]:
            """Edit captions and add or remove tags on up to 100 visible images at once.

            Use it to apply LLM classification results from list_image_metadata
            or search_images. Each entry is applied independently: successes are
            listed under "updated" and per-image errors under "failed" (for
            example a missing name, too many tags, or removing "ai info" from an
            AI-generated image). Tags must be lowercase; any
            capitalized tag rejects the whole batch and nothing is changed.
            """
            for update in updates:
                MetadataRules.require_lowercase_tags(update.add_tags, f"add_tags for {update.name!r}")
                MetadataRules.require_lowercase_tags(update.remove_tags, f"remove_tags for {update.name!r}")
            changes = [
                (update.name, MetadataChange(update.caption, update.add_tags, update.remove_tags))
                for update in updates
            ]
            return {"status": "metadata_updated", **await offload(visible.update_metadata_many, changes)}

        @server.tool()
        async def rename_images(renames: RenameRequests) -> dict[str, Any]:
            """Rename up to 100 visible images at once, applied in the given order.

            The same rules as rename_image apply to each: only letters, numbers,
            and underscores, the extension unchanged, and the immutable ID and
            public URL kept. Each rename is independent: successes are listed
            under "renamed" and per-image errors under "failed".
            """
            pairs = [(rename.name, rename.new_name) for rename in renames]
            return {"status": "renamed", **await offload(visible.rename_many, pairs)}

        @server.tool()
        def rename_image(name: str, new_name: str) -> dict[str, Any]:
            """Rename an image using only letters, numbers, and underscores.

            Keep the existing image extension. Spaces, hyphens, and other
            special characters are not allowed. The immutable ID and public URL
            remain unchanged.
            """
            return visible.rename(name, new_name)

        @server.tool()
        def set_favorite_images(names: list[str], favorite: bool) -> dict[str, Any]:
            """Add or remove visible images from Favorites.

            Use exact filenames returned by list_images or search_images. Set
            favorite to true to add the images or false to remove them.
            """
            return visible.set_favorite(names, favorite)

        @server.tool()
        async def set_starter_images(names: list[str] | None = None, included: bool = True) -> dict[str, Any]:
            """Owner only: choose the images everyone starts with in their own gallery.

            Omit names for every visible image that is not a favorite, or list exact
            filenames. Hidden images and favorites are never included. Everyone gets
            their own copy, including people who joined earlier. Setting included to
            false stops further copies; copies people already have stay theirs.
            """
            return await offload(self.service.starter.choose, names, included)

        @server.tool()
        def remove_image(name: str) -> dict[str, str]:
            """Remove a non-hidden image and its persisted metadata consistently."""
            return visible.remove(name)

        @server.tool()
        async def remove_images(names: list[str]) -> dict[str, Any]:
            """Permanently remove up to 100 visible images and their metadata at once.

            Use exact filenames from list_images, search_images, or
            list_image_metadata; for example, to remove every image without the
            "ai info" tag, page search_images(exclude_tags=["ai info"], limit=100)
            and pass the names here. Deletion cannot be undone, so confirm the
            selection with the user first. Each removal is independent: successes
            are listed under "removed" and per-image errors (such as a missing or
            hidden name) under "failed".
            """
            return {"status": "deleted", **await offload(visible.remove_many, names)}
