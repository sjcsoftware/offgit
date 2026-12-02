"""Ordered schema migrations.

``MIGRATIONS[n]`` upgrades a store from ``user_version == n - 1`` to ``n``.
Version 1 is the initial schema (applied by ``offgitd init-store``).
Each step runs inside one transaction; ``offgitd migrate`` always takes
a consistent pre-migration copy first.
"""

from offgit.server.migrations.v001_initial import SQL as V001

MIGRATIONS: dict[int, str] = {1: V001}
LATEST = max(MIGRATIONS)
