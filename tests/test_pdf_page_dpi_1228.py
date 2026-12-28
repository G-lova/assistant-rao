"""Разрешение рендера страницы PDF по её размеру (28.12.2026, DecompressionBombWarning на чертежах)."""
import os
import tempfile
import unittest

from risk_monitoring import pdf_text


def _pdf(path, w_pt, h_pt):
    """Пустой PDF одной страницы заданного размера."""
    from pypdf import PdfWriter

    wr = PdfWriter()
    wr.add_blank_page(width=w_pt, height=h_pt)
    with open(path, "wb") as f:
        wr.write(f)


class PageDpiTest(unittest.TestCase):
    def test_a4_keeps_dpi_and_a0_lowered(self):
        try:
            import pypdf  # noqa: F401
        except ImportError:
            self.skipTest("нет pypdf")
        with tempfile.TemporaryDirectory() as tmp:
            a4, a0 = os.path.join(tmp, "a4.pdf"), os.path.join(tmp, "a0.pdf")
            _pdf(a4, 595, 842)
            _pdf(a0, 2384, 3370)
            self.assertEqual(pdf_text.page_dpi(a4, 0), pdf_text.OCR_DPI)
            dpi = pdf_text.page_dpi(a0, 0)
            self.assertLess(dpi, pdf_text.OCR_DPI)
            px = (2384 / 72 * dpi) * (3370 / 72 * dpi)
            self.assertLessEqual(px, pdf_text.OCR_MAX_PIXELS * 2)

    def test_unreadable_returns_default(self):
        self.assertEqual(pdf_text.page_dpi("/нет/такого.pdf", 0), pdf_text.OCR_DPI)


if __name__ == "__main__":
    unittest.main()
