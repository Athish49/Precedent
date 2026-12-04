"""Tests for the zone vocabulary helpers (task 1.0)."""

import pytest

from app.services.contract_analysis.models import VALID_ZONES, normalize_zone, worse_zone


class TestNormalizeZone:
    @pytest.mark.parametrize("zone", VALID_ZONES)
    def test_valid_zone_passes_through(self, zone):
        assert normalize_zone(zone) == zone

    @pytest.mark.parametrize(
        "raw,expected",
        [
            ("GREEN", "green"),
            ("Yellow", "yellow"),
            ("RED", "red"),
            ("  green", "green"),
            ("yellow  ", "yellow"),
            ("  Red  ", "red"),
        ],
    )
    def test_mixed_case_and_whitespace(self, raw, expected):
        assert normalize_zone(raw) == expected

    def test_unknown_value_fails_closed_to_red(self):
        assert normalize_zone("amber") == "red"

    def test_unknown_value_none_literal_string_fails_closed(self):
        assert normalize_zone("none") == "red"

    def test_empty_string_fails_closed(self):
        assert normalize_zone("") == "red"

    def test_none_passes_through_as_none(self):
        assert normalize_zone(None) is None

    def test_custom_default_is_honored(self):
        assert normalize_zone("amber", default="yellow") == "yellow"

    def test_valid_zone_ignores_default(self):
        assert normalize_zone("green", default="red") == "green"


class TestWorseZone:
    def test_red_beats_yellow(self):
        assert worse_zone("red", "yellow") == "red"
        assert worse_zone("yellow", "red") == "red"

    def test_yellow_beats_green(self):
        assert worse_zone("yellow", "green") == "yellow"
        assert worse_zone("green", "yellow") == "yellow"

    def test_red_beats_green(self):
        assert worse_zone("red", "green") == "red"
        assert worse_zone("green", "red") == "red"

    def test_equal_zones(self):
        for zone in VALID_ZONES:
            assert worse_zone(zone, zone) == zone

    def test_none_loses_to_any_zone(self):
        assert worse_zone(None, "green") == "green"
        assert worse_zone("red", None) == "red"

    def test_both_none_is_none(self):
        assert worse_zone(None, None) is None

    def test_unnormalized_input_normalizes_instead_of_raising(self):
        # Regression for pending_fixes.md #5: worse_zone used to index
        # _ZONE_RANK directly and would KeyError on a raw caller-supplied
        # string instead of normalizing (fail-closed to red) like every
        # other zone-consuming function in this module.
        assert worse_zone("amber", "green") == "red"
        assert worse_zone(" RED ", "yellow") == "red"
        assert worse_zone("green", "not-a-zone") == "red"
