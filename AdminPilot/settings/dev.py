"""
Local development settings.

Selected by default in manage.py. Staging/production separation is deliberately
not built yet — deferred until a deployment target exists
(docs/01_Architecture.md, Architecture Decisions Still Open).
"""

import os

from .base import *  # noqa: F403
from .base import env, env_bool, env_list

DEBUG = env_bool("DEBUG", True)

# Dev-only fallback so the project runs before .env exists. Any real
# deployment reads SECRET_KEY from the environment and this default is
# never reached (prod settings will require it).
SECRET_KEY = env("SECRET_KEY", "dev-only-insecure-key-not-for-deployment")

ALLOWED_HOSTS = env_list("ALLOWED_HOSTS", "*")

CSRF_TRUSTED_ORIGINS = env_list("CSRF_TRUSTED_ORIGINS", "")

# Console backend: invite links and password-reset emails print to the terminal.
# No real email backend in V1 (docs/06_CR_Process.md CR-003).
EMAIL_BACKEND = "django.core.mail.backends.console.EmailBackend"

# Log PostgreSQL session-context calls and RLS-filtered queries while the
# isolation guarantee is verified.
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "handlers": {
        "console": {"class": "logging.StreamHandler"},
    },
    "loggers": {
        "django.db.backends": {
            "handlers": ["console"],
            "level": env("SQL_LOG_LEVEL", "INFO"),
        },
        "core.middleware": {
            "handlers": ["console"],
            "level": "DEBUG",
        },
    },
}
