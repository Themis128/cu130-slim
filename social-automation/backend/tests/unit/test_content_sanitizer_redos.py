"""ReDoS regression + behaviour equivalence for _unwrap_embedded_json."""

import time

import app.services.content_sanitizer as CS


def test_unwrap_fallback_equivalence():
    assert CS._unwrap_embedded_json('{"text": "clean copy"}') == "clean copy"
    assert CS._unwrap_embedded_json('{"content": "alt key"}') == "alt key"
    assert CS._unwrap_embedded_json("plain copy") == "plain copy"
    assert CS._unwrap_embedded_json("{not json brace}") == "{not json brace}"
    blob = '{"text": "raw\nnewline body", "hashtags": ["x"]}'
    assert CS._unwrap_embedded_json(blob) == "raw\nnewline body"


def test_unwrap_fallback_edge_spans():
    assert CS._unwrap_embedded_json('{"textx": "not a key"}') == '{"textx": "not a key"}'
    assert CS._unwrap_embedded_json('{"text": "abc') == '{"text": "abc'
    esc = '{"text": "a \\"b\\" c\n", "x": 1}'
    assert CS._unwrap_embedded_json(esc) == 'a \\"b\\" c\n'
    multi = '{"body": "first", "text": "second\nline"}'
    assert CS._unwrap_embedded_json(multi) == "first"


def test_unwrap_adversarial_repeated_keys_fast():
    adversarial = '{"text": ' + '"text": ' * 25000
    assert len(adversarial) >= 200_000
    start = time.perf_counter()
    assert CS._unwrap_embedded_json(adversarial) == adversarial
    assert time.perf_counter() - start < 1.0


def test_unwrap_adversarial_quote_space_runs_fast():
    adversarial = '{"text": "' + '"   ' * 40000
    start = time.perf_counter()
    assert CS._unwrap_embedded_json(adversarial) == adversarial
    assert time.perf_counter() - start < 1.0


def test_sanitize_post_text_through_fallback():
    assert CS.sanitize_post_text('{"text": "a \\"b\\" c\n", "x": 1}') == 'a \\"b\\" c'
    assert CS.sanitize_post_text("") == ""
