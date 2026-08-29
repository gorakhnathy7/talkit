"""Entrypoint. The application itself lives in app/main.py."""

from app.main import app

__all__ = ["app"]

if __name__ == "__main__":
    import os

    import uvicorn

    # PORT is assigned by the host, not chosen by the application. A container
    # that binds a port nobody routes to reads to the platform as a failed
    # deploy, with a healthy process and no traffic.
    uvicorn.run("app.main:app", host="0.0.0.0",
                port=int(os.getenv("PORT", "8000")))
