import pytest

from github_reader import signature

from .conftest import SECRET, sign

BODY = b'{"zen": "Keep it logically awesome."}'


def test_genuine():
    signature.verify(SECRET, sign(BODY)["X-Hub-Signature-256"], BODY)


@pytest.mark.parametrize("header", [None, "", "sha256=deadbeef", "sha1=abc", "sha256=\xe9"])
def test_refused(header):
    with pytest.raises(signature.SignatureError):
        signature.verify(SECRET, header, BODY)


def test_other_secret_refused():
    with pytest.raises(signature.SignatureError):
        signature.verify(SECRET, sign(BODY, "another")["X-Hub-Signature-256"], BODY)


def test_body_changed_refused():
    with pytest.raises(signature.SignatureError):
        signature.verify(SECRET, sign(BODY)["X-Hub-Signature-256"], BODY + b" ")


def test_no_secret_refuses_everything():
    with pytest.raises(signature.SignatureError):
        signature.verify("", sign(BODY, "")["X-Hub-Signature-256"], BODY)
