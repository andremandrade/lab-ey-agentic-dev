"""ASGI entrypoint: `uvicorn tax_filing.main:app`."""

from tax_filing.app import create_app
from tax_filing.config import Settings

app = create_app(Settings.from_env())
