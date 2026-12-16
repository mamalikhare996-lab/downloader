"""Minimal Telegram Bot API client.

Talks to a local Bot API server when API_ROOT is set (so we can upload files up
to 2000 MB and skip the 50 MB cloud limit), otherwise to api.telegram.org.
"""
import json
import mimetypes
import os
import time

import requests

TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
API_ROOT = (os.environ.get("API_ROOT") or "").rstrip("/")


def _base():
    if API_ROOT:
        return f"{API_ROOT}/bot{TOKEN}"
    return f"https://api.telegram.org/bot{TOKEN}"


class TgError(Exception):
    def __init__(self, message, code=None, retry_after=None):
        super().__init__(message)
        self.code = code
        self.retry_after = retry_after


class Tg:
    def __init__(self, token=None):
        self.token = token or TOKEN
        self.session = requests.Session()

    def _url(self, method):
        if API_ROOT:
            return f"{API_ROOT}/bot{self.token}/{method}"
        return f"https://api.telegram.org/bot{self.token}/{method}"

    @staticmethod
    def _prep(params):
        """Telegram wants reply_markup / *_types as JSON strings, not Python dicts."""
        out = {}
        for k, v in params.items():
            if v is None:
                continue
            if isinstance(v, (dict, list)):
                v = json.dumps(v, ensure_ascii=False)
            elif isinstance(v, bool):
                v = "true" if v else "false"
            out[k] = v
        return out

    def call(self, method, **params):
        params = self._prep(params)
        for attempt in range(3):
            try:
                r = self.session.post(self._url(method), data=params, timeout=70)
            except requests.RequestException as exc:
                if attempt == 2:
                    raise TgError(f"network: {exc}")
                time.sleep(1.5 * (attempt + 1))
                continue
            try:
                data = r.json()
            except ValueError:
                raise TgError(f"bad response ({r.status_code})")
            if data.get("ok"):
                return data.get("result")
            desc = data.get("description") or "error"
            code = data.get("error_code")
            retry = (data.get("parameters") or {}).get("retry_after")
            if code == 429 and retry and attempt < 2:
                time.sleep(min(int(retry), 20))
                continue
            raise TgError(desc, code=code, retry_after=retry)
        raise TgError("request failed")

    def upload(self, method, files=None, **params):
        """Send a file. files maps field -> (filename, bytes|path); paths stream."""
        params = self._prep(params)
        payload = {}
        handles = []
        try:
            for field, (name, src) in (files or {}).items():
                mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
                if isinstance(src, (bytes, bytearray)):
                    payload[field] = (name, bytes(src), mime)
                else:
                    fh = open(src, "rb")
                    handles.append(fh)
                    payload[field] = (name, fh, mime)
            r = self.session.post(self._url(method), data=params, files=payload, timeout=7200)
            try:
                data = r.json()
            except ValueError:
                raise TgError(f"bad response ({r.status_code})")
            if not data.get("ok"):
                raise TgError(data.get("description") or "upload failed", code=data.get("error_code"))
            return data.get("result")
        except requests.RequestException as exc:
            raise TgError(f"network: {exc}")
        finally:
            for h in handles:
                try:
                    h.close()
                except Exception:
                    pass
            try:
                r.close()
            except Exception:
                pass

    def get_file(self, file_id):
        return self.call("getFile", file_id=file_id)

    def download(self, file_path):
        if API_ROOT:
            root = API_ROOT
        else:
            root = "https://api.telegram.org"
        url = f"{root}/file/bot{self.token}/{file_path}"
        r = self.session.get(url, timeout=300)
        r.raise_for_status()
        return r.content
