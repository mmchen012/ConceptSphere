"""Concept Sphere Tools: only Alt+Tab Title Once and MiniTray support."""

import globalPluginHandler

from .miniTray import MiniTraySupport
from .titleOnce import GlobalPlugin as TitleOnce


class GlobalPlugin(globalPluginHandler.GlobalPlugin):
    """One add-on identity and one owner for each speech feature."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._mini = None
        self._titles = None
        try:
            # Consume private MiniTray packets before the title-only filter.
            self._mini = MiniTraySupport()
            self._titles = TitleOnce()
        except Exception:
            self.terminate()
            raise

    def event_foreground(self, obj, nextHandler):
        if self._mini and self._mini.suppress_bridge_event(obj):
            return
        nextHandler()

    def event_gainFocus(self, obj, nextHandler):
        if self._mini and self._mini.suppress_bridge_event(obj):
            return
        nextHandler()

    def event_focusEntered(self, obj, nextHandler):
        if self._mini and self._mini.suppress_bridge_event(obj):
            return
        nextHandler()

    def terminate(self):
        # Undo hooks in reverse installation order, including partial starts.
        try:
            if self._titles is not None:
                self._titles.terminate()
                self._titles = None
        finally:
            try:
                if self._mini is not None:
                    self._mini.terminate()
                    self._mini = None
            finally:
                super().terminate()
