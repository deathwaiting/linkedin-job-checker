from linkedin_job_checker.tsid import from_tsid, new_tsid, to_string


def test_tsid_is_monotonically_increasing():
    previous = 0
    for _ in range(1000):
        value = new_tsid()
        assert value > previous
        previous = value


def test_tsid_fits_signed_64_bit():
    assert new_tsid() < 2**63


def test_to_string_roundtrip_is_stable_and_nonempty():
    tsid = new_tsid()
    s = to_string(tsid)
    assert isinstance(s, str) and s
    assert to_string(tsid) == s  # deterministic for the same int


def test_to_string_is_crockford_base32():
    # Crockford excludes I, L, O, U; sample a large value and check charset.
    s = to_string(2**62)
    assert all(c in "0123456789ABCDEFGHJKMNPQRSTVWXYZ" for c in s)


def test_from_tsid_recovers_millis():
    tsid = new_tsid()
    millis = from_tsid(tsid)
    assert millis > 0
    # Round-trips: the timestamp is the high 42 bits.
    assert (millis << 22) <= tsid < ((millis + 1) << 22)


def test_from_tsid_zero_is_zero():
    assert from_tsid(0) == 0
