from __future__ import annotations

import copy
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import numpy as np

from app import diarize, pipeline
from app.diarize import (
    _decode_word_labels, _nearest_segment, _refine_turns,
    _stabilize_labels, _validated_words, diarize_segments,
)
from app.utils import load_job, save_job
from tests.support import isolated_jobs_dir, make_job


def segments_at(*intervals):
    return [dict(start=start, end=end, text="Speech.") for start, end in intervals]


class SpeakerContextTests(unittest.TestCase):
    def test_ambiguous_short_island_follows_confident_surrounding_voice(self):
        segments = segments_at((0, 4.4), (4.4, 7), (7, 9.4))
        labels = np.array([1, 0, 1])
        # A real failure: a 2.6 s fragment with weak matches to both voices.
        scores = np.array([[.69, .88], [.61, .59], [.61, .76]])
        result = _stabilize_labels(segments, [0, 1, 2], labels, scores)
        self.assertEqual(result.tolist(), [1, 1, 1])
        self.assertEqual(labels.tolist(), [1, 0, 1])

    def test_preserves_confident_short_question(self):
        segments = segments_at((0, 5), (5, 6.5), (6.5, 10))
        result = _stabilize_labels(segments, [0, 1, 2], np.array([1, 0, 1]),
                                   np.array([[.65, .9], [.84, .65], [.65, .9]]))
        self.assertEqual(result.tolist(), [1, 0, 1])

    def test_does_not_guess_at_boundary_or_across_pause(self):
        scores = np.array([[.65, .9], [.61, .59], [.65, .9]])
        for segments, indices, labels in [
            (segments_at((0, 4), (4, 6), (6, 10)), [0, 1, 2], [1, 0, 0]),
            (segments_at((0, 4), (6, 8), (8, 12)), [0, 1, 2], [1, 0, 1]),
            (segments_at((0, 4), (4, 4.2), (4.2, 6), (6, 10)), [0, 2, 3], [1, 0, 1]),
        ]:
            with self.subTest(segments=segments):
                result = _stabilize_labels(segments, indices, np.array(labels), scores)
                self.assertEqual(result.tolist(), labels)

    def test_requires_both_confident_anchors_and_plausible_voice(self):
        segments = segments_at((0, 4), (4, 6), (6, 10))
        for scores in [
            [[.65, .9], [.61, .59], [.7, .74]],
            [[.65, .9], [.4, .39], [.65, .9]],
        ]:
            with self.subTest(scores=scores):
                self.assertEqual(_stabilize_labels(segments, [0, 1, 2],
                                 np.array([1, 0, 1]), np.array(scores)).tolist(), [1, 0, 1])

    def test_can_fix_multiple_fragments_but_not_a_long_turn(self):
        scores = np.array([[.65, .9], [.61, .59], [.62, .59], [.65, .9]])
        for duration, expected in [(2.8, [1, 1, 1, 1]), (5, [1, 0, 0, 1])]:
            segments = segments_at((0, 4), (4, 5), (5, 4+duration), (4+duration, 12))
            self.assertEqual(_stabilize_labels(segments, list(range(4)),
                             np.array([1, 0, 0, 1]), scores).tolist(), expected)

    def test_three_speakers_do_not_override_stronger_third_voice(self):
        scores = np.array([[.65, .9, .6], [.61, .59, .8], [.65, .9, .6]])
        self.assertEqual(_stabilize_labels(segments_at((0, 4), (4, 6), (6, 10)),
                         [0, 1, 2], np.array([1, 2, 1]), scores).tolist(), [1, 2, 1])


