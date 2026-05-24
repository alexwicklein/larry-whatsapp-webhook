import os
from io import BytesIO

from google.oauth2.credentials import Credentials
from google.auth.transport.requests import Request
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseUpload

_SCOPES = ["https://www.googleapis.com/auth/drive.file"]


def _service():
    creds = Credentials(
        token=None,
        refresh_token=os.environ["GOOGLE_OAUTH_REFRESH_TOKEN"],
        token_uri="https://oauth2.googleapis.com/token",
        client_id=os.environ["GOOGLE_OAUTH_CLIENT_ID"],
        client_secret=os.environ["GOOGLE_OAUTH_CLIENT_SECRET"],
        scopes=_SCOPES,
    )
    creds.refresh(Request())
    return build("drive", "v3", credentials=creds, cache_discovery=False)


def write_file(filename: str, content: str, folder_id: str) -> str:
    """Upload content as a markdown file to the given Drive folder. Returns the file ID."""
    media = MediaIoBaseUpload(
        BytesIO(content.encode("utf-8")),
        mimetype="text/markdown",
        resumable=False,
    )
    metadata = {"name": filename, "parents": [folder_id]}
    file = _service().files().create(
        body=metadata,
        media_body=media,
        fields="id",
    ).execute()
    return file["id"]


def write_binary_file(filename: str, content: bytes, mimetype: str, folder_id: str) -> str:
    """Upload binary content (image, PDF, etc.) to the given Drive folder. Returns the file ID."""
    media = MediaIoBaseUpload(
        BytesIO(content),
        mimetype=mimetype,
        resumable=False,
    )
    metadata = {"name": filename, "parents": [folder_id]}
    file = _service().files().create(
        body=metadata,
        media_body=media,
        fields="id",
    ).execute()
    return file["id"]
