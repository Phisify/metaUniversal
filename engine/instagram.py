"""Instagram API with Instagram Login: carousel publishing and token refresh."""
import json
import logging
import time

import requests

from .config import settings
from .db import DB

log = logging.getLogger(__name__)
BASE = f"https://graph.instagram.com/{settings.ig_api_version}"
TOKEN_KEY = "ig_access_token"


class IGError(RuntimeError):
    pass


class Instagram:
    def __init__(self, db: DB):
        self.db = db
        self.uid = settings.ig_user_id

    @property
    def token(self) -> str:
        return self.db.get_setting(TOKEN_KEY) or settings.ig_access_token

    def _call(self, method: str, path: str, **params) -> dict:
        params["access_token"] = self.token
        r = requests.request(method, f"{BASE}/{path}", params=params, timeout=60)
        try:
            data = r.json()
        except ValueError:
            raise IGError(f"{r.status_code} {r.text[:300]}")
        if r.status_code >= 400 or "error" in data:
            raise IGError(str(data.get("error", data)))
        return data

    def quota_left(self) -> int:
        data = self._call("GET", f"{self.uid}/content_publishing_limit", fields="quota_usage,config")
        row = (data.get("data") or [{}])[0]
        total = row.get("config", {}).get("quota_total", 50)
        return total - row.get("quota_usage", 0)

    def _wait_ready(self, container_id: str, timeout_s: int = 120) -> None:
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            status = self._call("GET", container_id, fields="status_code").get("status_code")
            if status == "FINISHED":
                return
            if status in ("ERROR", "EXPIRED"):
                raise IGError(f"container {container_id} status {status}")
            time.sleep(3)
        raise IGError(f"container {container_id} not ready after {timeout_s}s")

    def _create(self, params: dict, collaborators: list[str] | None) -> str:
        """Create a media container; if the API refuses collaborators, retry without them."""
        if collaborators:
            try:
                return self._call("POST", f"{self.uid}/media", **params, collaborators=json.dumps(collaborators))["id"]
            except IGError as e:
                log.warning("collaborators refused (%s), posting without them", e)
        return self._call("POST", f"{self.uid}/media", **params)["id"]

    def publish_carousel(self, image_urls: list[str], caption: str, collaborators: list[str] | None = None) -> str:
        children = []
        for url in image_urls:
            cid = self._call("POST", f"{self.uid}/media", image_url=url, is_carousel_item="true")["id"]
            children.append(cid)
        for cid in children:
            self._wait_ready(cid)
        parent = self._create({"media_type": "CAROUSEL", "children": ",".join(children), "caption": caption}, collaborators)
        self._wait_ready(parent)
        media_id = self._call("POST", f"{self.uid}/media_publish", creation_id=parent)["id"]
        log.info("published carousel %s", media_id)
        return media_id

    def publish_image(self, image_url: str, caption: str, collaborators: list[str] | None = None) -> str:
        cid = self._create({"image_url": image_url, "caption": caption}, collaborators)
        self._wait_ready(cid)
        media_id = self._call("POST", f"{self.uid}/media_publish", creation_id=cid)["id"]
        log.info("published image %s", media_id)
        return media_id

    def publish_story(self, image_url: str) -> str:
        cid = self._call("POST", f"{self.uid}/media", image_url=image_url, media_type="STORIES")["id"]
        self._wait_ready(cid)
        media_id = self._call("POST", f"{self.uid}/media_publish", creation_id=cid)["id"]
        log.info("published story %s", media_id)
        return media_id

    METRICS = ("views", "reach", "likes", "comments", "shares", "saved", "total_interactions")

    def media_insights(self, media_id: str) -> dict:
        """Needs the instagram_business_manage_insights permission on the token."""
        try:
            rows = self._call("GET", f"{media_id}/insights", metric=",".join(self.METRICS)).get("data", [])
        except IGError as e:
            if "permission" in str(e).lower():
                raise
            # One unsupported metric fails the whole request, so fall back to asking one at a time.
            rows = []
            for m in self.METRICS:
                try:
                    rows += self._call("GET", f"{media_id}/insights", metric=m).get("data", [])
                except IGError:
                    pass
        out = {}
        for row in rows:
            value = (row.get("total_value") or {}).get("value")
            if value is None and row.get("values"):
                value = row["values"][0].get("value")
            if isinstance(value, (int, float)):
                out[row["name"]] = value
        return out

    def refresh_token(self) -> None:
        """Long-lived tokens last 60 days. Refreshing weekly keeps the engine alive indefinitely."""
        r = requests.get(
            "https://graph.instagram.com/refresh_access_token",
            params={"grant_type": "ig_refresh_token", "access_token": self.token},
            timeout=30,
        )
        data = r.json()
        if "access_token" not in data:
            raise IGError(f"token refresh failed: {data}")
        self.db.set_setting(TOKEN_KEY, data["access_token"])
        log.info("instagram token refreshed, expires in %s days", int(data.get("expires_in", 0)) // 86400)
