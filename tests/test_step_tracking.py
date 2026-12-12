import base64
import json
import subprocess
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import step_tracking as steps


def b64decode(value):
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


class LatestStepsTests(unittest.TestCase):
    def test_uses_latest_week_by_date_not_row_order(self):
        rows = [
            ["PostedDate", "WeekStart", "AvgSteps"],
            [46368.7, 46363, 7309.5],
            [46361.2, 46356, "5,818"],
            [None, "", ""],
        ]
        self.assertEqual(steps.latest_steps(rows), (date(2026, 12, 7), 7310))

    def test_accepts_text_dates(self):
        rows = [["WeekStart", "AvgSteps"], ["30/11/2026", 5818], ["2026-12-07", 7310]]
        self.assertEqual(steps.latest_steps(rows), (date(2026, 12, 7), 7310))

    def test_missing_columns_or_rows_are_errors(self):
        with self.assertRaisesRegex(RuntimeError, "Expected WeekStart and AvgSteps"):
            steps.latest_steps([["Week", "Steps"], [46363, 7000]])
        with self.assertRaisesRegex(RuntimeError, "no completed rows"):
            steps.latest_steps([["WeekStart", "AvgSteps"], [46363, ""]])


class AssertionTests(unittest.TestCase):
    def test_assertion_is_signed_with_the_service_account_key(self):
        with tempfile.TemporaryDirectory() as directory:
            key, public = Path(directory, "key.pem"), Path(directory, "public.pem")
            subprocess.run(["openssl", "genrsa", "-out", key, "2048"], check=True, capture_output=True)
            subprocess.run(["openssl", "rsa", "-in", key, "-pubout", "-out", public], check=True, capture_output=True)
            account = {"client_email": "steps@example.iam.gserviceaccount.com", "private_key": key.read_text()}

            assertion = steps.build_assertion(account, 1000)
            header, claims, signature = assertion.split(".")
            Path(directory, "data").write_text(f"{header}.{claims}")
            Path(directory, "sig").write_bytes(b64decode(signature))
            verify = subprocess.run(
                ["openssl", "dgst", "-sha256", "-verify", public, "-signature", Path(directory, "sig"),
                 Path(directory, "data")],
                capture_output=True,
            )

        self.assertEqual(verify.returncode, 0)
        self.assertEqual(json.loads(b64decode(claims)), {
            "iss": "steps@example.iam.gserviceaccount.com",
            "scope": steps.SCOPES,
            "aud": "https://oauth2.googleapis.com/token",
            "iat": 1000,
            "exp": 4600,
        })


if __name__ == "__main__":
    unittest.main()
