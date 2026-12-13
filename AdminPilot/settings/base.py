"""
Settings shared by every environment.

Nothing environment-specific belongs here — no secrets, no database
credentials, no DEBUG. Those live in dev.py / (later) prod.py, read from
the environment. See docs/07_Implementation_Roadmap.md Phase 0.
"""

import os
from pathlib import Path

from dotenv import load_dotenv

# settings/base.py -> AdminPilot/ -> repo root
BASE_DIR = Path(__file__).resolve().parent.parent.parent

load_dotenv(BASE_DIR / ".env")


def env(name, default=None, required=False):
    """Read an environment variable, failing loudly when one is required.

    A variable present but blank counts as unset. `.env` ships with its keys
    listed and empty (`SECRET_KEY=`), so `os.environ.get` finds `""` and a
    caller's default is never reached — which silently defeats every dev-only
    fallback in dev.py. `required` already read blank as missing; this makes the
    default path agree with it.

    Callers that want blank to mean something pass "" as the default and get it
    back either way — DB_USER/DB_PASSWORD do exactly that, where empty is the
    signal for Windows integrated auth.
    """
    value = os.environ.get(name, default)
    if value is None or value == "":
        value = default
    if required and not value:
        raise RuntimeError(
            f"Required environment variable {name!r} is not set. "
            f"Copy .env.example to .env and fill it in."
        )
    return value


def env_bool(name, default=False):
    return env(name, str(default)).strip().lower() in {"1", "true", "yes", "on"}


def env_list(name, default=None):
    raw = env(name, default)
    if not raw:
        return []
    if isinstance(raw, (list, tuple, set)):
        return list(raw)
    return [item.strip() for item in raw.split(",") if item.strip()]


# --- Hosts & Security -----------------------------------------------------
SECRET_KEY = env("SECRET_KEY", "django-insecure-apex-production-secret-key-2026!")
DEBUG = env_bool("DEBUG", False)

ALLOWED_HOSTS = env_list("ALLOWED_HOSTS", "*")

website_hostname = os.environ.get("WEBSITE_HOSTNAME")
if website_hostname and website_hostname not in ALLOWED_HOSTS:
    ALLOWED_HOSTS.append(website_hostname)
if ".azurewebsites.net" not in ALLOWED_HOSTS and "*" not in ALLOWED_HOSTS:
    ALLOWED_HOSTS.append(".azurewebsites.net")

for vercel_env in ("VERCEL_URL", "VERCEL_PROJECT_PRODUCTION_URL"):
    vercel_host = os.environ.get(vercel_env, "").strip()
    if vercel_host and vercel_host not in ALLOWED_HOSTS:
        ALLOWED_HOSTS.append(vercel_host)
if ".vercel.app" not in ALLOWED_HOSTS and "*" not in ALLOWED_HOSTS:
    ALLOWED_HOSTS.append(".vercel.app")

CSRF_TRUSTED_ORIGINS = env_list("CSRF_TRUSTED_ORIGINS", "")
if website_hostname:
    azure_origin = f"https://{website_hostname}"
    if azure_origin not in CSRF_TRUSTED_ORIGINS:
        CSRF_TRUSTED_ORIGINS.append(azure_origin)
if "https://*.azurewebsites.net" not in CSRF_TRUSTED_ORIGINS:
    CSRF_TRUSTED_ORIGINS.append("https://*.azurewebsites.net")

for vercel_env in ("VERCEL_URL", "VERCEL_PROJECT_PRODUCTION_URL"):
    vercel_host = os.environ.get(vercel_env, "").strip()
    if vercel_host:
        vercel_origin = f"https://{vercel_host}"
        if vercel_origin not in CSRF_TRUSTED_ORIGINS:
            CSRF_TRUSTED_ORIGINS.append(vercel_origin)
if "https://*.vercel.app" not in CSRF_TRUSTED_ORIGINS:
    CSRF_TRUSTED_ORIGINS.append("https://*.vercel.app")


# --- Applications ---------------------------------------------------------
#
# django.contrib.admin is deliberately absent (docs/06_CR_Process.md CR-004):
# pointed at RLS-protected tables it needs session-context plumbing built
# solely for its benefit, and nothing in the specs uses it.

DJANGO_APPS = [
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
]

