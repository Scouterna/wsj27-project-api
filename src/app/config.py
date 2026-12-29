"""Application settings, read from the environment (and a local .env file).

`env_file=".env"` resolves relative to the working directory, so run the app from
`src/` — as start.py's launch config and the container CMD both do.
"""

from functools import lru_cache
from pathlib import Path

from pydantic import BaseModel, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class ProjectConfig(BaseModel):
    """Configuration for a single Scoutnet project."""

    id: int
    name: str
    member_key: str
    question_key: str
    group_key: str = ""  # Optional; empty string = no groups for this project
    # Key for the /api/project/checkin write endpoint (check-in state and
    # question answers). Optional; empty string = this project is read-only.
    update_key: str = ""


class Settings(BaseSettings):
    # start.py logs a configuration error, and pydantic would put the rejected
    # value in it: for SCOUTNET_PROJECTS, the API keys.
    model_config = SettingsConfigDict(env_file=".env", hide_input_in_errors=True)

    # --- Scoutnet ---
    SCOUTNET_PROJECTS: list[ProjectConfig]
    # Development only: cache raw Scoutnet GET responses in .dev_cache/ and serve
    # them instead of calling Scoutnet, for a fast startup. Delete the directory
    # to fetch fresh data. Never set this in a deployment — it would freeze the
    # app on whatever data happened to be cached first.
    SCOUTNET_DEV_CACHE: bool = False
    # Temporary, for deployments: serve every Scoutnet GET from a frozen copy of
    # .dev_cache/ in this directory and never read from Scoutnet at all. A
    # missing file is an error, not a live fetch. Writes to Scoutnet still go
    # out, unless SCOUTNET_OVERLAY is on. Put in place when Scoutnet started returning broken participant
    # answers (2026-09-25); unset it once that is fixed. The files hold
    # personal data, so they live on the persist volume, never in the repo.
    SCOUTNET_SNAPSHOT_DIR: Path | None = None
    # How often the background task refreshes the Scoutnet cache, in hours,
    # counted from 03:00 Europe/Stockholm. Hourly while the Scoutnet data is
    # still churning; set it back to 24 for a single nightly run once it has
    # settled down (autumn 2026). 0 turns the refresh off: the cache is then
    # filled once at startup and only changes through this app's own writes.
    SCOUTNET_REFRESH_INTERVAL_HOURS: int = Field(default=1, ge=0, le=24)
    # Signs the JSON this app stores in a Scoutnet question field, so a value
    # edited by hand in the Scoutnet admin GUI is detected and dropped instead
    # of being read back as if this app had written it. Unset means no signing
    # and no verification — fine locally, but a deployment should set it.
    SCOUTNET_DB_HMAC_KEY: str = ""
    # Keep every write to Scoutnet in PERSIST_DIR/scoutnet_overlay.json instead,
    # laid over what is read back, so the app behaves as if it had written. On
    # in dev, staging and local runs, off in prod: every environment reads the
    # one real Scoutnet project, and only prod may change it. Its own switch,
    # not the absence of `update_key`, so a prod that lost its key still fails
    # its writes loudly. Delete the file and restart to reset. See scoutnet.py.
    # On by default to prevent accidental writes to Scoutnet.
    SCOUTNET_OVERLAY: bool = True
    PERSIST_DIR: Path = Path("/app/persist")  # Must match volume mountPath
    # --- Database ---
    # Optional: unset means no database. The app then starts without a
    # connection and drops the /cases and /polls routers, the features that
    # need one; participants, roles and Scoutnet data are unaffected.
    # Temporary, for clusters that have no Postgres yet (scoutweb) — set this
    # as soon as one is available.
    POSTGRES_DSN: str = ""
    # --- Polls ---
    # Campfire's address in this environment. The messages about a poll end with a
    # link to the poll's page under it. Unset means the messages carry no link.
    CAMPFIRE_URL: str = ""
    # --- Serving ---
    ROOT_PATH: str = ""
    PORT: int = 8000
    DEBUG: bool = False
    # Serve /docs, /redoc and /openapi.json. Off by default, so no deployment
    # publishes a map of the API unless it asks to; dev and local runs turn it on.
    API_DOCS: bool = False
    # --- OIDC server DNS ---
    OIDC_SERVER_PATH: str = ""  # Default is to get the path from the request
    # The `aud` every accepted token must carry: auth-api's AUDIENCE. A token minted
    # for another purpose (auth-api's impersonation refresh token) carries another
    # one and must not pass as an access token.
    OIDC_AUDIENCE: str = "wsj27"
    # Drop the Secure attribute so cookies work over plain HTTP locally.
    INSECURE_COOKIES: bool = False
    # --- Metrics ---
    ACTIVE_USER_TIMEOUT_SECONDS: int = 600


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
