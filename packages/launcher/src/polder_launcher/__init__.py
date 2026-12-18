"""polder-launcher: the `polder` command that starts, stops, and checks a local Polder.

It starts one supervisor (``tools/run-all.py``) in the background and talks to it through the
supervisor's loopback control channel (ADR 0015). See ``polder_launcher.cli``.
"""

__version__ = "0.1.0rc1"