class SpeakerFallbackTests(unittest.TestCase):
    def test_answer_tail_uses_previous_interval_before_pause(self):
        segments = segments_at((0, 8), (8, 8.6), (11, 14))
        self.assertEqual(_nearest_segment(segments[1], segments, [0, 2]), 0)

    def test_following_interval_and_overlap(self):
        segments = segments_at((0, 4), (8, 8.5), (8.5, 12))
        self.assertEqual(_nearest_segment(segments[1], segments, [0, 2]), 2)
        self.assertEqual(_nearest_segment(dict(start=2, end=3), segments, [0, 2]), 0)

    def test_equal_gaps_use_closest_centre(self):
        segments = segments_at((0, 10), (10, 10.4), (10.4, 12))
        self.assertEqual(_nearest_segment(segments[1], segments, [0, 2]), 2)

    def test_single_speaker_needs_no_audio(self):
        self.assertEqual(diarize_segments(segments_at((0, 1), (1, 2)), Path('unused'), 1),
                         ([0, 0], 1))

    def test_preprocessed_sample_rate_and_float_threshold(self):
        segments = segments_at((0, .8), (.8, 1.6), (1.6, 2.4), (2.4, 3.2))
        encoder = Mock()
        encoder.embed_utterance.side_effect = [np.array(x) for x in [[1., 0], [0., 1], [1., 0], [0., 1]]]
        with patch('soundfile.read', return_value=(np.zeros(48000*4), 48000)), \
             patch('resemblyzer.preprocess_wav', return_value=np.zeros(16000 // 2)), \
             patch('app.diarize._get_encoder', return_value=encoder):
            labels, count = diarize_segments(segments, Path('unused'), 2)
        self.assertEqual(labels, [0, 1, 0, 1])
        self.assertEqual(count, 2)
        self.assertEqual(encoder.embed_utterance.call_count, 4)

    def test_bad_embedding_does_not_collapse_all_speakers(self):
        segments = segments_at((0, 2), (2, 4), (4, 6), (6, 8), (8, 10))
        encoder = Mock()
        encoder.embed_utterance.side_effect = [
            np.array(x) for x in [[1., 0], [np.nan, 0], [1., 0], [0., 1], [0., 1]]
        ]
        with patch('soundfile.read', return_value=(np.zeros(16000*10), 16000)), \
             patch('resemblyzer.preprocess_wav', return_value=np.zeros(16000)), \
             patch('app.diarize._get_encoder', return_value=encoder):
            labels, count = diarize_segments(segments, Path('unused'), 2)
        self.assertEqual(labels, [0, 0, 0, 1, 1])
        self.assertEqual(count, 2)


class WordBoundaryTests(unittest.TestCase):
    def test_sparse_mixed_voice_sample_is_refined_from_distinct_windows(self):
        rate = 16000
        audio = np.concatenate([np.zeros(rate*4), np.ones(rate*2),
                                np.full(rate*3, 2), np.zeros(rate*3)])
        segments = [dict(start=0, end=4, text="First voice."),
                    dict(start=4, end=9, text="Tail ends. Question goes on?", words=[
                        dict(start=4+i, end=5+i, word=w)
                        for i, w in enumerate(["Tail", " ends.", " Question", " goes", " on?"])
                    ]), dict(start=9, end=12, text="First voice again.")]
        voices = np.array([[1., 0.], [.75, .66], [.1, .995]])
        profiles = np.array([[.85, .3], [.65, .76]])
        profiles /= np.linalg.norm(profiles, axis=1, keepdims=True)
        encoder = Mock()
        encoder.embed_utterance.side_effect = lambda clip: voices[clip.astype(int)].mean(axis=0)
        with patch('resemblyzer.preprocess_wav', side_effect=lambda clip, **kw: clip):
            turns, labels = _refine_turns(segments, [0, 1, 0], audio, rate, profiles, encoder, set())
        self.assertEqual(labels, [0, 0, 1, 0])
        self.assertEqual(turns[1]['text'], "Tail ends.")
        self.assertEqual(turns[2]['text'], "Question goes on?")

    def test_mixed_chunk_is_split_without_losing_words(self):
        rate = 16000
        audio = np.concatenate([np.zeros(rate * 5), np.ones(rate * 5)])
        middle = dict(start=2, end=8, text="One two three four five six.", words=[
            dict(start=i+2, end=i+3, word=w)
            for i, w in enumerate(["One", " two", " three", " four", " five", " six."])
        ])
        segments = [dict(start=0, end=2, text="Beginning."), middle,
                    dict(start=8, end=10, text="Ending.")]
        encoder = Mock()
        encoder.embed_utterance.side_effect = lambda clip: np.array([1 - clip.mean(), clip.mean()])
        with patch('resemblyzer.preprocess_wav', side_effect=lambda clip, **kw: clip):
            turns, labels = _refine_turns(segments, [0, 0, 1], audio, rate, np.eye(2), encoder, set())
        self.assertEqual(labels, [0, 0, 1, 1])
        self.assertEqual(turns[1]['text'], "One two three")
        self.assertEqual(turns[2]['text'], "four five six.")
        self.assertEqual(turns[1]['end'], 5)
        self.assertEqual(turns[2]['start'], 5)
        self.assertEqual(middle['text'], "One two three four five six.")

    def test_split_preserves_punctuation_missing_from_words(self):
        rate = 16000
        audio = np.concatenate([np.zeros(rate * 5), np.ones(rate * 5)])
        middle = dict(start=2, end=8, text="ONE, two three! “Four five six?”", words=[
            dict(start=i+2, end=i+3, word=w)
            for i, w in enumerate("one two three four five six".split())
        ])
        segments = [dict(start=0, end=2, text="Beginning."), middle,
                    dict(start=8, end=10, text="Ending.")]
        encoder = Mock()
        encoder.embed_utterance.side_effect = lambda clip: np.array([1 - clip.mean(), clip.mean()])
        with patch("resemblyzer.preprocess_wav", side_effect=lambda clip, **kw: clip):
            turns, labels = _refine_turns(segments, [0, 0, 1], audio, rate, np.eye(2), encoder, set())
        self.assertEqual(labels, [0, 0, 1, 1])
        self.assertEqual([turn["text"] for turn in turns[1:3]], ["ONE, two three!", "“Four five six?”"])

    def test_no_split_without_valid_word_alignment(self):
        encoder = Mock()
        for words in [None, [], [dict(word="Invented", start=0, end=1)],
                      [dict(word="Actual.", start=float('nan'), end=2)]]:
            segments = [dict(start=0, end=2, text="Actual.", words=words),
                        dict(start=2, end=4, text="Other.")]
            turns, labels = _refine_turns(segments, [0, 1], np.zeros(64000), 16000,
                                         np.eye(2), encoder, {0})
            self.assertEqual(turns, segments)
            self.assertEqual(labels, [0, 1])
        encoder.embed_utterance.assert_not_called()

    def test_alignment_must_be_ordered_and_complete(self):
        segment = dict(start=0, end=2, text="One two.", words=[
            dict(word="One", start=1, end=2), dict(word=" two.", start=0, end=1)])
        self.assertEqual(_validated_words(segment), [])

    def test_no_acoustic_evidence_keeps_default_at_switch(self):
        words = [dict(start=0, end=.5), dict(start=.5, end=1)]
        labels = _decode_word_labels(np.zeros((2, 2)), words, 1, 0, 0)
        self.assertEqual(labels, [1, 1])

    def test_brief_confident_question_is_kept_between_answers(self):
        words = [dict(start=i*.3, end=(i+1)*.3) for i in range(7)]
        scores = np.array([[.6, .9], [.6, .9], [.9, .6], [.9, .6], [.9, .6], [.6, .9], [.6, .9]])
        labels = _decode_word_labels(scores, words, 1, 1, 1)
        self.assertEqual(labels, [1, 1, 0, 0, 0, 1, 1])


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
        # Initial embeddings and the short-turn context check, plus the
        # word-level speaker-change checks added by the merged implementation.
        self.assertGreaterEqual(encoder.embed_utterance.call_count, 7)
        self.assertEqual([s["speaker_id"] for s in saved["segments"]],
                         ["S1", "S2", "S2", "S2", "S1", "S1"])
        self.assertEqual([p["speaker_id"] for p in saved["paragraphs"]], ["S1", "S2", "S1"])
        self.assertIn("they were able to do it in three days.", saved["paragraphs"][1]["text"])
        self.assertNotIn("were. Able", saved["paragraphs"][1]["text"])
        self.assertEqual(segments, original)
        for saved_segments in (saved["segments"], saved["raw_segments"]):
            self.assertEqual([{k: s[k] for k in ("start", "end", "words")} for s in saved_segments],
                             [{k: s[k] for k in ("start", "end", "words")} for s in original])


if __name__ == "__main__":
    unittest.main()
