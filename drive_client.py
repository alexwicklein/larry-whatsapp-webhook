import base64
import json
import os
from io import BytesIO

from google.oauth2.service_account import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseUpload

_SCOPES = ["https://www.googleapis.com/auth/drive.file"]


def _service():
    raw = os.environ["GOOGLE_SERVICE_ACCOUNT_JSON"]
    info = json.loads(base64.b64decode(raw))
    creds = Credentials.from_service_account_info(info, scopes=_SCOPES)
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
