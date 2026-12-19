"""Run the SNO installer as ``python -m sno_installer <command> ...``.

Delegates to the production CLI in ``idrac_sushy.py`` so behaviour is identical
to ``python idrac_sushy.py <command> ...`` and to the ``sno-installer`` CLI the
Makefile drives.
"""

from idrac_sushy import main

if __name__ == "__main__":
    main()
