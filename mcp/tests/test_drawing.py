"""New images drawn by Luna Sentia's image model, added to the library like an upload."""

import unittest
from typing import Any

from app.services.application import VisibleImageService


class FakeDrawings:
    def __init__(self) -> None:
        self.started: list[tuple[str, str, Any, float]] = []

    def start(self, subject: str, prompt: str, keep: Any, aspect: float = 1.0) -> dict[str, Any]:
        self.started.append((subject, prompt, keep, aspect))
        return {"id": "d1", "subject": subject, "status": "queued"}

    def get(self, drawing_id: str) -> dict[str, Any] | None:
        return None


def service() -> tuple[VisibleImageService, FakeDrawings, list]:
    visible = object.__new__(VisibleImageService)
    visible.drawings = FakeDrawings()
    uploaded: list = []
    visible.upload = lambda name, data: uploaded.append((name, data)) or {"status": "created", "name": name}
    return visible, visible.drawings, uploaded


class DrawingTests(unittest.TestCase):
    def test_a_drawing_is_uploaded_under_words_from_its_prompt(self) -> None:
        visible, drawings, uploaded = service()
        visible.draw("A quiet harbour at dawn, fishing boats in the mist", "portrait")
        subject, prompt, keep, aspect = drawings.started[0]
        self.assertEqual(round(aspect, 3), 0.667)
        self.assertEqual(keep(b"png"), {"status": "created", "name": "a_quiet_harbour_at_dawn_fishing.png"})
        self.assertEqual(uploaded, [("a_quiet_harbour_at_dawn_fishing.png", b"png")])

    def test_a_given_name_is_kept_and_landscape_is_the_default(self) -> None:
        visible, drawings, uploaded = service()
        visible.draw("A cat", name="cat.png")
        drawings.started[0][2](b"png")
        self.assertEqual((uploaded[0][0], drawings.started[0][3]), ("cat.png", 1.5))

    def test_refuses_an_empty_prompt_or_an_unknown_shape(self) -> None:
        visible, _, _ = service()
        with self.assertRaisesRegex(ValueError, "Describe"):
            visible.draw("   ")
        with self.assertRaisesRegex(ValueError, "shape"):
            visible.draw("A cat", "round")
        with self.assertRaises(FileNotFoundError):
            visible.drawing("missing")


if __name__ == "__main__":
    unittest.main()
