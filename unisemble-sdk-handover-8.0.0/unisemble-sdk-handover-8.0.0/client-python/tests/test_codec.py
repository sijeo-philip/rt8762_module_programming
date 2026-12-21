import pytest

from unisemble_client.codec import (
    InvalidMacError,
    int_to_mac,
    is_valid_mac,
    mac_to_int,
    normalize_mac,
)


def test_valid_wire_mac():
    assert is_valid_mac("F05ECD39F108")
    assert not is_valid_mac("f05ecd39f108")  # lowercase is not canonical wire form
    assert not is_valid_mac("F05ECD39F10")  # 11 chars
    assert not is_valid_mac("F05ECD39F108A")  # 13 chars


def test_normalize_accepts_lower_mixed_and_0x():
    assert normalize_mac("f05ecd39f108") == "F05ECD39F108"
    assert normalize_mac("0xF05ECD39F108") == "F05ECD39F108"
    assert normalize_mac("  F05ecd39F108 ") == "F05ECD39F108"


def test_normalize_rejects_garbage():
    with pytest.raises(InvalidMacError):
        normalize_mac("ZZZZZZZZZZZZ")
    with pytest.raises(InvalidMacError):
        normalize_mac("12345")


def test_codec_roundtrip_matches_contract_literals():
    # size=2000 from F05ECD39F108 -> range_end F05ECD39F8D7.
    start = mac_to_int("F05ECD39F108")
    assert int_to_mac(start + 1999) == "F05ECD39F8D7"
    assert int_to_mac(mac_to_int("F05ECD39F108")) == "F05ECD39F108"


def test_int_to_mac_range_guard():
    with pytest.raises(InvalidMacError):
        int_to_mac(-1)
    with pytest.raises(InvalidMacError):
        int_to_mac(0x1000000000000)
