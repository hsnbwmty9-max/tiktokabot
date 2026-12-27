import time
from collections import defaultdict, deque
import requests


class UserRateLimiter:
    def __init__(self, max_requests: int = 5, window_seconds: int = 60):
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self._hits = defaultdict(deque)

    def allow(self, user_id: int) -> tuple[bool, int]:
        now = time.time()
        q = self._hits[user_id]
        while q and now - q[0] >= self.window_seconds:
            q.popleft()
        if len(q) >= self.max_requests:
            retry_after = int(self.window_seconds - (now - q[0])) + 1
            return False, max(retry_after, 1)
        q.append(now)
        return True, 0


def _provider_tiklive(url: str, api_key: str) -> str | None:
    # عدّل هذا الرابط/المعاملات حسب توثيق المزود الذي تشترك فيه
    resp = requests.get(
        "https://api.tiklive.example/download",
        params={"url": url},
        headers={"Authorization": f"Bearer {api_key}"},
        timeout=30,
    )
    resp.raise_for_status()
    data = resp.json()
    return data.get("url") or data.get("video_url")


def _make_custom_rest_provider(name: str, endpoint: str, api_key: str):
    def provider(url: str) -> str | None:
        resp = requests.get(
            endpoint,
            params={"url": url},
            headers={"X-API-Key": api_key},
            timeout=30,
        )
        resp.raise_for_status()
        data = resp.json()
        return data.get("url") or data.get("video_url")

    provider.__name__ = name
    return provider


class TikTokDownloader:
    def __init__(self, providers: list, limiter: UserRateLimiter):
        self.providers = providers
        self.limiter = limiter

    def get_video_url(self, user_id: int, tiktok_url: str) -> dict:
        allowed, retry_after = self.limiter.allow(user_id)
        if not allowed:
            return {"ok": False, "error": "rate_limited", "retry_after": retry_after}

        for provider in self.providers:
            try:
                video_url = provider(tiktok_url)
                if video_url:
                    return {"ok": True, "url": video_url}
            except Exception:
                continue

        return {"ok": False, "error": "provider_failed"}
