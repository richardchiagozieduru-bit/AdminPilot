"""Vercel serverless WSGI entrypoint for AdminPilot."""

import os
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "AdminPilot.settings.prod")

from django.core.wsgi import get_wsgi_application

app = get_wsgi_application()
