from __future__ import annotations

import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import numpy as np

from app.diarize import (
    _decode_word_labels, _nearest_segment, _refine_turns,
    _stabilize_labels, _validated_words, diarize_segments,
)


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


if __name__ == '__main__':
    unittest.main()
