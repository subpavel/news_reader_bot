"""Мониторинг упоминаний в СМИ, Telegram, форумах и Пульсе.

Пакет содержит:
    config    — загрузка настроек из YAML и переменных окружения;
    keywords  — поиск ключевых слов с учётом морфологии;
    sources   — адаптеры источников (RSS, Дзен, Telegram);
    storage   — SQLite: подписчики, увиденные материалы, статистика;
    notifier  — форматирование и отправка уведомлений;
    app       — сборка aiogram-бота, команды и фоновый мониторинг.
"""

__version__ = "1.0.0"

# Совместимость с stdlib-модулем `code`: его импортирует pdb/pytest при
# отладке. Наш пакет называется так же, поэтому переэкспортируем публичные
# атрибуты стандартного модуля (InteractiveConsole, interact, compile_command и т.д.).
import importlib.util as _importlib_util
import sysconfig as _sysconfig
import types as _types
from pathlib import Path as _Path

_stdlib_code_path = _Path(_sysconfig.get_paths()["stdlib"]) / "code.py"
if _stdlib_code_path.is_file():
    _spec = _importlib_util.spec_from_file_location("_stdlib_code", _stdlib_code_path)
    if _spec is not None and _spec.loader is not None:
        _stdlib_code = _importlib_util.module_from_spec(_spec)
        _spec.loader.exec_module(_stdlib_code)
        for _name in dir(_stdlib_code):
            _value = getattr(_stdlib_code, _name)
            if (
                not _name.startswith("__")
                and not isinstance(_value, _types.ModuleType)
                and _name not in globals()
            ):
                globals()[_name] = _value
