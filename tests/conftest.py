import shutil
import sys
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


@pytest.fixture()
def workdir() -> Path:
    """Временный каталог внутри проекта.

    Не используем стандартный tmp_path: в некоторых окружениях
    (например, под Windows-песочницей) системный TMP недоступен для записи.
    """
    base = ROOT / ".test-tmp"
    base.mkdir(parents=True, exist_ok=True)
    directory = base / uuid.uuid4().hex
    directory.mkdir()
    try:
        yield directory
    finally:
        shutil.rmtree(directory, ignore_errors=True)


@pytest.fixture()
def keywords_file(workdir: Path) -> Path:
    path = workdir / "keywords.txt"
    path.write_text(
        "# тестовый набор\n"
        "АВО\n"
        "Ассоциация владельцев облигаций\n"
        "ассоциация инвесторов АВО\n"
        "!АВО-банк\n",
        encoding="utf-8",
    )
    return path
