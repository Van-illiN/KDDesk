from app.rate_limiter import OfferRateLimiter


def test_allows_up_to_max_attempts_per_window() -> None:
    limiter = OfferRateLimiter(max_attempts=5, window_seconds=60.0)
    for _ in range(5):
        assert limiter.allow("controller-1", "host-1", now=1000.0)
    assert not limiter.allow("controller-1", "host-1", now=1000.0)


def test_different_pairs_are_independent() -> None:
    limiter = OfferRateLimiter(max_attempts=1, window_seconds=60.0)
    assert limiter.allow("a", "x", now=0.0)
    assert limiter.allow("a", "y", now=0.0)
    assert limiter.allow("b", "x", now=0.0)


def test_attempts_expire_after_the_window() -> None:
    limiter = OfferRateLimiter(max_attempts=1, window_seconds=60.0)
    assert limiter.allow("a", "x", now=0.0)
    assert not limiter.allow("a", "x", now=30.0)
    assert limiter.allow("a", "x", now=61.0)
