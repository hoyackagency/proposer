"""The Supabase Root 2021 CA ships in the image for sslmode=verify-full (staging plan 4); unused by default."""
import hashlib
import ssl
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
SHA256 = "807025ad50d4ed219d2c9c7d299c004f824eb00cf7f65afef607d07b72e6cafa"


def test_the_vendored_supabase_ca_is_the_root_2021_certificate():
    pem = (BACKEND / "certs" / "supabase-root-2021.crt").read_text()
    assert hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem)).hexdigest() == SHA256


def test_the_image_carries_it():
    assert "/etc/ssl/northstar/supabase-root-2021.crt" in (BACKEND / "Dockerfile").read_text()
