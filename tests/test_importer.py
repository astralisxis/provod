from app.services.importer import _rows_from_pasted_text, parse_rows


def test_parse_with_header():
    rows = [
        ["phone", "name"],
        ["+7 999 123-45-67", "Иван"],
        ["8 999 765-43-21", "Мария"],
    ]
    parsed = parse_rows(rows)
    assert len(parsed) == 2
    assert parsed[0].phone_raw == "+7 999 123-45-67"
    assert parsed[0].name == "Иван"
    assert parsed[0].error is None
    assert parsed[1].name == "Мария"


def test_parse_without_header():
    rows = [["+79991234567", "Иван"], ["+79997654321", "Мария"]]
    parsed = parse_rows(rows)
    assert len(parsed) == 2
    assert parsed[0].name == "Иван"


def test_parse_invalid_row():
    rows = [["bad-number", "Пётр"]]
    parsed = parse_rows(rows)
    assert len(parsed) == 1
    assert parsed[0].error is not None


def test_parse_notes_column():
    rows = [
        ["телефон", "имя", "город"],
        ["+79991234567", "Иван", "Москва"],
    ]
    parsed = parse_rows(rows)
    assert parsed[0].name == "Иван"


def test_pasted_text_comma_semicolon_tab():
    text = "\n".join(
        [
            "phone,name",
            "+79991234567, Иван",
            "8 999 765-43-21; Мария",
            "+7 999 333-22-11\tАлексей",
            "+79994445566",
        ]
    )
    parsed = parse_rows(_rows_from_pasted_text(text))
    assert [row.name for row in parsed] == ["Иван", "Мария", "Алексей", ""]
    assert all(row.error is None for row in parsed)


def test_pasted_text_skips_empty_lines():
    parsed = parse_rows(_rows_from_pasted_text("\n\n+79991234567\n\n"))
    assert len(parsed) == 1

