"""ASGI entry point: ``uvicorn main:app`` / ``gunicorn main:app -k uvicorn.workers.UvicornWorker``."""

from app.factory import create_app

app = create_app()
