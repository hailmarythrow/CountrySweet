"""Prepare a local Streamlit Secrets TOML file from a Firebase service account.

This helper is intentionally local-only. It reads a service-account JSON file,
validates that it belongs to ``bako-sweet``, and writes a Secrets-compatible
TOML file outside the repository. It never prints credential contents and does
not upload or transmit anything.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
from typing import Any, Mapping
import tomllib


EXPECTED_PROJECT_ID = "bako-sweet"
DEFAULT_AUTH_DOMAIN = "bako-sweet.firebaseapp.com"
DEFAULT_NAMESPACE = "bako_sweet_dev"
DEFAULT_OUTPUT = Path.home() / ".bako-sweet" / "streamlit-secrets.toml"
REQUIRED_SERVICE_ACCOUNT_FIELDS = {
    "type",
    "project_id",
    "private_key",
    "client_email",
    "token_uri",
}


class SecretsPreparationError(ValueError):
    """Raised when a credential or generated Secrets file is unsafe to use."""


def _restrict_permissions(path: Path, mode: int) -> None:
    """Apply owner-only POSIX permissions; retain inherited ACLs on Windows."""
    if os.name != "nt":
        try:
            os.chmod(path, mode)
        except OSError:
            pass


def _nonempty(value: Any, *, label: str) -> str:
    text = str(value or "").strip()
    if not text:
        raise SecretsPreparationError(f"{label} is missing.")
    return text


def load_service_account(path: Path) -> dict[str, Any]:
    """Read and validate a service-account JSON file without displaying it."""
    source = Path(path).expanduser().resolve()
    if not source.is_file():
        raise SecretsPreparationError(f"Service-account file was not found: {source}")
    try:
        with source.open("r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SecretsPreparationError("The service-account file is not valid JSON.") from exc
    if not isinstance(payload, dict):
        raise SecretsPreparationError("The service-account JSON must contain an object.")
    if str(payload.get("type", "")).strip() != "service_account":
        raise SecretsPreparationError("The JSON file is not a service-account credential.")
    missing = sorted(field for field in REQUIRED_SERVICE_ACCOUNT_FIELDS if not str(payload.get(field, "")).strip())
    if missing:
        raise SecretsPreparationError("The service-account JSON is missing required fields.")
    if str(payload.get("project_id", "")).strip() != EXPECTED_PROJECT_ID:
        raise SecretsPreparationError("The service-account project does not match bako-sweet.")
    private_key = str(payload.get("private_key", ""))
    if "BEGIN PRIVATE KEY" not in private_key or "END PRIVATE KEY" not in private_key:
        raise SecretsPreparationError("The service-account private key is not a valid PEM value.")
    return dict(payload)


def _toml_string(value: str) -> str:
    """Encode a string as a TOML basic string, including PEM newlines."""
    # JSON string escaping is compatible with TOML basic-string escapes for
    # the characters present in Google credentials, including newline escapes.
    return json.dumps(str(value), ensure_ascii=True)


def _toml_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    return _toml_string(str(value))


def _setting(value: str | None, env_name: str, *, default: str | None = None, required: bool = False) -> str:
    selected = value if value is not None and str(value).strip() else os.getenv(env_name)
    if selected is None or not str(selected).strip():
        if default is not None:
            selected = default
        elif required:
            raise SecretsPreparationError(f"Provide {env_name} or its command-line option.")
        else:
            selected = ""
    return str(selected).strip()


def build_secrets_toml(
    service_account: Mapping[str, Any],
    *,
    web_api_key: str,
    web_app_id: str,
    auth_domain: str = DEFAULT_AUTH_DOMAIN,
    namespace: str = DEFAULT_NAMESPACE,
) -> str:
    """Build and parse-check the complete Streamlit Secrets document."""
    if str(service_account.get("type", "")).strip() != "service_account":
        raise SecretsPreparationError("The JSON file is not a service-account credential.")
    missing = sorted(field for field in REQUIRED_SERVICE_ACCOUNT_FIELDS if not str(service_account.get(field, "")).strip())
    if missing:
        raise SecretsPreparationError("The service-account JSON is missing required fields.")
    if str(service_account.get("project_id", "")).strip() != EXPECTED_PROJECT_ID:
        raise SecretsPreparationError("The service-account project does not match bako-sweet.")
    private_key = str(service_account.get("private_key", ""))
    if "BEGIN PRIVATE KEY" not in private_key or "END PRIVATE KEY" not in private_key:
        raise SecretsPreparationError("The service-account private key is not a valid PEM value.")
    if not str(web_api_key).strip() or not str(web_app_id).strip():
        raise SecretsPreparationError("Firebase Web API key and Web App ID are required.")
    if not str(namespace).strip():
        raise SecretsPreparationError("The snapshot namespace cannot be empty.")

    lines = [
        "# Generated locally for Streamlit Cloud. Never commit this file.",
        "BAKO_FIREBASE_AUTH_ENABLED = true",
        "BAKO_FIREBASE_AUTH_REQUIRED = true",
        f"BAKO_FIREBASE_WEB_API_KEY = {_toml_string(web_api_key)}",
        f"BAKO_FIREBASE_AUTH_DOMAIN = {_toml_string(auth_domain)}",
        f"BAKO_FIREBASE_WEB_APP_ID = {_toml_string(web_app_id)}",
        "BAKO_FIREBASE_REQUIRE_EMAIL_VERIFICATION = true",
        f"FIREBASE_PROJECT_ID = {_toml_string(EXPECTED_PROJECT_ID)}",
        'FIRESTORE_DATABASE_ID = "(default)"',
        "BAKO_DEV_FIRESTORE_SNAPSHOTS = true",
        f"BAKO_DEV_FIRESTORE_SNAPSHOT_NAMESPACE = {_toml_string(namespace)}",
        "",
        "[firebase_admin]",
    ]
    # Preserve the complete Google credential object, including any newer
    # fields such as universe_domain, while keeping a stable readable order.
    preferred_order = [
        "type",
        "project_id",
        "private_key_id",
        "private_key",
        "client_email",
        "client_id",
        "auth_uri",
        "token_uri",
        "auth_provider_x509_cert_url",
        "client_x509_cert_url",
        "universe_domain",
    ]
    ordered_keys = [key for key in preferred_order if key in service_account]
    ordered_keys.extend(key for key in service_account if key not in ordered_keys)
    for key in ordered_keys:
        lines.append(f"{key} = {_toml_value(service_account[key])}")
    output = "\n".join(lines) + "\n"

    try:
        parsed = tomllib.loads(output)
    except tomllib.TOMLDecodeError as exc:
        raise SecretsPreparationError("The generated Streamlit TOML failed validation.") from exc
    parsed_admin = parsed.get("firebase_admin")
    if not isinstance(parsed_admin, dict) or parsed_admin.get("project_id") != EXPECTED_PROJECT_ID:
        raise SecretsPreparationError("The generated TOML did not preserve the Firebase project ID.")
    if parsed_admin.get("private_key") != str(service_account.get("private_key")):
        raise SecretsPreparationError("The generated TOML did not preserve the private-key formatting.")
    return output


def _ensure_outside_repository(path: Path) -> Path:
    output = Path(path).expanduser().resolve()
    repository = Path(__file__).resolve().parents[1]
    if output == repository or repository in output.parents:
        raise SecretsPreparationError("Refusing to write credentials inside the Git repository.")
    return output


def write_secure(path: Path, content: str, *, force: bool = False) -> Path:
    """Write the generated TOML with owner-only permissions where supported."""
    output = _ensure_outside_repository(path)
    output.parent.mkdir(parents=True, exist_ok=True)
    _restrict_permissions(output.parent, stat.S_IRWXU)
    if output.exists() and not force:
        raise SecretsPreparationError(
            f"Output already exists: {output}. Re-run with --force only after reviewing the destination."
        )
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=output.parent,
            prefix=f".{output.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            temporary = Path(handle.name)
            handle.write(content)
        _restrict_permissions(temporary, stat.S_IRUSR | stat.S_IWUSR)
        if output.exists() and not force:
            raise SecretsPreparationError(
                f"Output already exists: {output}. Re-run with --force only after reviewing the destination."
            )
        os.replace(temporary, output)
        _restrict_permissions(output, stat.S_IRUSR | stat.S_IWUSR)
    except SecretsPreparationError:
        if "temporary" in locals():
            temporary.unlink(missing_ok=True)
        raise
    except OSError as exc:
        if "temporary" in locals():
            temporary.unlink(missing_ok=True)
        raise SecretsPreparationError("Could not write the local Secrets file securely.") from exc
    return output


def prepare(
    service_account_path: Path,
    *,
    output: Path = DEFAULT_OUTPUT,
    web_api_key: str | None = None,
    web_app_id: str | None = None,
    auth_domain: str | None = None,
    namespace: str = DEFAULT_NAMESPACE,
    force: bool = False,
) -> Path:
    service_account = load_service_account(service_account_path)
    resolved_api_key = _setting(web_api_key, "BAKO_FIREBASE_WEB_API_KEY", required=True)
    resolved_app_id = _setting(web_app_id, "BAKO_FIREBASE_WEB_APP_ID", required=True)
    resolved_domain = _setting(auth_domain, "BAKO_FIREBASE_AUTH_DOMAIN", default=DEFAULT_AUTH_DOMAIN)
    content = build_secrets_toml(
        service_account,
        web_api_key=resolved_api_key,
        web_app_id=resolved_app_id,
        auth_domain=resolved_domain,
        namespace=namespace,
    )
    return write_secure(output, content, force=force)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Convert a bako-sweet service-account JSON file into local Streamlit Secrets TOML."
    )
    parser.add_argument("service_account_json", type=Path, help="Path to the replacement Google service-account JSON file")
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT, help=f"Output path (default: {DEFAULT_OUTPUT})")
    parser.add_argument("--web-api-key", help="Firebase Web API key; may also be supplied via BAKO_FIREBASE_WEB_API_KEY")
    parser.add_argument("--web-app-id", help="Firebase Web App ID; may also be supplied via BAKO_FIREBASE_WEB_APP_ID")
    parser.add_argument("--auth-domain", help=f"Firebase auth domain (default: {DEFAULT_AUTH_DOMAIN})")
    parser.add_argument("--namespace", default=DEFAULT_NAMESPACE, help=f"Development snapshot namespace (default: {DEFAULT_NAMESPACE})")
    parser.add_argument("--force", action="store_true", help="Explicitly allow replacing an existing output file")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        output = prepare(
            args.service_account_json,
            output=args.output,
            web_api_key=args.web_api_key,
            web_app_id=args.web_app_id,
            auth_domain=args.auth_domain,
            namespace=args.namespace,
            force=args.force,
        )
    except SecretsPreparationError as exc:
        print(f"Not prepared: {exc}", file=sys.stderr)
        return 2
    print(f"Prepared Streamlit Secrets TOML for project {EXPECTED_PROJECT_ID}.")
    print(f"Saved outside the repository at: {output}")
    print("Copy its contents into Streamlit Cloud Secrets manually; no upload was performed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
