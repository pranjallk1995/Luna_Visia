"""Luna Sentia's image model, as every Luna app reaches it (app/integrations/local_images.py, from Sentia's common/)."""

import json
import time
import unittest

import httpx

from app.core import tenancy
from app.integrations.local_images import LocalDrawings, LocalImageError, LocalImageModel


class FakeImagegen:
    """Sentia's imagegen: a picture goes queued, reading, drawing, then done (or failed)."""

    def __init__(self, ready: bool = True, fail: bool = False, refuse: bool = False) -> None:
        self.ready, self.fail, self.refuse = ready, fail, refuse
        self.posted: list[dict] = []
        self.stages = ["reading", "drawing", "failed" if fail else "done"]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/health":
            return httpx.Response(200, json={"ok": True, "ready": self.ready, "preparing": False})
        if path == "/pictures" and request.method == "POST":
            if self.refuse:
                return httpx.Response(503, json={"error": "still being prepared"})
            self.posted.append(json.loads(request.content))
            return httpx.Response(202, json={"id": "p1", "status": "queued"})
        if path == "/pictures/p1":
            status = self.stages.pop(0) if len(self.stages) > 1 else self.stages[0]
            return httpx.Response(200, json={"id": "p1", "status": status, "error": "out of memory" if status == "failed" else ""})
        if path == "/pictures/p1/image":
            return httpx.Response(200, content=b"PNG")
        return httpx.Response(404)


def model(fake: FakeImagegen, url: str = "http://imagegen.test") -> LocalImageModel:
    return LocalImageModel(url, poll_seconds=0, transport=httpx.MockTransport(fake))


def finished(drawings: LocalDrawings, drawing_id: str) -> dict:
    for _ in range(200):
        state = drawings.get(drawing_id)
        if state and state["status"] in ("done", "failed"):
            return state
        time.sleep(0.01)
    raise AssertionError("the drawing never finished")


class LocalImageModelTests(unittest.TestCase):
    def test_draws_in_the_asked_shape_and_reports_each_stage(self) -> None:
        fake = FakeImagegen()
        heard: list[str] = []
        self.assertEqual(model(fake).draw("a dish", 1.5, heard.append), b"PNG")
        self.assertEqual((fake.posted[0]["aspect"], fake.posted[0]["resolution"]), (1.5, 1024))
        self.assertEqual(heard, ["reading", "drawing", "done"])

    def test_a_failed_or_refused_picture_says_why(self) -> None:
        with self.assertRaisesRegex(LocalImageError, "out of memory"):
            model(FakeImagegen(fail=True)).draw("a dish")
        with self.assertRaisesRegex(LocalImageError, "still being prepared"):
            model(FakeImagegen(refuse=True)).draw("a dish")

    def test_availability(self) -> None:
        self.assertTrue(model(FakeImagegen()).availability()["available"])
        self.assertIn("not ready", model(FakeImagegen(ready=False)).availability()["reason"])
        self.assertIn("turned off", model(FakeImagegen(), url="").availability()["reason"])


class LocalDrawingsTests(unittest.TestCase):
    def test_a_drawing_is_kept_by_the_app_as_the_person_who_asked(self) -> None:
        drawings = LocalDrawings(model(FakeImagegen()))
        kept: list[tuple[bytes, str]] = []

        def keep(picture: bytes) -> dict:
            kept.append((picture, tenancy.current()))
            return {"image_url": "https://visia.test/x"}

        with tenancy.acting_as("owner"):
            started = drawings.start("Poha", "Poha, plated", keep, 1.5)
            done = finished(drawings, started["id"])
        self.assertEqual((done["status"], done["result"]), ("done", {"image_url": "https://visia.test/x"}))
        self.assertEqual(kept, [(b"PNG", "owner")])
        with tenancy.acting_as("guest"):
            self.assertIsNone(drawings.get(started["id"]))

    def test_a_failed_drawing_keeps_nothing(self) -> None:
        drawings = LocalDrawings(model(FakeImagegen(fail=True)))
        with tenancy.acting_as("owner"):
            done = finished(drawings, drawings.start("Poha", "Poha", lambda picture: {}, 1.5)["id"])
        self.assertEqual(done["status"], "failed")
        self.assertIn("out of memory", done["error"])

    def test_refuses_when_the_model_is_not_ready(self) -> None:
        drawings = LocalDrawings(model(FakeImagegen(ready=False)))
        with tenancy.acting_as("owner"), self.assertRaisesRegex(LocalImageError, "not ready"):
            drawings.start("Poha", "Poha", lambda picture: {})


if __name__ == "__main__":
    unittest.main()
