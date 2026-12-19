import pytest

from app.cache.embedder import GeminiEmbedder


def make(dim=768):
    return GeminiEmbedder("not-a-real-key", "gemini-embedding-001", dim)


def test_parse_normalises_to_unit_length():
    vec = make()._parse({"embedding": {"values": [3.0, 4.0] + [0.0] * 766}})
    assert len(vec) == 768
    assert vec[0] == pytest.approx(0.6)
    assert vec[1] == pytest.approx(0.8)
    assert sum(x * x for x in vec) == pytest.approx(1.0)


def test_parse_rejects_wrong_length():
    with pytest.raises(RuntimeError):
        make()._parse({"embedding": {"values": [1.0] * 767}})


def test_empty_api_key_raises():
    with pytest.raises(RuntimeError):
        GeminiEmbedder("", "gemini-embedding-001", 768)


def test_name_includes_model_and_dimension():
    assert make().name == "gemini-embedding-001-768"
    assert make(256).dim == 256


def test_api_key_goes_in_a_header_not_the_url():
    embedder = make()
    assert "not-a-real-key" not in embedder._url
    assert embedder._headers["x-goog-api-key"] == "not-a-real-key"
