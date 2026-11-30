#!/usr/bin/python3
"""Tests for the visual check after compressing.

A broken image is simulated by replacing the data of one image with black
while the result is written; the check has to notice it on whatever page it
is drawn.

Usage: test_verify.py [-v]
"""

import io
import sys
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest import mock

import numpy as np
import pikepdf
from pikepdf import Dictionary, Name
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from nemo_pdf_tools import compress, images, verify  # noqa: E402

SETTINGS = compress.settings_for_strength(50)
MANY = 120


def photo(seed, size=160):
    """A bright, soft texture that JPEG stores smaller than Flate."""
    rng = np.random.default_rng(seed)
    small = Image.fromarray(rng.integers(150, 255, (12, 12, 3), dtype=np.uint8))
    arr = np.asarray(small.resize((size, size), Image.BICUBIC), dtype=np.int16)
    return np.clip(arr + rng.integers(-4, 5, arr.shape), 0, 255).astype(np.uint8)


def add_image(pdf, seed):
    arr = photo(seed)
    stream = pikepdf.Stream(pdf, zlib.compress(arr.tobytes()))
    stream.Type, stream.Subtype = Name.XObject, Name.Image
    stream.Width, stream.Height, stream.BitsPerComponent = arr.shape[1], arr.shape[0], 8
    stream.ColorSpace, stream.Filter = Name.DeviceRGB, Name.FlateDecode
    return pdf.make_indirect(stream)


def add_page(pdf, image=None, size=150):
    content = f"q {size} 0 0 {size} 25 25 cm /Im Do Q".encode() if image is not None else b""
    resources = Dictionary(XObject=Dictionary(Im=image)) if image is not None else Dictionary()
    pdf.pages.append(pikepdf.Page(Dictionary(
        Type=Name.Page, MediaBox=[0, 0, 200, 200], Resources=resources, Contents=pdf.make_stream(content))))


def add_stamp(pdf, page_index, image):
    """Draw an image through an annotation, which content streams do not show."""
    form = pdf.make_stream(b"q 150 0 0 150 0 0 cm /Im Do Q")
    form.Type, form.Subtype, form.BBox = Name.XObject, Name.Form, [0, 0, 150, 150]
    form.Resources = Dictionary(XObject=Dictionary(Im=image))
    annot = pdf.make_indirect(Dictionary(Type=Name.Annot, Subtype=Name.Stamp, Rect=[25, 25, 175, 175], F=4,
                                         AP=Dictionary(N=form)))
    pdf.pages[page_index].obj.Annots = pdf.make_indirect(pikepdf.Array([annot]))


def add_pattern(pdf, page_index, image):
    """Draw an image through a tiling pattern."""
    pattern = pdf.make_stream(b"q 150 0 0 150 0 0 cm /Im Do Q")
    pattern.Type, pattern.PatternType, pattern.PaintType, pattern.TilingType = Name.Pattern, 1, 1, 1
    pattern.BBox, pattern.XStep, pattern.YStep = [0, 0, 150, 150], 150, 150
    pattern.Resources = Dictionary(XObject=Dictionary(Im=image))
    page = pdf.pages[page_index].obj
    page.Resources.Pattern = Dictionary(P=pattern)
    page.Contents = pdf.make_stream(b"/Pattern cs /P scn 0 0 150 150 re f")


class VerifyTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.source, self.target = self.dir / "in.pdf", self.dir / "out.pdf"
        self.pdf = pikepdf.new()
        self.addCleanup(self.pdf.close)

    def document(self):
        self.pdf.save(self.source)
        doc = compress.Document(self.source)
        self.addCleanup(doc.close)
        doc.analyze()
        return doc

    def image_on(self, doc, page_index):
        return next(e.objgen for e in doc.images if page_index in e.pages)

    def sabotage(self, objgen):
        """Write the image with the given id black instead of compressed."""
        original = images.apply_result

        def apply(obj, entry, result):
            original(obj, entry, result)
            if entry.objgen == objgen:
                black = np.zeros((result.height, result.width, 3), dtype=np.uint8)
                obj.write(zlib.compress(black.tobytes()), filter=Name.FlateDecode)

        patcher = mock.patch.object(images, "apply_result", apply)
        patcher.start()
        self.addCleanup(patcher.stop)

    def assert_pages_intact(self):
        pages = list(range(len(self.pdf.pages)))
        a, b = verify._open(self.source), verify._open(self.target)
        for index in pages:
            diff = np.abs(verify.render_gray(a, index) - verify.render_gray(b, index)).mean()
            self.assertLess(diff, verify.MEAN_LIMIT, f"page {index + 1} is broken in the result")

    def assert_only(self, *names):
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()), sorted(names))

    # -- every page is checked ------------------------------------------------

    def test_intact_result_is_verified(self):
        for seed in range(3):
            add_page(self.pdf, add_image(self.pdf, seed))
        result = self.document().compress(SETTINGS, self.target)
        self.assertEqual((result.status, result.verified, result.skipped_images), ("ok", True, 0))
        self.assert_pages_intact()

    def test_every_page_of_a_long_file_is_checked(self):
        for seed in range(MANY):
            add_page(self.pdf, add_image(self.pdf, seed))
        doc = self.document()
        # A sample of 80 of these 120 pages leaves out the third one.
        self.sabotage(self.image_on(doc, 2))
        result = doc.compress(SETTINGS, self.target)
        self.assert_pages_intact()
        self.assertEqual((result.verified, result.skipped_images), (True, 1))

    def test_image_only_in_an_annotation_far_back(self):
        for seed in range(MANY):
            add_page(self.pdf, add_image(self.pdf, seed))
        add_stamp(self.pdf, MANY - 1, add_image(self.pdf, 9999))
        doc = self.document()
        self.sabotage(next(e.objgen for e in doc.images if not e.pages))
        doc.compress(SETTINGS, self.target)
        self.assert_pages_intact()

    def test_image_also_used_in_an_annotation(self):
        image = add_image(self.pdf, 1)
        add_page(self.pdf, image, size=1)
        add_page(self.pdf)
        add_stamp(self.pdf, 1, image)
        doc = self.document()
        self.sabotage(doc.images[0].objgen)
        doc.compress(SETTINGS, self.target)
        self.assert_pages_intact()

    def test_image_also_used_in_a_pattern(self):
        image = add_image(self.pdf, 1)
        add_page(self.pdf, image, size=1)
        add_page(self.pdf)
        add_pattern(self.pdf, 1, image)
        doc = self.document()
        self.sabotage(doc.images[0].objgen)
        doc.compress(SETTINGS, self.target)
        self.assert_pages_intact()

    # -- status ---------------------------------------------------------------

    def one_page(self):
        add_page(self.pdf, add_image(self.pdf, 1))
        return self.document()

    def test_unreadable_original_is_not_reported_as_checked(self):
        doc = self.one_page()
        with mock.patch.object(verify, "_open", side_effect=RuntimeError("cannot open")):
            result = doc.compress(SETTINGS, self.target)
        self.assertEqual(result.status, "ok")
        self.assertIsNone(result.verified)

    def test_missing_poppler_is_not_reported_as_checked(self):
        doc = self.one_page()
        with mock.patch.object(verify, "Poppler", None):
            result = doc.compress(SETTINGS, self.target)
        self.assertIsNone(result.verified)

    def test_page_that_cannot_be_rendered_is_not_reported_as_checked(self):
        doc = self.one_page()
        with mock.patch.object(verify, "render_gray", side_effect=RuntimeError("cannot render")):
            result = doc.compress(SETTINGS, self.target)
        self.assertIsNone(result.verified)
        self.assert_only("in.pdf", "out.pdf")

    def test_unreadable_result_is_rejected(self):
        doc = self.one_page()
        real = verify._open

        def only_original(path, *args):
            if Path(path) != self.source:
                raise RuntimeError("cannot open")
            return real(path, *args)

        with mock.patch.object(verify, "_open", only_original), \
                self.assertRaises(compress.DocumentError) as caught:
            doc.compress(SETTINGS, self.target)
        self.assertEqual(caught.exception.reason, "verify")
        self.assert_only("in.pdf")

    def test_page_that_only_the_result_cannot_render_is_rejected(self):
        doc = self.one_page()
        real_open, real_render, results = verify._open, verify.render_gray, []

        def tracking_open(path, *args):
            opened = real_open(path, *args)
            if Path(path) != self.source:
                results.append(opened)
            return opened

        def render(opened, *args):
            if any(opened is r for r in results):
                raise RuntimeError("cannot render")
            return real_render(opened, *args)

        with mock.patch.object(verify, "_open", tracking_open), mock.patch.object(verify, "render_gray", render), \
                self.assertRaises(compress.DocumentError):
            doc.compress(SETTINGS, self.target)
        self.assert_only("in.pdf")

    def test_page_broken_by_something_else_than_images_is_rejected(self):
        # A JPEG stays as it is in the lossless attempts, which must be checked all the same.
        image = add_image(self.pdf, 1)
        buf = io.BytesIO()
        Image.fromarray(photo(1)).save(buf, "JPEG", quality=97)
        image.write(buf.getvalue(), filter=Name.DCTDecode)
        add_page(self.pdf, image)
        doc = self.document()
        original = compress.save

        def blank(pdf, *args, **kwargs):
            pdf.pages[0].obj.Contents = pdf.make_stream(b"")
            original(pdf, *args, **kwargs)

        with mock.patch.object(compress, "save", blank), self.assertRaises(compress.DocumentError):
            doc.compress(SETTINGS, self.target)
        self.assert_only("in.pdf")

    def test_nothing_to_check_without_changed_images(self):
        add_page(self.pdf)
        result = self.document().compress(SETTINGS, self.target)
        self.assertIs(result.verified, True)

    def test_check_switched_off(self):
        doc = self.one_page()
        result = doc.compress(compress.settings_for_strength(50, verify=False), self.target)
        self.assertIsNone(result.verified)

    # -- progress and cancelling ----------------------------------------------

    def test_progress_moves_while_checking(self):
        for seed in range(MANY):
            add_page(self.pdf, add_image(self.pdf, seed))
        steps = []
        self.document().compress(SETTINGS, self.target,
                                 lambda f, phase: steps.append(f) if phase == "verify" else None)
        self.assertEqual(steps, sorted(steps))
        self.assertGreaterEqual(len(set(steps)), 10)
        self.assertLessEqual(max(steps), 1.0)

    def test_cancel_while_checking(self):
        for seed in range(MANY):
            add_page(self.pdf, add_image(self.pdf, seed))
        doc = self.document()
        real, rendered = verify.render_gray, []

        def counting(*args):
            rendered.append(1)
            return real(*args)

        with mock.patch.object(verify, "render_gray", counting), self.assertRaises(compress.Cancelled):
            doc.compress(SETTINGS, self.target, cancel=lambda: len(rendered) >= 6)
        self.assertLess(len(rendered), 20)
        self.assert_only("in.pdf")


class ResultTextTest(unittest.TestCase):
    """The text the window shows for a finished file."""

    @staticmethod
    def text(verified, wanted=True, status="ok"):
        from nemo_pdf_tools.compress_window import result_text
        result = compress.CompressResult(status, 1000, 400, Path("out.pdf"), 0, verified)
        return result_text(result, wanted)

    def test_unchecked_result_says_so(self):
        from nemo_pdf_tools.i18n import _
        self.assertIn(_("not checked visually"), self.text(None))

    def test_checked_or_unwanted_says_nothing(self):
        from nemo_pdf_tools.i18n import _
        for text in (self.text(True), self.text(None, wanted=False), self.text(None, status="not_smaller")):
            self.assertNotIn(_("not checked visually"), text)


if __name__ == "__main__":
    unittest.main()
