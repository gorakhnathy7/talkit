FROM python:3.13-slim

# Bytecode written at build time rather than on every cold start, and stdout
# unbuffered so logs appear in the platform's stream as they happen instead of
# when the process exits.
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /srv

# Dependencies in their own layer: they change far less often than the code, so
# an edit to a route does not reinstall psycopg and PyMuPDF.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# Nothing here needs to write to the filesystem: PDFs are read into memory, text
# goes to Postgres, and audio is generated per request. So the process does not
# run as root.
RUN useradd --create-home --uid 10001 talkit && chown -R talkit /srv
USER talkit

EXPOSE 8000
ENTRYPOINT ["./docker-entrypoint.sh"]
