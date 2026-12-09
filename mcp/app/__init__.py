"""Luna Visia MCP application package."""

from PIL import ImageFile

# Pictures saved from some phone apps and sites end a few bytes short (often just the JPEG's end marker).
# Read them anyway rather than refusing the upload: the picture itself is whole.
ImageFile.LOAD_TRUNCATED_IMAGES = True
