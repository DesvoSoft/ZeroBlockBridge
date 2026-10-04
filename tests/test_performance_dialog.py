"""Chart geometry of the Performance dialog (pure functions)."""

import datetime

import pytest

from app.ui.performance_dialog import _PAD_BOTTOM, _PAD_LEFT, _PAD_RIGHT, _PAD_TOP, nice_ceiling, plot_points

T0 = datetime.datetime(2026, 10, 5, 12, 0, 0)
W, H = 400, 200


def test_points_span_the_plot_area():
    times = [T0, T0 + datetime.timedelta(minutes=30), T0 + datetime.timedelta(hours=1)]
    points = plot_points(times, [0, 50, 100], T0, T0 + datetime.timedelta(hours=1), 100, W, H)
    assert points[0] == (_PAD_LEFT, H - _PAD_BOTTOM)
    assert points[2] == (W - _PAD_RIGHT, _PAD_TOP)
    assert points[1] == pytest.approx(((_PAD_LEFT + W - _PAD_RIGHT) / 2, (_PAD_TOP + H - _PAD_BOTTOM) / 2))


def test_values_outside_the_range_are_clamped_to_the_plot():
    before, after = T0 - datetime.timedelta(hours=1), T0 + datetime.timedelta(hours=5)
    points = plot_points([before, after], [-5, 999], T0, T0 + datetime.timedelta(hours=1), 100, W, H)
    assert points == [(_PAD_LEFT, H - _PAD_BOTTOM), (W - _PAD_RIGHT, _PAD_TOP)]


def test_zero_span_and_zero_maximum_do_not_divide_by_zero():
    assert plot_points([T0], [0], T0, T0, 0, W, H)


@pytest.mark.parametrize("value,expected", [
    (0, 1.0), (1.05, 2), (900, 1000), (1100, 2000), (2150, 2500), (4300, 5000), (8192, 10000),
])
def test_nice_ceiling(value, expected):
    assert nice_ceiling(value) == expected
