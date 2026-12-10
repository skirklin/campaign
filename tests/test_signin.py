"""Signing in as the pod's ServiceAccount: each Kubernetes token is traded once."""

import time

import pytest
from anthropic.lib.credentials import AccessToken

from campaign import signin


def test_each_identity_token_is_traded_once(tmp_path):
    token_file = tmp_path / "token"
    token_file.write_text("jwt-1\n")
    traded = []

    def trade(jwt):
        traded.append(jwt)
        return AccessToken(token=f"access-{len(traded)}", expires_at=int(time.time()) + 600)

    once = signin.OncePerToken(lambda: token_file.read_text(), trade)
    first = once()
    # Renewing early (the SDK does, two minutes before expiry) keeps what the trade gave.
    assert once() is first and once() is first
    assert traded == ["jwt-1"]

    # The kubelet writes the next token: that one is traded.
    token_file.write_text("jwt-2")
    assert once().token == "access-2"
    assert traded == ["jwt-1", "jwt-2"]


def test_a_spent_token_with_nothing_left_says_so(tmp_path):
    token_file = tmp_path / "token"
    token_file.write_text("jwt-1")
    once = signin.OncePerToken(lambda: token_file.read_text(), lambda jwt: AccessToken(token="a", expires_at=int(time.time()) - 1))
    once()
    with pytest.raises(signin.NotRenewed, match="takes each one once"):
        once()
    # Refused by the API (forced): the same token can't be traded again either.
    token_file.write_text("jwt-1")
    with pytest.raises(signin.NotRenewed):
        once(force_refresh=True)


def test_a_failed_trade_is_tried_again(tmp_path):
    token_file = tmp_path / "token"
    token_file.write_text("jwt-1")
    calls = []

    def trade(jwt):
        calls.append(jwt)
        if len(calls) == 1:
            raise RuntimeError("network")
        return AccessToken(token="a", expires_at=int(time.time()) + 600)

    once = signin.OncePerToken(lambda: token_file.read_text(), trade)
    with pytest.raises(RuntimeError):
        once()
    assert once().token == "a"
    assert calls == ["jwt-1", "jwt-1"]


def test_from_environment(monkeypatch, tmp_path):
    for name in (signin.RULE, signin.ORGANIZATION, signin.TOKEN_FILE):
        monkeypatch.delenv(name, raising=False)
    assert signin.from_environment() is None
    token_file = tmp_path / "token"
    token_file.write_text("jwt")
    monkeypatch.setenv(signin.RULE, "fdrl_x")
    monkeypatch.setenv(signin.ORGANIZATION, "org")
    monkeypatch.setenv(signin.TOKEN_FILE, str(token_file))
    assert isinstance(signin.from_environment(), signin.OncePerToken)


def test_the_client_renewing_early_does_not_trade_again(tmp_path):
    """The SDK asks again on every call within two minutes of expiry; that mustn't spend the token twice."""
    import anthropic
    import httpx2

    token_file = tmp_path / "token"
    token_file.write_text("jwt-1")
    traded, seen = [], []

    def trade(jwt):
        traded.append(jwt)
        return AccessToken(token="access-1", expires_at=int(time.time()) + 90)

    def answer(request):
        seen.append(request.headers["authorization"])
        return httpx2.Response(200, json={
            "id": "m", "type": "message", "role": "assistant", "model": "x", "content": [],
            "stop_reason": "end_turn", "stop_sequence": None, "usage": {"input_tokens": 1, "output_tokens": 1},
        })

    client = anthropic.Anthropic(
        credentials=signin.OncePerToken(lambda: token_file.read_text(), trade),
        http_client=httpx2.Client(transport=httpx2.MockTransport(answer)),
    )
    for _ in range(3):
        client.messages.create(model="x", max_tokens=1, messages=[{"role": "user", "content": "hi"}])
    assert traded == ["jwt-1"]
    assert seen == ["Bearer access-1"] * 3
