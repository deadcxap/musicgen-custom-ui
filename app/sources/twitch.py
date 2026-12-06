import asyncio
import re
import time
from datetime import datetime
from functools import partial
from urllib.parse import urlsplit
from weakref import WeakValueDictionary

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, ValidationError

from app.clients.twitch import REDEMPTIONS, REWARDS, SCOPE, SUBSCRIPTIONS, TwitchApi, TwitchError
from app.sources import TWITCH_CALLBACK, TWITCH_EVENTS
from app.sources.twitch_store import TwitchStore
from app.sources.viewers import ViewerEvent


REDEMPTION_ADD = "channel.channel_points_custom_reward_redemption.add"
REDEMPTION_UPDATE = "channel.channel_points_custom_reward_redemption.update"
REDEMPTION_TYPES = (REDEMPTION_ADD, REDEMPTION_UPDATE)
FINAL_STATUSES = {"CANCELED", "FULFILLED"}


class RewardSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    title: str = Field(min_length=1, max_length=45)
    prompt: str = Field(min_length=1, max_length=200)
    cost: int = Field(ge=1, le=1_000_000_000)
    background_color: str = Field(pattern=r"^#[0-9A-Fa-f]{6}$")
    enabled: bool
    paused: bool
    cooldown: int | None = Field(default=None, ge=1, le=604800)
    max_per_stream: int | None = Field(default=None, ge=1, le=1_000_000_000)
    max_per_user: int | None = Field(default=None, ge=1, le=1_000_000_000)

    def helix(self, *, enabled):
        return {
            "title": self.title, "prompt": self.prompt, "cost": self.cost, "background_color": self.background_color,
            "is_enabled": enabled, "is_paused": self.paused,
            "is_user_input_required": True, "should_redemptions_skip_request_queue": False,
            "is_global_cooldown_enabled": self.cooldown is not None, "global_cooldown_seconds": self.cooldown or 0,
            "is_max_per_stream_enabled": self.max_per_stream is not None, "max_per_stream": self.max_per_stream or 0,
            "is_max_per_user_per_stream_enabled": self.max_per_user is not None,
            "max_per_user_per_stream": self.max_per_user or 0,
        }


class RewardReference(BaseModel):
    id: str = Field(min_length=1, max_length=100)
    cost: int | None = Field(default=None, ge=1, le=1_000_000_000)


class Redemption(BaseModel):
    id: str = Field(min_length=1, max_length=100)
    channel_id: str = Field(validation_alias=AliasChoices("broadcaster_user_id", "broadcaster_id"))
    user_name: str | None = None
    user_input: str = ""
    status: str
    reward: RewardReference
    redeemed_at: datetime

    def event(self):
        return ViewerEvent("twitch", "Twitch", self.id, self.user_input.strip()[:4000],
                           author=(self.user_name or "")[:160] or None,
                           amount=str(self.reward.cost) if self.reward.cost is not None else None,
                           channel_id=self.channel_id, reward_id=self.reward.id, remote_status=self.status.upper(),
                           received=self.redeemed_at.timestamp(), event_type="reward")


def public_url(value):
    try:
        url = urlsplit(value.strip())
        if (url.scheme == "https" and url.hostname and url.port in {None, 443}
                and re.fullmatch(r"[a-z0-9.-]+", url.hostname) and url.username is None
                and url.path in {"", "/"} and not url.query and not url.fragment):
            return "https://" + url.hostname
    except ValueError:
        pass
    return ""


def reward_view(reward):
    def limit(setting, field):
        data = reward.get(setting) or {}
        return data.get(field) if data.get("is_enabled") else None

    image = reward.get("image") or reward.get("default_image") or {}
    return {"title": reward.get("title"), "prompt": reward.get("prompt"), "cost": reward.get("cost"),
            "background_color": reward.get("background_color"), "enabled": reward.get("is_enabled"),
            "paused": reward.get("is_paused"), "icon": image.get("url_2x"),
            "cooldown": limit("global_cooldown_setting", "global_cooldown_seconds"),
            "max_per_stream": limit("max_per_stream_setting", "max_per_stream"),
            "max_per_user": limit("max_per_user_per_stream_setting", "max_per_user_per_stream")}


