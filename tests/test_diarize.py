import copy
import sys
import unittest
from unittest.mock import Mock, patch

import numpy as np

from app import diarize, pipeline
from app.utils import load_job, save_job
from tests.support import isolated_jobs_dir, make_job


def tail_segments():
    return [
        {"start": 51.8, "end": 56.38, "text": "What would have taken 30 days before they were"},
        {"start": 56.38, "end": 57.38, "text": "able to do it in three days."},
        {"start": 58.68, "end": 61.2, "text": "Physical AI is going to be one of the next big pushes."},
    ]


class ShortTurnTests(unittest.TestCase):
    def setUp(self):
        self.segments = tail_segments()
        self.labels = [1, 0, 1]
        self.scores = np.array([[0.68, 0.87], [0.50, 0.46], [0.63, 0.76]])
        self.centres = np.eye(2)
        self.embed = Mock(return_value=np.array([0.66, 0.83]))

    def refine(self):
        return diarize._refine_short_turns(
            self.segments, self.labels, self.scores, self.centres, self.embed)

    def test_uncertain_sentence_tail_uses_acoustic_context_without_changing_text_or_times(self):
        original = copy.deepcopy(self.segments)
        self.assertEqual(self.refine(), [1, 1, 1])
        self.embed.assert_called_once_with(54.38, 57.38)
        self.assertEqual(self.labels, [1, 0, 1])
        self.assertEqual(self.segments, original)

    def test_confident_short_voice_change_is_not_smoothed(self):
        self.scores[1] = [0.85, 0.60]
        self.assertEqual(self.refine(), self.labels)
        self.embed.assert_not_called()

    def test_explicit_short_replies_and_questions_are_preserved(self):
        for text in ("Yeah, absolutely.", "No, I disagree.", "Thank you.",
                     "Do I still need it?", "嗯，是的。", "真的吗？"):
            with self.subTest(text=text):
                self.segments[1]["text"] = text
                self.assertEqual(self.refine(), self.labels)
        self.embed.assert_not_called()

    def test_requires_sentence_continuity_and_two_confident_neighbours(self):
        for case in ("sentence-end", "silence-before", "silence-after", "overlap",
                     "long-turn", "other-neighbour", "weak-neighbour", "unmeasured"):
            with self.subTest(case=case):
                self.setUp()
                if case == "sentence-end":
                    self.segments[0]["text"] += "."
                elif case == "silence-before":
                    self.segments[0]["end"] -= 1
                elif case == "silence-after":
                    self.segments[2]["start"] += 1
                elif case == "overlap":
                    self.segments[0]["end"] += 0.5
                elif case == "long-turn":
                    self.segments[1]["end"] += 1
                elif case == "other-neighbour":
                    self.labels[2] = 0
                elif case == "weak-neighbour":
                    self.scores[2] = [0.70, 0.72]
                else:
                    self.scores[1] = [np.nan, np.nan]
                self.assertEqual(self.refine(), self.labels)
                self.embed.assert_not_called()

    def test_inconclusive_or_failed_context_keeps_original_voice(self):
        for value in (None, np.array([0.8, 0.6]), np.array([0.69, 0.7]),
                      np.array([0.4, 0.6]), np.array([np.nan, np.nan])):
            with self.subTest(value=value):
                self.embed.return_value = value
                self.assertEqual(self.refine(), self.labels)

    def test_all_other_speakers_must_be_less_likely(self):
        self.centres = np.eye(3)
        self.scores = np.column_stack((self.scores, [0.5, 0.45, 0.5]))
        self.embed.return_value = np.array([0.3, 0.7, 0.8])
        self.assertEqual(self.refine(), self.labels)


class InitialSpeakerPipelineTests(unittest.TestCase):
    def test_refined_voice_reaches_paragraphs_and_subtitles_before_sentence_formatting(self):
        segments = [
            {"start": 0, "end": 3, "text": "Let us get started."},
            *tail_segments(),
            {"start": 67.6, "end": 70.56, "text": "What's my role in verification at all?"},
            {"start": 70.62, "end": 72, "text": "Do I still need it?"},
        ]
        for segment in segments:
            tokens = segment["text"].split()
            step = (segment["end"] - segment["start"]) / len(tokens)
            segment["words"] = [{"word": t, "start": segment["start"] + i * step,
                                 "end": segment["start"] + (i + 1) * step}
                                for i, t in enumerate(tokens)]
        original = copy.deepcopy(segments)
        tail = np.array([0.73, 0.68])
        tail /= np.linalg.norm(tail)
        encoder = Mock()
        encoder.embed_utterance.side_effect = [
            np.array([1., 0.]), np.array([0., 1.]), tail,
            np.array([0., 1.]), np.array([1., 0.]), np.array([1., 0.]),
            np.array([0., 1.]),  # Fresh context for the uncertain tail.
        ]
        cluster = Mock()
        cluster.fit_predict.return_value = np.array([0, 1, 0, 1, 0, 0])
        cluster.cluster_centers_ = np.eye(2)
        with isolated_jobs_dir(), patch.dict(sys.modules, {
            "soundfile": Mock(read=Mock(return_value=(np.zeros(73 * 16000), 16000))),
            "resemblyzer": Mock(preprocess_wav=lambda clip, source_sr: clip),
            "sklearn.cluster": Mock(KMeans=Mock(return_value=cluster)),
        }), patch.object(diarize, "_get_encoder", return_value=encoder):
            job = make_job("initial-speakers", "queued")
            job["settings"]["num_speakers"] = 2
            job["speaker_names"] = ["老石", "MJ"]
            save_job(job)
            with (
                patch.object(pipeline, "probe_duration", return_value=73),
                patch.object(pipeline, "extract_audio"),
                patch.object(pipeline, "transcribe", return_value=segments),
            ):
                pipeline.run_pipeline(job["id"])
            saved = load_job(job["id"])
        self.assertEqual(saved["status"], "done")
        self.assertEqual(encoder.embed_utterance.call_count, 7)
        self.assertEqual([s["speaker_id"] for s in saved["segments"]],
                         ["S1", "S2", "S2", "S2", "S1", "S1"])
        self.assertEqual([p["speaker_id"] for p in saved["paragraphs"]], ["S1", "S2", "S1"])
        self.assertIn("they were able to do it in three days.", saved["paragraphs"][1]["text"])
        self.assertNotIn("were. Able", saved["paragraphs"][1]["text"])
        self.assertEqual(segments, original)
        for saved_segments in (saved["segments"], saved["raw_segments"]):
            self.assertEqual([{k: s[k] for k in ("start", "end", "words")} for s in saved_segments],
                             [{k: s[k] for k in ("start", "end", "words")} for s in original])
