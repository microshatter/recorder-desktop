"""多语言完整性测试：三种语言 key 一致、占位符一致、格式化正确。"""

from __future__ import annotations

import re
import unittest

from recorder_desktop import i18n
from recorder_desktop.i18n import LANGUAGE_LABELS, LANGUAGES, T

PLACEHOLDER = re.compile(r"\{(\w+)\}")


class I18nTest(unittest.TestCase):
    def test_all_languages_have_same_keys(self) -> None:
        base = set(T["zh_CN"])
        for lang in LANGUAGES:
            self.assertEqual(base, set(T[lang]), f"{lang} keys differ")

    def test_placeholders_consistent(self) -> None:
        base = T["zh_CN"]
        for key, zh_text in base.items():
            wanted = set(PLACEHOLDER.findall(zh_text))
            for lang in LANGUAGES:
                got = set(PLACEHOLDER.findall(T[lang][key]))
                self.assertEqual(wanted, got, f"{lang}/{key} placeholders differ")

    def test_tr_formatting_and_fallback(self) -> None:
        i18n.set_language("en_US")
        self.assertEqual(
            i18n.tr("sb_updated", name="a.wav", status="Transcribed"),
            "Latest: a.wav → Transcribed",
        )
        i18n.set_language("zh_CN")
        self.assertIn("a.wav", i18n.tr("sb_updated", name="a.wav", status="已转写"))
        self.assertEqual(i18n.tr("no_such_key"), "no_such_key")
        self.assertRaises(ValueError, i18n.set_language, "fr_FR")

    def test_language_labels(self) -> None:
        labels = i18n.language_labels()
        self.assertEqual([c for c, _ in labels], list(LANGUAGES))
        for code, label in labels:
            self.assertTrue(label)
            self.assertEqual(LANGUAGE_LABELS[code], label)


if __name__ == "__main__":
    unittest.main()
