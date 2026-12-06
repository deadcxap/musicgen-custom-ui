import asyncio
import time
from urllib.parse import urlencode

import httpx


AUTH_URL = "https://id.twitch.tv/oauth2"
HELIX_URL = "https://api.twitch.tv/helix"
SCOPE = "channel:manage:redemptions"
REWARDS = "/channel_points/custom_rewards"
REDEMPTIONS = REWARDS + "/redemptions"
SUBSCRIPTIONS = "/eventsub/subscriptions"


class TwitchError(RuntimeError):
    def __init__(self, message, status=None, retry_after=0):
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after


class TwitchApi:
    def __init__(self, http, client_id, client_secret):
        self.http = http
        self.client_id = client_id
        self.client_secret = client_secret
        self._app_token = ""
        self._app_expires = 0
        self._app_lock = asyncio.Lock()

    @staticmethod
    def records(value):
        rows = value.get("data")
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise TwitchError("Twitch вернул неожиданный ответ.")
        return rows

    async def _request(self, method, url, *, expect_json=True, **kwargs):
        try:
            response = await self.http.request(method, url, timeout=10, follow_redirects=False, **kwargs)
        except httpx.RequestError:
            raise TwitchError("Twitch временно недоступен.") from None
        if not response.is_success:
            status = response.status_code
            message = {
                401: "Twitch отклонил токен доступа.",
                403: "Twitch ограничил доступ. Проверьте права приложения и доступность наград на канале.",
                404: "Twitch не нашёл награду, погашение или подписку.",
                409: "Такая награда или подписка уже существует в Twitch.",
                429: "Twitch ограничил частоту запросов. Связь будет проверена повторно.",
            }.get(status, f"Twitch отклонил запрос (HTTP {status}).")
            try:
                delay = max(0, int(response.headers.get("ratelimit-reset", "0")) - time.time())
            except ValueError:
                delay = 0
            raise TwitchError(message, status, delay if status == 429 else 0)
        if response.status_code == 204 or not expect_json:
            return {}
        try:
            data = response.json()
        except ValueError:
            data = None
        if not isinstance(data, dict):
            raise TwitchError("Twitch вернул неожиданный ответ.")
        return data

    def authorization_url(self, redirect_uri, state):
        query = urlencode({"client_id": self.client_id, "redirect_uri": redirect_uri,
                           "response_type": "code", "scope": SCOPE, "state": state,
                           "force_verify": "true"})
        return AUTH_URL + "/authorize?" + query

    async def _token(self, grant_type, **params):
        return await self._request("POST", AUTH_URL + "/token",
                                   data={"client_id": self.client_id, "client_secret": self.client_secret,
                                         "grant_type": grant_type, **params})

    async def exchange(self, code, redirect_uri):
        return await self._token("authorization_code", code=code, redirect_uri=redirect_uri)

    async def refresh(self, refresh_token):
        return await self._token("refresh_token", refresh_token=refresh_token)

    async def validate(self, access_token):
        return await self._request("GET", AUTH_URL + "/validate",
                                   headers={"Authorization": "OAuth " + access_token})

    async def revoke(self, access_token):
        await self._request("POST", AUTH_URL + "/revoke",
                            data={"client_id": self.client_id, "token": access_token}, expect_json=False)

    async def helix(self, token, method, path, *, params=None, payload=None):
        return await self._request(method, HELIX_URL + path, params=params, json=payload,
                                   headers={"Authorization": "Bearer " + token, "Client-Id": self.client_id})

    async def app_call(self, method, path, *, params=None, payload=None):
        async with self._app_lock:
            if self._app_expires <= time.monotonic():
                data = await self._token("client_credentials")
                if not isinstance(data.get("access_token"), str) or not isinstance(data.get("expires_in"), int):
                    raise TwitchError("Twitch не вернул токен приложения.")
                self._app_token = data["access_token"]
                self._app_expires = time.monotonic() + max(0, data["expires_in"] - 30)
            token = self._app_token
        try:
            return await self.helix(token, method, path, params=params, payload=payload)
        except TwitchError as exc:
            if exc.status == 401 and token == self._app_token:
                self._app_expires = 0
            raise

    async def pages(self, call, path, params):
        cursor = ""
        seen = set()
        while True:
            data = await call("GET", path, params={**params, **({"after": cursor} if cursor else {})})
            rows = self.records(data)
            yield rows
            cursor = (data.get("pagination") or {}).get("cursor")
            if not rows or not cursor:
                return
            if cursor in seen:
                raise TwitchError("Twitch повторил страницу результатов.")
            seen.add(cursor)
