import copy
import unittest
from unittest.mock import patch

from app import pipeline
from app.formatting import apply_glossary, normalize_segment_terms
from app.terminology import ASR_DOMAIN_TERMS, transcription_prompt
from app.utils import load_job, save_job
from app.word_timing import validated_words
from tests.support import isolated_jobs_dir, make_job


class InitialTerminologyTests(unittest.TestCase):
    def test_transcription_hints_keep_user_terms_and_require_domain_opt_in(self):
        self.assertIsNone(transcription_prompt("  ", glossary=False))
        self.assertEqual(transcription_prompt(" CustomName ", glossary=False), "CustomName")
        self.assertEqual(transcription_prompt("", glossary=True), ASR_DOMAIN_TERMS)
        self.assertEqual(
            transcription_prompt("CustomName", glossary=True), "CustomName\n" + ASR_DOMAIN_TERMS)

    def test_initial_pipeline_uses_one_normalized_source_and_preserves_raw_audio_anchors(self):
        raw = "We used eight a 100 GPUs. We had a 100 dollar budget."
        corrected = "We used eight A100 GPUs. We had a 100 dollar budget."
        words = [{"word": token, "start": i * 0.3, "end": (i + 1) * 0.3}
                 for i, token in enumerate(raw.split())]
        for glossary, ai in ((True, False), (False, True), (True, True), (False, False)):
            with self.subTest(glossary=glossary, ai=ai), isolated_jobs_dir():
                job = make_job("initial-terms", "queued")
                job["settings"].update(glossary=glossary, ai_correction=ai, initial_prompt="CustomName")
                save_job(job)
                source = [{"start": 0, "end": 10, "text": raw, "words": copy.deepcopy(words)}]
                original = copy.deepcopy(source)
                expected = corrected if glossary or ai else raw
                seen = {}

                def plan(segments, **kwargs):
                    seen["segmentation"] = " ".join(s["text"] for s in segments)
                    return set()

                def correct(paragraphs, **kwargs):
                    seen["correction"] = paragraphs[0]["text"]
                    return {"applied": 0, "rejected": 0, "batches": 1, "errors": []}

                with (
                    patch.object(pipeline, "probe_duration", return_value=10),
                    patch.object(pipeline, "extract_audio"),
                    patch.object(pipeline, "transcribe", return_value=source) as asr,
                    patch.object(pipeline, "diarize_turns",
                                  side_effect=lambda segments, *a, **kw: (segments, [0] * len(segments), 1)),
                    patch.object(pipeline, "pop_job_secrets", return_value={"deepseek_api_key": "synthetic"}),
                    patch.object(pipeline, "semantic_paragraph_breaks", side_effect=plan),
                    patch.object(pipeline, "correct_paragraphs", side_effect=correct),
                ):
                    pipeline.run_pipeline(job["id"])

                saved = load_job(job["id"])
                self.assertEqual(saved["status"], "done")
                self.assertEqual(source, original)
                self.assertEqual(asr.call_args.kwargs["initial_prompt"],
                                 transcription_prompt("CustomName", glossary=glossary))
                self.assertEqual(saved["raw_segments"], [{**original[0], "speaker_id": "S1"}])
                self.assertEqual(" ".join(s["text"] for s in saved["segments"]), expected)
                self.assertEqual(" ".join(s.get("raw_text", s["text"]) for s in saved["segments"]), raw)
                self.assertEqual(saved["paragraphs"][0]["text"], expected)
                self.assertEqual(saved["paragraphs"][0]["raw_text"], raw)
                self.assertEqual(saved["paragraphs"][0]["formatted_text"], expected)
                self.assertEqual([w for s in saved["segments"] for w in s["words"]], words)
                for segment in saved["segments"]:
                    self.assertIsNotNone(validated_words(segment["text"], segment["words"]))
                    self.assertEqual(segment["start"], segment["words"][0]["start"])
                    self.assertEqual(segment["end"], segment["words"][-1]["end"])
                if ai:
                    self.assertEqual(seen, {"segmentation": expected, "correction": expected})
                else:
                    self.assertEqual(seen, {})

    def test_terms_across_asr_fragments_keep_their_full_audio_span(self):
        texts = ["We used eight a", "100 GPUs.", "This is intelligent", "system design."]
        source = [{"start": i * 3, "end": (i + 1) * 3, "speaker_id": "S2", "text": text,
                   "words": [{"word": t, "start": i * 3 + k * 0.4, "end": i * 3 + (k + 1) * 0.4}
                             for k, t in enumerate(text.split())]}
                  for i, text in enumerate(texts)]
        original = copy.deepcopy(source)
        result = normalize_segment_terms(source, apply_glossary)
        self.assertEqual([s["text"] for s in result],
                         ["We used eight A100 GPUs.", "This is Intelligent", "System Design."])
        self.assertEqual((result[0]["start"], result[0]["end"]), (0, 6))
        self.assertEqual([w for s in result for w in s["words"]],
                         [w for s in source for w in s["words"]])
        self.assertTrue(all(validated_words(s["text"], s["words"]) for s in result))
        self.assertEqual(" ".join(s["raw_text"] for s in result), " ".join(texts))
        self.assertEqual(source, original)

    def test_normalization_never_combines_different_speakers(self):
        source = [{"start": 0, "end": 3, "text": "This is intelligent", "speaker_id": "S1"},
                  {"start": 3, "end": 6, "text": "system design.", "speaker_id": "S2"}]
        result = normalize_segment_terms(source, apply_glossary)
        self.assertEqual([s["text"] for s in result], [s["text"] for s in source])
        self.assertEqual([s["speaker_id"] for s in result], ["S1", "S2"])
