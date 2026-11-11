from region_atlas.evidence import locate


def test_locate_ignores_punctuation_case_and_markup() -> None:
    text = (
        "Intro.\n\nOur unified harness yields 8.1%41.6% relative\nimprovements, _with good views_."
    )
    span = locate("yields 8.1%-41.6% relative improvements", text)
    assert span is not None
    assert text[span[0] : span[1]] == "yields 8.1%41.6% relative\nimprovements"
    assert locate("With Good Views", text) is not None


def test_locate_rejects_missing_or_short_quotes() -> None:
    text = "The model reaches 78% on ten tasks."
    assert locate("The model reaches 87% on ten tasks.", text) is None
    assert locate("78%", text) is None
