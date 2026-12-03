"""Deploy this static site to cPanel using its API token."""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
DEPLOY_FILES = [ROOT / "index.html", *sorted((ROOT / "assets").rglob("*"))]
DEPLOY_FILES = [path for path in DEPLOY_FILES if path.is_file()]
DEPLOY_DIRS = sorted(
    {path.parent.relative_to(ROOT).as_posix() for path in DEPLOY_FILES if path.parent != ROOT}
)


def require_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(f"Missing required GitHub Actions secret: {name}")
    return value


def request_json(url: str, username: str, token: str, data: bytes | None = None,
                 content_type: str | None = None) -> dict:
    request = urllib.request.Request(url, data=data, method="POST" if data else "GET")
    request.add_header("Authorization", f"cpanel {username}:{token}")
    if content_type:
        request.add_header("Content-Type", content_type)
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        detail = error.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"cPanel API returned HTTP {error.code}: {detail}") from error
    except urllib.error.URLError as error:
        raise RuntimeError(f"Could not reach cPanel API: {error.reason}") from error
    return payload


def uapi_succeeded(result: dict) -> bool:
    if "status" in result:
        return result.get("status") == 1
    return result.get("result", {}).get("status") == 1


def uapi_errors(result: dict) -> str:
    errors = result.get("errors")
    if errors is None:
        errors = result.get("result", {}).get("errors")
    return "; ".join(str(error) for error in (errors or []))


def file_action(host: str, username: str, token: str,
                function: str, **parameters: str) -> dict:
    query = urllib.parse.urlencode(parameters)
    return request_json(
        f"https://{host}:2083/execute/Fileman/{function}?{query}",
        username,
        token,
    )


def ensure_directory(host: str, username: str, token: str,
                     docroot: str, relative: str) -> None:
    parts = relative.split("/")
    parent = docroot
    for name in parts:
        query = urllib.parse.urlencode(
            {
                "cpanel_jsonapi_user": username,
                "cpanel_jsonapi_apiversion": "2",
                "cpanel_jsonapi_module": "Fileman",
                "cpanel_jsonapi_func": "mkdir",
                "path": parent,
                "name": name,
                "permissions": "0755",
            }
        )
        result = request_json(f"https://{host}:2083/json-api/cpanel?{query}", username, token)
        cpanel_result = result.get("cpanelresult", {})
        data = cpanel_result.get("data", [])
        succeeded = str(cpanel_result.get("event", {}).get("result")) == "1"
        if not succeeded:
            details = " ".join(str(item.get("reason", "")) for item in data).lower()
            if "exist" not in details:
                raise RuntimeError(f"Could not create cPanel directory {parent}/{name}: {details or result}")
        parent = f"{parent.rstrip('/')}/{name}"


def upload_file(host: str, username: str, token: str, destination: str, path: Path) -> None:
    boundary = f"----codex-{uuid.uuid4().hex}"
    deployment_id = uuid.uuid4().hex
    filename = f".{path.name}.deploy-{deployment_id}"
    temporary_path = f"{destination.rstrip('/')}/{filename}"
    target_path = f"{destination.rstrip('/')}/{path.name}"
    backup_path = f"{destination.rstrip('/')}/.{path.name}.backup-{deployment_id}"
    body = bytearray()

    def field(name: str, value: str) -> None:
        body.extend(f"--{boundary}\r\n".encode())
        body.extend(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode())
        body.extend(value.encode())
        body.extend(b"\r\n")

    field("dir", destination)
    body.extend(f"--{boundary}\r\n".encode())
    body.extend(
        f'Content-Disposition: form-data; name="file-1"; filename="{filename}"\r\n'.encode()
    )
    body.extend(b"Content-Type: application/octet-stream\r\n\r\n")
    body.extend(path.read_bytes())
    body.extend(f"\r\n--{boundary}--\r\n".encode())

    result = request_json(
        f"https://{host}:2083/execute/Fileman/upload_files",
        username,
        token,
        bytes(body),
        f"multipart/form-data; boundary={boundary}",
    )
    if result.get("status") != 1:
        raise RuntimeError(
            f"Could not upload {path.relative_to(ROOT)}: {uapi_errors(result) or result}"
        )

    # cPanel refuses to upload over an existing filename. First try to rename
    # the uploaded temporary file directly. If the target exists, move the old
    # file aside, swap in the new one, then remove the backup.
    rename_result = file_action(
        host, username, token, "rename_file",
        source=temporary_path,
        destination=target_path,
    )
    if uapi_succeeded(rename_result):
        return

    backup_result = file_action(
        host, username, token, "rename_file",
        source=target_path,
        destination=backup_path,
    )
    if not uapi_succeeded(backup_result):
        file_action(host, username, token, "delete_file", path=temporary_path)
        raise RuntimeError(
            f"Could not replace {path.relative_to(ROOT)}: "
            f"{uapi_errors(rename_result) or rename_result}"
        )

    swap_result = file_action(
        host, username, token, "rename_file",
        source=temporary_path,
        destination=target_path,
    )
    if not uapi_succeeded(swap_result):
        file_action(
            host, username, token, "rename_file",
            source=backup_path,
            destination=target_path,
        )
        raise RuntimeError(
            f"Could not activate {path.relative_to(ROOT)}: "
            f"{uapi_errors(swap_result) or swap_result}"
        )

    cleanup_result = file_action(
        host, username, token, "delete_file", path=backup_path
    )
    if not uapi_succeeded(cleanup_result):
        print(
            f"Warning: deployed {path.relative_to(ROOT)}, but could not remove "
            f"its temporary backup.",
            file=sys.stderr,
        )


def main() -> None:
    host = require_env("CPANEL_HOST").removeprefix("https://").removesuffix("/")
    username = require_env("CPANEL_USERNAME")
    token = require_env("CPANEL_API_TOKEN")
    docroot_relative = require_env("CPANEL_DOCUMENT_ROOT").strip("/")

    # The chosen project path may not exist on a fresh cPanel account.
    ensure_directory(host, username, token, f"/home/{username}", docroot_relative)
    docroot = f"/home/{username}/{docroot_relative}"

    for directory in DEPLOY_DIRS:
        ensure_directory(host, username, token, docroot, directory)

    for path in DEPLOY_FILES:
        relative_parent = path.parent.relative_to(ROOT).as_posix()
        destination = docroot if relative_parent == "." else f"{docroot}/{relative_parent}"
        upload_file(host, username, token, destination, path)
        print(f"Uploaded {path.relative_to(ROOT)}")

    print(f"Deployment complete: {len(DEPLOY_FILES)} files uploaded.")


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print(f"Deployment failed: {error}", file=sys.stderr)
        sys.exit(1)
