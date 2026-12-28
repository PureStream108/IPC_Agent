"""Edge browser collaboration for IPC Ops sessions."""

from backend.browser.errors import BrowserError
from backend.browser.service import BrowserService, get_browser_service

__all__ = ["BrowserError", "BrowserService", "get_browser_service"]
