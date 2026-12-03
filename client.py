"""
Python client for File Vault. Copy this file next to your script (needs: pip install requests).

    from client import Vault

    vault = Vault("http://127.0.0.1:5000", "YOUR_API_KEY")

    # Files and folders (paths use "/", folders are created for you)
    vault.write_text("notes/todo.txt", "buy milk\n")            # create or overwrite
    vault.append_text("logs/run.log", "started\n")               # add to the end
    print(vault.read_text("notes/todo.txt"))
    vault.upload("backup.zip", "backups/2026/backup.zip")        # any file type
    vault.download("backups/2026/backup.zip", "copy.zip")
    print(vault.list("backups", recursive=True))
    vault.move("notes/todo.txt", "archive/todo.txt")
    vault.delete("archive/todo.txt")

    # Spreadsheets (.csv and .xlsx) as JSON
    book = vault.read_sheet("sales.xlsx")                        # {"version": 3, "sheets": [{"name", "rows"}]}
    book["sheets"][0]["rows"].append(["2026-12-03", 42])
    vault.write_sheet("sales.xlsx", book["sheets"], version=book["version"])   # fails if someone changed it meanwhile

    # Safe read-modify-write that retries if another script wrote at the same time
    vault.update_text("counter.txt", lambda text: str(int(text or "0") + 1))
"""
import requests
from urllib.parse import quote


class VaultError(RuntimeError):
    def __init__(self, status, message, data=None):
        super().__init__(f"{status}: {message}")
        self.status, self.data = status, data or {}


class Vault:
    def __init__(self, base_url, api_key, timeout=60):
        self.base = base_url.rstrip("/")
        self.timeout = timeout
        self.s = requests.Session()
        self.s.headers["X-API-Key"] = api_key

    # ---- internals
    def _url(self, kind, path):
        return f"{self.base}/api/{kind}/{quote(path.strip('/'), safe='/')}"

    def _check(self, r):
        if not r.ok:
            try:
                data = r.json()
            except ValueError:
                data = {}
            raise VaultError(r.status_code, data.get("error", r.text[:300]), data)
        return r

    @staticmethod
    def _cond(version, create_only):
        h = {}
        if version is not None:
            h["If-Match"] = str(version)
        if create_only:
            h["If-None-Match"] = "*"
        return h

    # ---- account
    def me(self):
        return self._check(self.s.get(f"{self.base}/api/me", timeout=self.timeout)).json()

    # ---- listing
    def list(self, path="", recursive=False):
        r = self.s.get(f"{self.base}/api/list", params={"path": path, "recursive": int(recursive)}, timeout=self.timeout)
        return self._check(r).json()["items"]

    def stat(self, path):
        r = self.s.get(f"{self.base}/api/stat", params={"path": path}, timeout=self.timeout)
        return self._check(r).json()

    def exists(self, path):
        try:
            self.stat(path)
            return True
        except VaultError as e:
            if e.status == 404:
                return False
            raise

    # ---- read / write bytes
    def read_bytes(self, path):
        return self._check(self.s.get(self._url("files", path), timeout=self.timeout)).content

    def read_with_version(self, path):
        r = self._check(self.s.get(self._url("files", path), timeout=self.timeout))
        return r.content, r.headers.get("ETag", "").strip('"')

    def write_bytes(self, path, data, version=None, create_only=False):
        """Create or overwrite. version=... makes it fail (412) if the file changed. Returns file info."""
        r = self.s.put(self._url("files", path), data=data, headers=self._cond(version, create_only),
                       timeout=max(self.timeout, 600))
        return self._check(r).json()

    def append_bytes(self, path, data):
        r = self.s.post(self._url("files", path), data=data, timeout=max(self.timeout, 600))
        return self._check(r).json()

    # ---- text helpers
    def read_text(self, path, encoding="utf-8"):
        return self.read_bytes(path).decode(encoding)

    def write_text(self, path, text, encoding="utf-8", **kw):
        return self.write_bytes(path, text.encode(encoding), **kw)

    def append_text(self, path, text, encoding="utf-8"):
        return self.append_bytes(path, text.encode(encoding))

    def update_text(self, path, fn, retries=10, encoding="utf-8"):
        """Read, change with fn(old_text) -> new_text, write back. Retries if another writer got there first."""
        for _ in range(retries):
            try:
                data, version = self.read_with_version(path)
                old = data.decode(encoding)
            except VaultError as e:
                if e.status != 404:
                    raise
                old, version = "", None
            try:
                if version is None:
                    return self.write_text(path, fn(old), create_only=True)
                return self.write_text(path, fn(old), version=version)
            except VaultError as e:
                if e.status != 412:
                    raise
        raise VaultError(409, "Gave up after repeated conflicts.")

    # ---- files on disk
    def upload(self, local_path, remote_path=None, **kw):
        remote_path = remote_path or local_path.replace("\\", "/").split("/")[-1]
        with open(local_path, "rb") as fh:
            return self.write_bytes(remote_path, fh, **kw)

    def download(self, remote_path, local_path):
        with self.s.get(self._url("files", remote_path), stream=True, timeout=max(self.timeout, 600)) as r:
            self._check(r)
            with open(local_path, "wb") as out:
                for chunk in r.iter_content(1 << 20):
                    out.write(chunk)
        return local_path

    # ---- folders
    def mkdir(self, path):
        return self._check(self.s.post(self._url("folders", path), timeout=self.timeout)).json()

    def rmdir(self, path, recursive=False):
        r = self.s.delete(self._url("folders", path), params={"recursive": int(recursive)}, timeout=self.timeout)
        return self._check(r).json()

    def delete(self, path):
        return self._check(self.s.delete(self._url("files", path), timeout=self.timeout)).json()

    def move(self, src, dst, overwrite=False):
        r = self.s.post(f"{self.base}/api/move", json={"from": src, "to": dst, "overwrite": overwrite}, timeout=self.timeout)
        return self._check(r).json()

    # ---- spreadsheets
    def read_sheet(self, path):
        """Returns {"type": "xlsx"|"csv", "version": n, "sheets": [{"name": ..., "rows": [[...], ...]}]}."""
        return self._check(self.s.get(self._url("sheet", path), timeout=max(self.timeout, 120))).json()

    def write_sheet(self, path, sheets, version=None, create_only=False):
        """Write a whole .csv/.xlsx. For .csv pass one sheet. Strings starting with '=' are Excel formulas."""
        r = self.s.put(self._url("sheet", path), json={"sheets": sheets}, headers=self._cond(version, create_only),
                       timeout=max(self.timeout, 120))
        return self._check(r).json()

    def write_rows(self, path, rows, **kw):
        """Shortcut for a single-sheet file."""
        return self.write_sheet(path, [{"name": "Sheet1", "rows": rows}], **kw)