# Seven apps mirroring the module boundaries in docs/03_Views_and_Endpoints.md
# (docs/01_Architecture.md ADR-003). "platform" shadows the stdlib module name,
# so it is imported as a package under the project, never bare.
LOCAL_APPS = [
    "core",
    "accounts",
    "platform_admin",
    "academic",
    "students",
    "billing",
    "reports",
    "attendance",
]

INSTALLED_APPS = LOCAL_APPS + DJANGO_APPS

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
]

try:
    import whitenoise  # noqa: F401
    MIDDLEWARE.append("whitenoise.middleware.WhiteNoiseMiddleware")
except ImportError:
    pass

MIDDLEWARE.extend([
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    # Sets SESSION_CONTEXT for SQL Server RLS on every request. Must come
    # after AuthenticationMiddleware (needs request.user) and before any
    # middleware that queries tenant-scoped tables.
    # docs/01_Architecture.md — highest-risk detail in the platform.
    "core.middleware.TenantContextMiddleware",
])

ROOT_URLCONF = "AdminPilot.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                # Sidebar entries filtered by role, server-side. The sidebar is
                # built from core.permissions so it cannot disagree with the
                # gate on the views themselves (docs/08_UI_UX.md).
                "core.context_processors.navigation",
            ],
        },
    },
]

WSGI_APPLICATION = "AdminPilot.wsgi.application"
ASGI_APPLICATION = "AdminPilot.asgi.application"


# --- Database -------------------------------------------------------------
#
# PostgreSQL via django.db.backends.postgresql (and dj-database-url when
# DATABASE_URL is provided, e.g. Neon / Supabase on Vercel). Row-Level Security
# policies are applied by hand-written RunPython migrations.
import dj_database_url

DATABASE_URL = env("DATABASE_URL", "")
DB_CONN_MAX_AGE = int(env("DB_CONN_MAX_AGE", "0"))

if DATABASE_URL:
    DATABASES = {
        "default": dj_database_url.parse(
            DATABASE_URL,
            conn_max_age=DB_CONN_MAX_AGE,
            conn_health_checks=True,
        )
    }
else:
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.postgresql",
            "NAME": env("DB_NAME", "adminpilot_dev"),
            "USER": env("DB_USER", "adminpilot_user"),
            "PASSWORD": env("DB_PASSWORD", ""),
            "HOST": env("DB_HOST", "127.0.0.1"),
            "PORT": env("DB_PORT", "5432"),
            "CONN_MAX_AGE": DB_CONN_MAX_AGE,
            "CONN_HEALTH_CHECKS": True,
        }
    }

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"


# --- Authentication -------------------------------------------------------

AUTH_USER_MODEL = "accounts.User"

# Two backends because Super Admins are a different model, not a role (CR-004).
# Order matters: an institution login attempt should not walk the platform
# table first. Neither backend is Django's ModelBackend — the institution one
# needs the RLS auth-lookup exemption around every read of `users`, which
# ModelBackend knows nothing about (accounts/backends.py).
AUTHENTICATION_BACKENDS = [
    "accounts.backends.InstitutionUserBackend",
    "platform_admin.backends.PlatformUserBackend",
]

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

LOGIN_URL = "/login/"
LOGIN_REDIRECT_URL = "/"
LOGOUT_REDIRECT_URL = "/login/"

# --- Session & Security ---------------------------------------------------
# Auto-expire session when browser is closed to protect school data on shared computers
SESSION_EXPIRE_AT_BROWSER_CLOSE = True
SESSION_COOKIE_AGE = 86400  # 24 hours max session while browser remains open
SESSION_COOKIE_HTTPONLY = True
SESSION_SAVE_EVERY_REQUEST = True


# --- Internationalization -------------------------------------------------
#
# Per-institution timezone is stored on the Institution row and applied per
# request; this is only the platform default (docs/02_Database.md).

LANGUAGE_CODE = "en-us"
TIME_ZONE = "UTC"
USE_I18N = True
USE_TZ = True


# --- Static files ---------------------------------------------------------

STATIC_URL = "static/"
STATICFILES_DIRS = [BASE_DIR / "static"]
STATIC_ROOT = BASE_DIR / "staticfiles"
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "whitenoise.storage.CompressedStaticFilesStorage"},
}
WHITENOISE_USE_FINDERS = True
