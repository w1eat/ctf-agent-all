from backend.agents.codex_solver import _provider_unavailable


def test_transient_provider_errors_are_classified_for_fallback():
    assert _provider_unavailable(
        "unexpected status 503 Service Unavailable: No available channel for model gpt-5.4"
    )
    assert _provider_unavailable("502 Bad Gateway: httpConnectionFailed")
    assert _provider_unavailable("Service temporarily unavailable")
    assert not _provider_unavailable("invalid request schema")
