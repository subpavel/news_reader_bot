from code.handlers import parse_export_command


def test_parse_export_command() -> None:
    assert parse_export_command("") == (30, "csv")
    assert parse_export_command("7") == (7, "csv")
    assert parse_export_command("7d") == (7, "csv")
    assert parse_export_command("7 xlsx") == (7, "xlsx")
    assert parse_export_command("xlsx") == (30, "xlsx")
    assert parse_export_command("0") == (1, "csv")
    assert parse_export_command("9999") == (365, "csv")
    assert parse_export_command("bad") is None
