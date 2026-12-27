"""Intros-and-credits settings: on or off is the plugin's (Plugins › Manage). When it runs (the nightly window, and
"while nobody's watching") and its pause are the core's, for its queue; the window is read here for its settings
page.
"""

from dataclasses import dataclass

from sanjuro.plugin_api import schedule
from . import ctx


@dataclass
class Config:
    enabled: bool = False
    window: tuple = None
    idle: bool = False

    def in_window(self, now):
        return schedule.Schedule(window=self.window).in_window(now)

    def window_text(self):
        return f"{self.window[0]:%H:%M}–{self.window[1]:%H:%M}"


def load(db):
    server = schedule.load(db)
    return Config(enabled=ctx().enabled, window=server.window, idle=server.idle)
