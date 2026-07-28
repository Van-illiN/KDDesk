"""Single source of truth for the application version (project plan, stage
8Г). Read by ``installer.iss`` (via ``build.ps1``, which passes it through
the ``KDDESK_VERSION`` environment variable) and shown on the start screen -
must never drift from ``pyproject.toml``'s own ``version`` (enforced by
``tests/test_version.py``).
"""

__version__: str = "1.3.0"
