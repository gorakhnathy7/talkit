#!/bin/sh
# Migrate, then serve. The schema has to exist before the first request, and a
# release hook is one more platform-specific thing to get wrong -- doing it here
# means the container is correct on any host that can run a container.
#
# This assumes one instance starting at a time. Alembic takes no lock, so N
# replicas booting together can race on the same revision; past one instance,
# move this to the platform's release command and drop it from here.
set -e

alembic upgrade head

# PORT comes from the host. Binding anything else reads as a failed deploy.
exec uvicorn app.main:app --host 0.0.0.0 --port "${PORT:-8000}"
