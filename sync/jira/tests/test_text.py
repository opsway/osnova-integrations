from jira_sync.text import adf_mentions, adf_text, clean


def test_flattens_nested_document_to_words():
    doc = {"type": "doc", "content": [
        {"type": "paragraph", "content": [
            {"type": "text", "text": "Fix the"},
            {"type": "text", "text": "billing flow"}]}]}
    assert adf_text(doc) == "Fix the billing flow"


def test_a_missing_body_is_empty_not_an_error():
    assert adf_text(None) == ""


def test_clean_normalises_whitespace():
    assert clean("a\n\n\n   b", "", "\tc") == "a b c"


ASKED = {"type": "doc", "content": [{"type": "paragraph", "content": [
    {"type": "mention", "attrs": {"id": "a1b2c3", "text": "@Sam Cho", "accessLevel": ""}},
    {"type": "text", "text": " Can you take a look and estimate? Thanks!"},
    {"type": "mention", "attrs": {"id": "a1b2c3", "text": "@Sam Cho"}},
    {"type": "mention", "attrs": {"id": "77ab"}}]}]}


def test_a_mention_keeps_its_name_in_the_text():
    # A mention has no text inside it, only its name in its attributes.
    assert clean(adf_text(ASKED)) == (
        "@Sam Cho Can you take a look and estimate? Thanks! @Sam Cho")


def test_the_accounts_a_body_mentions_each_once_with_its_name():
    assert adf_mentions(ASKED) == {"a1b2c3": "Sam Cho", "77ab": ""}
    assert adf_mentions(None) == {} and adf_mentions("plain") == {}
