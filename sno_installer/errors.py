"""Error type shared across the SNO installer package."""


class InstallerError(Exception):
    """Raised when an installation step fails.

    Carried to the CLI boundary, printed once and mapped to a non-zero exit.
    """
