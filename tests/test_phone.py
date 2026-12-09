from app.services.phone import digits_only, normalize_phone


def test_russian_eight_prefix():
    assert normalize_phone("8 (999) 123-45-67") == "+79991234567"


def test_russian_ten_digits():
    assert normalize_phone("9991234567") == "+79991234567"


def test_international():
    assert normalize_phone("+7 999 123 45 67") == "+79991234567"
    assert normalize_phone("+44 20 7946 0958") == "+442079460958"


def test_local_numbers_with_region():
    # Локальные номера без международного префикса — частая запись на
    # сайтах компаний в США и Европе.
    assert normalize_phone("(212) 736-5000", "US") == "+12127365000"
    assert normalize_phone("2127365000", "US") == "+12127365000"
    assert normalize_phone("020 7946 0958", "GB") == "+442079460958"


def test_international_without_plus():
    assert normalize_phone("442079460958", "GB") == "+442079460958"
    assert normalize_phone("12127365000", "RU") == "+12127365000"


def test_invalid():
    assert normalize_phone("123") is None
    assert normalize_phone("") is None
    assert normalize_phone("не телефон") is None


def test_digits_only():
    assert digits_only("+79991234567") == "79991234567"
    assert digits_only("+7 (999) 123-45-67") == "79991234567"