class Twitch:
    def __init__(self, config, http, store, runtime, viewers, queue):
        self.api = TwitchApi(http, config.twitch_client_id.strip(), config.twitch_client_secret.strip())
        self.base_url = public_url(config.twitch_public_url)
        self.links = TwitchStore(store, runtime)
        self.viewers = viewers
        self.queue = queue
        self.locks = WeakValueDictionary()
        self.validate_after = {}
        self.sync_after = {}
        self.retry_after = {}
        self.wake = asyncio.Event()

    @property
    def configured(self):
        return bool(self.base_url and self.api.client_id and self.api.client_secret)

    @property
    def redirect_uri(self):
        return self.base_url + TWITCH_CALLBACK

    def _hook_url(self, link):
        return self.base_url + TWITCH_EVENTS + "/" + link["hook_id"]

    def _lock(self, owner):
        return self.locks.setdefault(owner, asyncio.Lock())

    def _active(self, link):
        return self.configured and link and link["tokens"] and link["client_id"] == self.api.client_id

    def _require_link(self, owner):
        link = self.links.get(owner)
        if not self._active(link):
            raise TwitchError("Подключите канал Twitch.", 409)
        return link

    @staticmethod
    def _reward_params(link):
        return {"broadcaster_id": link["channel_id"], "reward_id": link["reward_id"]}

    def _check_identity(self, profile):
        if (profile.get("client_id") != self.api.client_id or SCOPE not in (profile.get("scopes") or ())
                or not re.fullmatch(r"[0-9]+", str(profile.get("user_id", "")))
                or not re.fullmatch(r"[a-zA-Z0-9_]+", str(profile.get("login", "")))):
            raise TwitchError("Twitch не подтвердил канал и разрешение на управление наградами.", 403)

    @staticmethod
    def _check_tokens(data):
        for key in ("access_token", "refresh_token"):
            if not isinstance(data.get(key), str) or not data[key]:
                raise TwitchError("Twitch не вернул токены для привязки канала.")
        return {key: data[key] for key in ("access_token", "refresh_token")}

    async def connect(self, pending, code):
        async with self._lock(pending["owner"]):
            tokens = self._check_tokens(await self.api.exchange(code, self.redirect_uri))
            profile = await self.api.validate(tokens["access_token"])
            self._check_identity(profile)
            self.links.link(pending, self.api.client_id, profile, tokens)
            self.validate_after[pending["owner"]] = time.monotonic() + 3600
            self.schedule(pending["owner"], resync=True)

    def schedule(self, owner, *, resync=False):
        if resync:
            self.sync_after.pop(owner, None)
            self.retry_after.pop(owner, None)
        self.wake.set()

    async def _refresh(self, link, tokens):
        try:
            fresh = self._check_tokens(await self.api.refresh(tokens["refresh_token"]))
        except TwitchError as exc:
            if exc.status in {400, 401, 403}:
                self.links.update(link, tokens=None, subscribed=0, error="Подключите Twitch повторно.")
                raise TwitchError("Подключите Twitch повторно.", 409) from None
            raise
        if not self.links.save_tokens(link, fresh):
            raise TwitchError("Подключение Twitch изменилось.", 409)
        return fresh

    async def _validate(self, link):
        tokens = self.links.tokens(link)
        try:
            profile = await self.api.validate(tokens["access_token"])
        except TwitchError as exc:
            if exc.status != 401:
                raise
            fresh = await self._refresh(link, tokens)
            profile = await self.api.validate(fresh["access_token"])
        try:
            self._check_identity(profile)
            if profile["user_id"] != link["channel_id"]:
                raise TwitchError("Токен Twitch относится к другому каналу.", 403)
        except TwitchError:
            self.links.update(link, tokens=None, subscribed=0, error="Подключите Twitch повторно.")
            raise
        self.validate_after[link["owner"]] = time.monotonic() + 3600

    async def _user_call(self, owner, method, path, *, params=None, payload=None):
        link = self._require_link(owner)
        tokens = self.links.tokens(link)
        try:
            return await self.api.helix(tokens["access_token"], method, path, params=params, payload=payload)
        except TwitchError as exc:
            if exc.status != 401:
                raise
        fresh = await self._refresh(link, tokens)
        return await self.api.helix(fresh["access_token"], method, path, params=params, payload=payload)

    async def settings(self, owner):
        async with self._lock(owner):
            link = self.links.get(owner)
            reward = None
            error = link["error"] if link else None
            if self._active(link) and link["reward_id"]:
                try:
                    rows = self.api.records(await self._user_call(owner, "GET", REWARDS, params={
                        "broadcaster_id": link["channel_id"], "id": link["reward_id"], "only_manageable_rewards": "true"}))
                    if not rows:
                        raise TwitchError("Twitch не нашёл эту награду.", 404)
                    reward = reward_view(rows[0])
                except TwitchError as exc:
                    error = str(exc)
                    if exc.status == 404:
                        self.links.update(link, reward_id=None, subscribed=0, enable_pending=0)
                    link = self.links.get(owner)
            return {
                "configured": self.configured, "public_url": self.base_url, "connected": bool(self._active(link)),
                "login": link["login"] if link else None, "reward": reward, "error": error,
                "subscribed": bool(link and link["subscribed"]), "enable_pending": bool(link and link["enable_pending"]),
                "reward_exists": bool(link and link["reward_id"]),
            }

    async def _create_reward(self, link, payload):
        owner = link["owner"]
        params = {"broadcaster_id": link["channel_id"]}
        title = link["creating_title"]
        rows = self.api.records(await self._user_call(owner, "GET", REWARDS, params={
            **params, **({"only_manageable_rewards": "true"} if title else {})}))
        if title:
            recovered = next((row for row in rows if str(row.get("title", "")).casefold() == title.casefold()), None)
            if recovered:
                return recovered
        elif any(str(row.get("title", "")).casefold() == payload["title"].casefold() for row in rows):
            raise TwitchError("Награда с таким названием уже есть в Twitch. Выберите другое название.", 409)
        self.links.update(link, creating_title=title or payload["title"])
        body = {key: value for key, value in payload.items() if key != "is_paused"}
        body.update(title=title or body["title"], is_enabled=False)
        try:
            rows = self.api.records(await self._user_call(owner, "POST", REWARDS, params=params, payload=body))
        except TwitchError as exc:
            if exc.status in {400, 403} and not title:
                self.links.update(link, creating_title=None)
            raise
        if not rows or not isinstance(rows[0].get("id"), str) or not rows[0]["id"]:
            raise TwitchError("Twitch не вернул идентификатор награды.")
        return rows[0]

    async def save_reward(self, owner, settings):
        async with self._lock(owner):
            link = self._require_link(owner)
            if not link["reward_id"]:
                reward = await self._create_reward(link, settings.helix(enabled=False))
                self.links.update(link, reward_id=reward["id"], creating_title=None, subscribed=0)
                link = self._require_link(owner)
            enabled = settings.enabled and bool(link["subscribed"])
            reward = self.api.records(await self._user_call(owner, "PATCH", REWARDS,
                params={"broadcaster_id": link["channel_id"], "id": link["reward_id"]},
                payload=settings.helix(enabled=enabled)))
            if not reward:
                raise TwitchError("Twitch не вернул настройки награды.")
            self.links.update(link, enable_pending=int(settings.enabled and not enabled), error=None)
            self.schedule(owner, resync=True)
            return reward_view(reward[0])

    async def _subscriptions(self, link):
        async for rows in self.api.pages(self.api.app_call, SUBSCRIPTIONS, {"user_id": link["channel_id"]}):
            for entry in rows:
                callback = (entry.get("transport") or {}).get("callback")
                if (entry.get("type") in REDEMPTION_TYPES and isinstance(callback, str)
                        and urlsplit(callback).path == TWITCH_EVENTS + "/" + link["hook_id"]):
                    yield entry

    async def _delete_subscription(self, id):
        try:
            await self.api.app_call("DELETE", SUBSCRIPTIONS, params={"id": id})
        except TwitchError as exc:
            if exc.status != 404:
                raise

    async def _subscribe(self, link):
        expected = {"broadcaster_user_id": link["channel_id"], "reward_id": link["reward_id"]}
        callback = self._hook_url(link)
        active = {}
        async for entry in self._subscriptions(link):
            if (entry.get("condition") == expected and entry.get("version") == "1"
                    and entry["transport"]["callback"] == callback
                    and entry.get("status") in {"enabled", "webhook_callback_verification_pending"}):
                active[entry["type"]] = entry["status"]
            else:
                await self._delete_subscription(entry["id"])
        for kind in REDEMPTION_TYPES:
            if kind not in active:
                try:
                    result = await self.api.app_call("POST", SUBSCRIPTIONS, payload={
                        "type": kind, "version": "1", "condition": expected,
                        "transport": {"method": "webhook", "callback": callback, "secret": self.links.secret(link)},
                    })
                except TwitchError as exc:
                    if exc.status != 409:
                        raise
                    continue
                rows = self.api.records(result)
                if rows:
                    active[kind] = rows[0].get("status")
        ready = all(active.get(kind) == "enabled" for kind in REDEMPTION_TYPES)
        self.links.update(link, subscribed=int(ready))
        if ready and link["enable_pending"]:
            await self._user_call(link["owner"], "PATCH", REWARDS,
                                  params={"broadcaster_id": link["channel_id"], "id": link["reward_id"]},
                                  payload={"is_enabled": True})
            self.links.update(link, enable_pending=0)
        return ready

    def receive(self, link, raw):
        try:
            event = Redemption.model_validate(raw).event()
        except (ValidationError, ValueError, OverflowError):
            return False
        if (event.reward_id != link["reward_id"] or event.channel_id != link["channel_id"]
                or event.remote_status not in FINAL_STATUSES | {"UNFULFILLED"}):
            return False
        id = self.links.receive(link, event)
        if id and event.remote_status == "CANCELED":
            owner = link["owner"]
            item = self.viewers.get(owner, id)
            if item and item["remote_status"] == "CANCELED" and item["draft_id"]:
                job = self.queue.job_outcomes(owner, [item["draft_id"]]).get(item["draft_id"])
                if job and job["status"] == "queued":
                    try:
                        self.queue.withdraw(item["draft_id"], owner)
                    except ValueError:
                        # The queue can start the track before this cancellation commits.
                        pass
        return True

    async def _reconcile(self, link):
        owner = link["owner"]
        params = self._reward_params(link)
        call = partial(self._user_call, owner)
        outstanding = set()
        async for rows in self.api.pages(call, REDEMPTIONS, {**params, "status": "UNFULFILLED", "first": 50}):
            for row in rows:
                self.receive(link, row)
                outstanding.add(row.get("id"))
        known = [row["event_id"] for row in self.viewers.twitch_open(owner, link["channel_id"], link["reward_id"])
                 if row["event_id"] not in outstanding]
        for offset in range(0, len(known), 50):
            await self._check_redemptions(link, known[offset:offset + 50])

    async def _check_redemptions(self, link, ids):
        params = {**self._reward_params(link), "id": ids}
        try:
            rows = self.api.records(await self._user_call(link["owner"], "GET", REDEMPTIONS, params=params))
        except TwitchError as exc:
            if exc.status != 404:
                raise
            return []
        for row in rows:
            self.receive(link, row)
        return rows

    async def _settle(self, link):
        owner = link["owner"]
        rows = self.viewers.twitch_open(owner, link["channel_id"], link["reward_id"])
        outcomes = self.queue.job_outcomes(owner, [row["draft_id"] for row in rows if row["draft_id"]])
        for row in rows:
            ready = outcomes.get(row["draft_id"], {}).get("ready_at") is not None
            wanted = row["resolution"] or ("FULFILLED" if ready else None)
            if not wanted or row["retry_after"] > time.time():
                continue
            # Delay retry before the remote operation so a restart never spins on a failing write.
            self.viewers.defer(row["id"], 30)
            current = await self._check_redemptions(link, [row["event_id"]])
            if not current or str(current[0].get("status", "")).upper() != "UNFULFILLED":
                continue
            result = self.api.records(await self._user_call(owner, "PATCH", REDEMPTIONS,
                params={**self._reward_params(link), "id": row["event_id"]}, payload={"status": wanted}))
            for redemption in result:
                self.receive(link, redemption)

    async def disconnect(self, owner):
        async with self._lock(owner):
            link = self.links.get(owner)
            if not self._active(link):
                return
            if link["reward_id"]:
                try:
                    await self._user_call(owner, "PATCH", REWARDS,
                        params={"broadcaster_id": link["channel_id"], "id": link["reward_id"]},
                        payload={"is_paused": True})
                except TwitchError as exc:
                    if exc.status != 404:
                        raise
                async for sub in self._subscriptions(link):
                    await self._delete_subscription(sub["id"])
            current = self.links.get(owner)
            try:
                await self.api.revoke(self.links.tokens(current)["access_token"])
            except TwitchError as exc:
                if exc.status not in {400, 401}:
                    raise
            self.links.update(link, tokens=None, subscribed=0, enable_pending=0, error=None)
            self.validate_after.pop(owner, None)
            self.sync_after.pop(owner, None)
            self.retry_after.pop(owner, None)

    async def tick(self):
        if not self.configured:
            return
        for owner in self.links.active(self.api.client_id):
            if time.monotonic() < self.retry_after.get(owner, 0):
                continue
            async with self._lock(owner):
                link = self.links.get(owner)
                if not self._active(link):
                    continue
                try:
                    now = time.monotonic()
                    if now >= self.validate_after.get(owner, 0):
                        await self._validate(link)
                    if link["reward_id"]:
                        if now >= self.sync_after.get(owner, 0):
                            ready = await self._subscribe(link)
                            await self._reconcile(link)
                            self.sync_after[owner] = now + (90 if ready else 10)
                        await self._settle(link)
                    self.links.update(link, error=None)
                except TwitchError as exc:
                    self.links.update(link, error=str(exc))
                    self.retry_after[owner] = time.monotonic() + max(15, exc.retry_after)

    async def run(self):
        while True:
            self.wake.clear()
            await self.tick()
            try:
                await asyncio.wait_for(self.wake.wait(), timeout=5)
            except TimeoutError:
                pass
