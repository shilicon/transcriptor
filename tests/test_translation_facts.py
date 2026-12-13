import unittest

from app.correction import _apply_edits
from app.formatting import apply_glossary
from app.terminology import normalize_model_names
from app.translation_facts import missing_facts


class TranslationFactsTests(unittest.TestCase):
    def test_equivalent_numbers_and_models(self):
        for source, target in [
            ("14 hours on eight a 100 GPUs", "在八块 A100 GPU 上花了14小时"),
            ("8 A100 GPUs", "8 块 A100 GPU"),
            ("100", "一百"), ("2026", "二〇二六"), ("10000", "一万"),
            ("100030000", "一亿零三万"), ("1000000000000", "一兆"),
            ("1,234.5", "一千二百三十四点五"), ("-3.5%", "负百分之三点五"),
            ("-3.5%", "百分之负三点五"), ("2.5%", "百分之二点五"),
            ("100%", "１００％"), ("3.14", "三点一四"), ("2.5", "二点五〇"),
            ("10000", "1万"), ("one hundred and eight GPUs", "108 块 GPU"),
            ("一般来说，一切正常", "Everything is fine in general"),
            ("from 5-10", "从5到10"),
        ]:
            with self.subTest(source=source, target=target):
                self.assertEqual(missing_facts(source, target), [])

    def test_no_substring_percent_model_or_multiplicity_false_positives(self):
        for source, target in [
            ("100", "1000"), ("100", "一百二十"), ("100%", "100"),
            ("-100", "100"), ("100", "A100"), ("A100", "100"),
            ("A100", "H100"), ("A100", "A1000"), ("100 and 100", "一百"),
            ("100 and 20", "一百二十"), ("2.5", "二点五一"),
            ("eight a 100 GPUs", "800块GPU"), ("eight A100 GPUs", "100块A100 GPU"),
        ]:
            with self.subTest(source=source, target=target):
                self.assertTrue(missing_facts(source, target))

    def test_model_normalization_requires_unambiguous_context(self):
        self.assertEqual(apply_glossary("eight a 100 GPUs"), "eight A100 GPUs")
        self.assertEqual(normalize_model_names("NVIDIA h 100 accelerators"), "NVIDIA H100 accelerators")
        self.assertEqual(normalize_model_names("an a100 and an H-200"), "an A100 and an H200")
        for ordinary in ["a 100 dollar budget", "a 100 percent improvement", "GPUs have a 100 hour lifespan"]:
            self.assertEqual(normalize_model_names(ordinary), ordinary)

    def test_correction_can_join_model_spelling_but_cannot_change_identity(self):
        for replacement, count in [("A100", 1), ("H100", 0), ("A800", 0)]:
            paragraph = {"text": "We used eight a 100 GPUs for 14 hours."}
            applied, _ = _apply_edits(paragraph, [{
                "original": "a 100", "replacement": replacement,
                "type": "proper_noun", "confidence": 0.99,
            }])
            self.assertEqual(applied, count)
