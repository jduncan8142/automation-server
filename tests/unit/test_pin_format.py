"""PIN format: 4-8 digits always, even when a configured length is given."""

from __future__ import annotations

from automation_server.auth.pin import valid_pin_format


def test_pin_format_bounds() -> None:
    assert valid_pin_format("123456") and valid_pin_format("123456", 6) and valid_pin_format("1234", 4)
    assert not valid_pin_format("7", 1)  # a configured length can never go below 4
    assert not valid_pin_format("123456789", 9)
    assert not valid_pin_format("12345", 6) and not valid_pin_format("12ab56")
    assert not valid_pin_format("١٢٣٤")  # non-ASCII digits
