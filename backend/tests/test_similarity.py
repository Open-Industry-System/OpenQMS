import pytest
from app.utils.similarity import compute_similarity


def test_substring_match():
    score, reason = compute_similarity("Weld defect", "Weld defect cause analysis")
    assert score == 0.75
    assert reason == "substring_match"


def test_bigram_jaccard():
    # "Seal failure" vs "Seal defect" -- bigram Jaccard too low
    # use a word pair sharing more bigrams to test the Jaccard path
    score, reason = compute_similarity("Welding parameter drift", "Welding parameter runaway")
    assert score > 0.3
    assert score < 1.0
    assert reason == "text_similarity"


def test_no_match():
    score, reason = compute_similarity("abc", "xyz")
    assert score == 0.0
    assert reason == "text_similarity"


def test_empty_query():
    score, reason = compute_similarity("", "anything")
    assert score == 0.0
    assert reason == "text_similarity"
