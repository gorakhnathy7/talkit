"""Point the suite at a throwaway database before the app is imported.

tests/test_backend.py truncates users between tests. Run that against the
development database and it deletes real accounts, their stored credentials
and their papers -- which is exactly what happened once. The assertion below
is deliberately unforgiving: no database whose name does not end in _test may
ever be reached from here.
"""

import os

DEFAULT = "postgresql+psycopg://paper:paper@localhost:5432/audiobook_listener_test"
url = os.environ.get("TEST_DATABASE_URL", DEFAULT)

if not url.rsplit("/", 1)[-1].split("?")[0].endswith("_test"):
    raise RuntimeError(
        f"refusing to run: {url!r} is not a test database. "
        "Its name must end in _test."
    )

os.environ["DATABASE_URL"] = url
