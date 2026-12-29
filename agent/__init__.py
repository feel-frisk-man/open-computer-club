"""Клиентский агент компьютерного клуба (Windows, стандартная библиотека).

Модуль ``agent_core`` не зависит от tkinter и содержит тестируемое ядро;
``client_agent`` — точка входа CLI/GUI. Запуск обычно выполняется скриптом:

    python agent/client_agent.py --config agent/config.json

или через ``pythonw.exe`` для работы без консоли.
"""

from .agent_core import AGENT_VERSION

__all__ = ["AGENT_VERSION"]
__version__ = AGENT_VERSION
