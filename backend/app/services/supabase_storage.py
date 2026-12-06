"""Supabase Storage over its REST API with the project's secret key (staging plan 4).

The staging deployment holds no S3 key pair for Supabase Storage: services authenticate with the project's secret key
(Infisical /apps/proposer/). This client offers the boto3 calls app/services/file_store.py makes, so the module
above it is the same for both backends. Its errors carry a boto-style ``response`` so file_store._missing reads a
missing object the same way.

The key travels on the ``apikey`` header only (Supabase: the sb_secret_ keys are not JWTs and do not go on
Authorization); a legacy service_role JWT also goes on Authorization, as the Supabase clients send it.
"""

import mimetypes
from urllib.parse import quote

import httpx

PAGE = 1000


class SupabaseStorageError(RuntimeError):
    def __init__(self, message: str, code: str) -> None:
        super().__init__(message)
        self.response = {"Error": {"Code": code, "Message": message}}


def _path(key: str) -> str:
    return quote(key, safe="/")


class SupabaseStorage:
    def __init__(self, url: str, secret_key: str, *, transport: httpx.BaseTransport | None = None) -> None:
        headers = {"apikey": secret_key}
        if secret_key.startswith("eyJ"):
            headers["Authorization"] = f"Bearer {secret_key}"
        self._http = httpx.Client(base_url=url.rstrip("/") + "/storage/v1", headers=headers, transport=transport,
                                  timeout=httpx.Timeout(60.0, connect=10.0))

    @staticmethod
    def _fail(response: httpx.Response, what: str, *, head: bool = False) -> None:
        if response.is_success:
            return
        code = str(response.status_code)
        if not head:
            try:
                body = response.json()
            except ValueError:
                body = None
            if isinstance(body, dict):
                inner = str(body.get("statusCode") or "")
                if inner == "404" or str(body.get("error", "")).lower() in {"not_found", "not found"}:
                    code = "404"
        elif response.status_code == 400:  # a HEAD of an absent object answers 400 with no body to read
            code = "404"
        raise SupabaseStorageError(f"Supabase Storage refused {what} (HTTP {response.status_code})", code)

    def head_bucket(self, Bucket):  # noqa: N803 (boto3's names)
        self._fail(self._http.get(f"/bucket/{quote(Bucket, safe='')}"), f"bucket {Bucket}")

    def upload_file(self, filename, bucket, key):
        content_type = mimetypes.guess_type(key)[0] or "application/octet-stream"
        with open(filename, "rb") as file:
            response = self._http.post(f"/object/{quote(bucket, safe='')}/{_path(key)}", content=file.read(),
                                       headers={"x-upsert": "true", "Content-Type": content_type})
        self._fail(response, f"upload of {key}")

    def download_file(self, bucket, key, filename):
        with self._http.stream("GET", f"/object/authenticated/{quote(bucket, safe='')}/{_path(key)}") as response:
            if not response.is_success:
                response.read()
                self._fail(response, f"download of {key}")
            with open(filename, "wb") as file:
                for chunk in response.iter_bytes():
                    file.write(chunk)

    def head_object(self, Bucket, Key):  # noqa: N803
        response = self._http.head(f"/object/authenticated/{quote(Bucket, safe='')}/{_path(Key)}")
        self._fail(response, f"lookup of {Key}", head=True)

    def delete_object(self, Bucket, Key):  # noqa: N803
        response = self._http.delete(f"/object/{quote(Bucket, safe='')}/{_path(Key)}")
        if response.status_code != 404:
            self._fail(response, f"delete of {Key}")

    def _folder(self, bucket: str, folder: str) -> list[tuple[str, int]]:
        found, offset = [], 0
        while True:
            response = self._http.post(f"/object/list/{quote(bucket, safe='')}",
                                       json={"prefix": folder, "limit": PAGE, "offset": offset,
                                             "sortBy": {"column": "name", "order": "asc"}})
            self._fail(response, f"listing of {folder or '/'}")
            items = response.json()
            for item in items:
                key = f"{folder}/{item['name']}" if folder else item["name"]
                if item.get("id") is None:  # a folder
                    found += self._folder(bucket, key)
                else:
                    found.append((key, int((item.get("metadata") or {}).get("size", -1))))
            if len(items) < PAGE:
                return found
            offset += PAGE

    def list_objects_v2(self, Bucket, Prefix, **_):  # noqa: N803
        """Every object under Prefix in one page (Supabase lists one folder level a call; this walks the folders)."""
        folder = Prefix.rsplit("/", 1)[0] if "/" in Prefix else ""
        objects = [(key, size) for key, size in self._folder(Bucket, folder) if key.startswith(Prefix)]
        return {"Contents": [{"Key": key, "Size": size} for key, size in objects]}
