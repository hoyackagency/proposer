"""The Supabase Root 2021 CA ships in the image for sslmode=verify-full (staging plan 4); unused by default.

The suite runs from the checkout and inside the image (CI): the image has the installed copy and no Dockerfile."""
import hashlib
import ssl
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
INSTALLED = Path("/etc/ssl/northstar/supabase-root-2021.crt")
VENDORED = BACKEND / "certs" / "supabase-root-2021.crt"
SHA256 = "807025ad50d4ed219d2c9c7d299c004f824eb00cf7f65afef607d07b72e6cafa"


def test_the_vendored_supabase_ca_is_the_root_2021_certificate():
    pem = (VENDORED if VENDORED.is_file() else INSTALLED).read_text()
    assert hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem)).hexdigest() == SHA256


def test_the_image_carries_it():
    dockerfile = BACKEND / "Dockerfile"
    if dockerfile.is_file():
        assert str(INSTALLED) in dockerfile.read_text()
    else:  # inside the image
        assert INSTALLED.is_file()
