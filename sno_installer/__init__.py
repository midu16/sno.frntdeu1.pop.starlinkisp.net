"""SNO OpenShift Installer — Python package.

Thin, well-organized package over the production installer ``idrac_sushy.py``.

The installer lives in the module-level ``idrac_sushy.py`` at the repository root
so it stays a drop-in, directly importable, and testable entry point. This
package exposes the two reusable, environment-independent building blocks on top
of it:

  * :class:`sno_installer.errors.InstallerError` — the single failure type raised
    by the installer.
  * :class:`sno_installer.config.Settings` plus :func:`resolve_settings` —
    typed, resolved configuration derived from ``config/sno-state.yaml`` with
    environment overrides (the same precedence the Go installer used).
"""

from .config import Settings, resolve_settings
from .errors import InstallerError

__all__ = ["InstallerError", "Settings", "resolve_settings"]
__version__ = "1.0.0"
