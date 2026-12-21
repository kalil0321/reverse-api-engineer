"""The CLI's settings and run history: one object each, shared by every command and the session."""

from .config import ConfigManager
from .session import SessionManager
from .utils import get_config_path, get_history_path

config_manager = ConfigManager(get_config_path())
session_manager = SessionManager(get_history_path())
