from datetime import datetime

from app.utils import in_window, parse_hhmm, render_template


def test_render_name():
    assert render_template("Привет, {{name}}!", name="Иван") == "Привет, Иван!"


def test_render_fallback_name():
    assert render_template("Привет, {{ name }}!", name="  ") == "Привет, друг!"


def test_render_all_placeholders():
    text = "{{name}} {{phone}} {{city}}"
    assert render_template(text, name="Аня", phone="+79990000000", note="Москва") == (
        "Аня +79990000000 Москва"
    )


def test_render_unknown_placeholder_kept():
    assert render_template("{{unknown}}", name="Аня") == "{{unknown}}"


def test_parse_hhmm():
    assert parse_hhmm("09:30") == (9, 30)
    assert parse_hhmm("bad") == (9, 0)


def test_in_window():
    at = datetime(2026, 1, 1, 12, 0)
    assert in_window("09:00", "21:00", at=at) is True
    at_night = datetime(2026, 1, 1, 23, 0)
    assert in_window("09:00", "21:00", at=at_night) is False


def test_in_window_cross_midnight():
    at = datetime(2026, 1, 1, 23, 0)
    assert in_window("22:00", "06:00", at=at) is True
    at_day = datetime(2026, 1, 1, 12, 0)
    assert in_window("22:00", "06:00", at=at_day) is False
