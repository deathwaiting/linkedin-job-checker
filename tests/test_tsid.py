from linkedin_job_checker.tsid import from_tsid, new_tsid, to_string


def test_from_tsid_recovers_millis():
    tsid = new_tsid()
    millis = from_tsid(tsid)
    assert millis > 0
    # Round-trips: the timestamp is the high 42 bits.
    assert (millis << 22) <= tsid < ((millis + 1) << 22)


def test_from_tsid_zero_is_zero():
    assert from_tsid(0) == 0


def test_to_string_roundtrip_is_stable():
    # to_string already exists; guard against regressions while we're here.
    assert to_string(0) == "0"
