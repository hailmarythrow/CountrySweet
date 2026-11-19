import shutil
from pathlib import Path
import tomllib
import unittest
from unittest.mock import patch
from uuid import uuid4

from scripts.prepare_streamlit_secrets import (
    EXPECTED_PROJECT_ID,
    SecretsPreparationError,
    build_secrets_toml,
    load_service_account,
    prepare,
    write_secure,
)


SYNTHETIC_PRIVATE_KEY = "-----BEGIN PRIVATE KEY-----\nsynthetic-test-key\n-----END PRIVATE KEY-----\n"


def synthetic_service_account():
    return {
        "type": "service_account",
        "project_id": EXPECTED_PROJECT_ID,
        "private_key_id": "synthetic-key-id",
        "private_key": SYNTHETIC_PRIVATE_KEY,
        "client_email": "synthetic-admin@bako-sweet.iam.gserviceaccount.com",
        "client_id": "synthetic-client-id",
        "auth_uri": "https://accounts.google.com/o/oauth2/auth",
        "token_uri": "https://oauth2.googleapis.com/token",
        "auth_provider_x509_cert_url": "https://www.googleapis.com/oauth2/v1/certs",
        "client_x509_cert_url": "https://example.test/cert",
    }


class PrepareStreamlitSecretsTests(unittest.TestCase):
    @staticmethod
    def _test_directory() -> Path:
        return Path.cwd().parent / f".bako-sweet-test-{uuid4().hex}"

    def test_generated_toml_round_trips_pem_newlines(self):
        content = build_secrets_toml(
            synthetic_service_account(),
            web_api_key="synthetic-api-key",
            web_app_id="synthetic-app-id",
        )
        parsed = tomllib.loads(content)
        self.assertEqual(parsed["FIREBASE_PROJECT_ID"], EXPECTED_PROJECT_ID)
        self.assertTrue(parsed["BAKO_FIREBASE_AUTH_REQUIRED"])
        self.assertEqual(parsed["firebase_admin"]["private_key"], SYNTHETIC_PRIVATE_KEY)

    def test_wrong_project_is_rejected(self):
        payload = synthetic_service_account()
        payload["project_id"] = "another-project"
        with self.assertRaises(SecretsPreparationError):
            build_secrets_toml(payload, web_api_key="api", web_app_id="app")

    def test_secure_output_is_outside_repository_and_overwrite_is_guarded(self):
        directory = Path.cwd() / f".bako-sweet-test-{uuid4().hex}"
        directory.mkdir(parents=True)
        try:
            output = directory / "secrets.toml"
            with patch("scripts.prepare_streamlit_secrets._ensure_outside_repository", return_value=output.resolve()):
                write_secure(output, "FIREBASE_PROJECT_ID = \"bako-sweet\"\n")
                with self.assertRaises(SecretsPreparationError):
                    write_secure(output, "FIREBASE_PROJECT_ID = \"bako-sweet\"\n")
                write_secure(output, "FIREBASE_PROJECT_ID = \"bako-sweet\"\n", force=True)
            self.assertEqual(output.read_text(encoding="utf-8"), 'FIREBASE_PROJECT_ID = "bako-sweet"\n')
        finally:
            shutil.rmtree(directory, ignore_errors=True)

    def test_repository_destination_is_rejected(self):
        from scripts.prepare_streamlit_secrets import _ensure_outside_repository

        with self.assertRaises(SecretsPreparationError):
            _ensure_outside_repository(Path.cwd() / "tests" / "secrets.toml")

    def test_prepare_reads_json_without_printing_or_uploading(self):
        root = Path.cwd() / f".bako-sweet-test-{uuid4().hex}"
        root.mkdir(parents=True)
        try:
            source = root / "service-account.json"
            import json

            source.write_text(json.dumps(synthetic_service_account()), encoding="utf-8")
            output = root / "generated" / "secrets.toml"
            with patch("scripts.prepare_streamlit_secrets._ensure_outside_repository", return_value=output.resolve()):
                prepared = prepare(
                    source,
                    output=output,
                    web_api_key="synthetic-api-key",
                    web_app_id="synthetic-app-id",
                )
            self.assertEqual(prepared, output.resolve())
            self.assertEqual(load_service_account(source)["project_id"], EXPECTED_PROJECT_ID)
            self.assertEqual(tomllib.loads(output.read_text(encoding="utf-8"))["firebase_admin"]["project_id"], EXPECTED_PROJECT_ID)
        finally:
            shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
