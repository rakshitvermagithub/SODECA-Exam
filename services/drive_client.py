"""
Builds the Google Drive service from the OAuth token stored in the Flask session.

Two layers:
  build_drive_service()   -> returns a service, or raises DriveAuthError
  @drive_service_required -> optional decorator that calls the above function for a route,
"""

from datetime import datetime, timezone
from functools import wraps

from flask import current_app, flash, redirect, session, url_for
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build

class DriveAuthError(Exception):
    """Raised when the Drive service can't be built (not authorized, bad token, etc.)."""

def build_drive_service():
    token = session.get("drive_auth_token")
    if not token:
        raise DriveAuthError("Please authorize Google Drive")

    # OAuth libraries often return scope as one space-separated string
    scopes = token.get("scope", [])
    if isinstance(scopes, str):
        scopes = scopes.split()

    # google-auth expects a naive UTC datetime
    expires_at = token.get("expires_at")
    expiry = (
        datetime.fromtimestamp(expires_at, tz=timezone.utc).replace(tzinfo=None)
        if expires_at else None
    )

    try:
        creds = Credentials(
            token=token.get("access_token"),
            refresh_token=token.get("refresh_token"),
            token_uri=current_app.config.get(
                "GOOGLE_TOKEN_URI", "https://oauth2.googleapis.com/token"
            ),
            client_id=current_app.config["DRIVE_CLIENT_ID"],
            client_secret=current_app.config["DRIVE_CLIENT_SECRET"],
            scopes=scopes,
            expiry=expiry,
        )
        return build("drive", "v3", credentials=creds, cache_discovery=False)
    except Exception as e:
        current_app.logger.exception("Error building Drive service")
        raise DriveAuthError("Google Drive error") from e


def drive_service_required(redirect_endpoint="batch_management"):
    """
    Decorator for routes that need Drive. The route receives `service` as a
    keyword argument. If Drive isn't available, the user is flashed a message
    and redirected, and the route body never runs.
    """
    def decorator(view):
        @wraps(view)
        def wrapper(*args, **kwargs):
            try:
                service = build_drive_service()
            except DriveAuthError as e:
                flash(str(e), "warning")
                return redirect(url_for(redirect_endpoint))
            return view(*args, service=service, **kwargs)
        return wrapper
    return decorator


# ---------------------------------------------------------------------------
# Usage examples
# ---------------------------------------------------------------------------
#
# A) Decorator (cleanest when many routes need Drive):
#
#   from services.drive_client import drive_service_required
#
#   @app.route("/create_folders", methods=["POST"])
#   @drive_service_required()
#   def create_folders(service):
#       ...  # use `service` directly
#
#
# B) Plain function (when you want custom handling):
#
#   from services.drive_client import build_drive_service, DriveAuthError
#
#   @app.route("/create_folders", methods=["POST"])
#   def create_folders():
#       try:
#           service = build_drive_service()
#       except DriveAuthError as e:
#           flash(str(e), "warning")
#           return redirect(url_for("batch_management"))
#       ...