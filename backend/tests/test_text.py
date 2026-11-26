from app.utils.text import extract_keywords


def test_chinese_punctuation_split():
    result = extract_keywords("Kaltlötstelle\uff1bParameterdrift\uff0cÜbertemperatur")
    assert result == ["Kaltlötstelle", "Parameterdrift", "Übertemperatur"]


def test_english_space_split():
    result = extract_keywords("welding defect parameter drift")
    assert result == ["welding", "defect", "parameter", "drift"]


def test_mixed_text():
    result = extract_keywords("Kaltlötstelle welding defect\uff1bTemperaturfehler")
    assert "Kaltlötstelle" in result
    assert "welding" in result
    assert "defect" in result
    assert "Temperaturfehler" in result


def test_filters_short_tokens():
    result = extract_keywords("A B ok world")
    assert "A" not in result
    assert "B" not in result
    assert "ok" in result
    assert "world" in result


def test_filters_numbers():
    result = extract_keywords("Temperatur 123 Drift 456")
    assert result == ["Temperatur", "Drift"]


def test_empty_string():
    result = extract_keywords("")
    assert result == []


def test_dedup_preserves_order():
    result = extract_keywords("Drift\uff1bDrift\uff1bLunker")
    assert result == ["Drift", "Lunker"]


def test_min_length_param():
    result = extract_keywords("A BC DEF", min_length=3)
    assert result == ["DEF"]
