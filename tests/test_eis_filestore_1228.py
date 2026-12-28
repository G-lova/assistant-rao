"""Новый механизм скачивания файлов ЕИС (Альбом ТФФ 17.0, п. 5.2; с 01.01.2027 — только он)."""
import unittest

from risk_monitoring import eis_filestore as fs


class EisFilestoreTest(unittest.TestCase):
    def test_new_url(self):
        old = "https://zakupki.gov.ru/44fz/filestore/public/1.0/download/priz/file.html?uid=c4f919399b6e41fcace8fb45a27c1884"
        self.assertEqual(fs.new_url(old), "https://int.zakupki.gov.ru/eis-integration/filestore/public/file/priz/"
                                          "C4F919399B6E41FCACE8FB45A27C1884")
        pf = "https://zakupki.gov.ru/epz/order/notice/printForm/view.html?regNumber=0354100008624000011"
        self.assertEqual(fs.new_url(pf), pf)                     # печатные формы — как есть
        self.assertEqual(fs.new_url("https://h/storage/a.pdf"), "https://h/storage/a.pdf")
        self.assertIsNone(fs.new_url(None))
        bad = "https://zakupki.gov.ru/44fz/filestore/public/1.0/download/priz/file.html?uid=XYZ"
        self.assertEqual(fs.new_url(bad), bad)

    def test_error_in_200(self):
        self.assertEqual(fs.error_message(b'{"status":"ERROR","message":"\xd0\xa4\xd0\xb0\xd0\xb9\xd0\xbb \xd0\xbd\xd0\xb5 \xd0\xbd\xd0\xb0\xd0\xb9\xd0\xb4\xd0\xb5\xd0\xbd"}'),
                         "Файл не найден")
        self.assertIsNone(fs.error_message(b"%PDF-1.4 ..."))
        self.assertIsNone(fs.error_message(b'{"a": 1}'))


if __name__ == "__main__":
    unittest.main()
