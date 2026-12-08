"""Resolve service settings from persistent overrides, container variables and defaults."""

import asyncio
import ipaddress
import logging
import math
import os
import re
import tempfile
from decimal import Decimal, DecimalException
from pathlib import Path
from stat import S_IMODE
from urllib.parse import urlsplit

import httpx
from cryptography.fernet import Fernet, InvalidToken
from fastapi import HTTPException
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from app.clients.ace_step import AceStep
from app.clients.runware import MISSING_KEY as RUNWARE_UNSET, Runware
from app.clients.yue2 import Yue2
from app.clients.openrouter import BASE_URL, OpenRouter, OpenRouterError
from app.config import RUNWARE_API_URL, RUNWARE_MODEL
from app.health import check_endpoint


FIELDS = {
    "MUSIC_ENGINE": "music_engine", "YUE_API_URL": "yue_url",
    "YUE_GUIDANCE_SCALE": "yue_guidance", "YUE_NUM_INFERENCE_STEPS": "yue_steps",
    "ACE_API_URL": "ace_url", "ACE_API_KEY": "ace_key",
    "RUNWARE_API_URL": "runware_url", "RUNWARE_API_KEY": "runware_key", "RUNWARE_MODEL": "runware_model",
    "OPENROUTER_API_KEY": "router_key", "OPENROUTER_MODEL": "model",
    "OPENROUTER_REASONING_EFFORT": "effort", "FORWARDED_ALLOW_IPS": "forwarded_allow_ips",
    "OPENROUTER_REVIEW_MODEL": "review_model", "OPENROUTER_REVIEW_REASONING_EFFORT": "review_effort",
    "UVICORN_LOG_LEVEL": "log_level", "COST_MULTIPLIER": "cost_multiplier",
}
RUNTIME_KEYS = frozenset(FIELDS)
SECRETS = {"ACE_API_KEY", "OPENROUTER_API_KEY", "RUNWARE_API_KEY"}
DEFAULTS = {"MUSIC_ENGINE": "ace_step", "YUE_GUIDANCE_SCALE": "1", "YUE_NUM_INFERENCE_STEPS": "8",
            "RUNWARE_API_URL": RUNWARE_API_URL, "RUNWARE_MODEL": RUNWARE_MODEL,
            "OPENROUTER_REASONING_EFFORT": "low", "OPENROUTER_REVIEW_MODEL": "particle-ai/particle-1",
            "OPENROUTER_REVIEW_REASONING_EFFORT": "low", "FORWARDED_ALLOW_IPS": "127.0.0.1,::1",
            "UVICORN_LOG_LEVEL": "info", "COST_MULTIPLIER": "1"}
ACE_KEYS = {"ACE_API_URL", "ACE_API_KEY"}
YUE_KEYS = {"YUE_API_URL", "YUE_GUIDANCE_SCALE", "YUE_NUM_INFERENCE_STEPS"}
RUNWARE_KEYS = {"RUNWARE_API_URL", "RUNWARE_API_KEY", "RUNWARE_MODEL"}
ENGINE_CONNECTION_KEYS = {"ace_step": ACE_KEYS, "yue2": {"YUE_API_URL"}, "runware": RUNWARE_KEYS}
ENGINE_NAMES = {"ace_step": "ACE-Step", "yue2": "YuE2", "runware": "ACE-Step (Runware, облако)"}
ROUTER_KEYS = {"OPENROUTER_API_KEY", "OPENROUTER_MODEL", "OPENROUTER_REASONING_EFFORT"}
REVIEW_FIELDS = {"OPENROUTER_REVIEW_MODEL", "OPENROUTER_REVIEW_REASONING_EFFORT"}
LEVELS = {"trace": 5, "debug": logging.DEBUG, "info": logging.INFO, "warning": logging.WARNING,
          "error": logging.ERROR, "critical": logging.CRITICAL}
ROUTER_UNSET = "Укажите модель и ключ OpenRouter в глобальных настройках."
ACE_UNSET = "Укажите адрес и ключ ACE-Step в глобальных настройках."


def _validate(key, value):
    if not isinstance(value, str) or not value.strip() or len(value) > 4096:
        raise ValueError(f"Проверьте значение {key}.")
    value = value.strip()
    if key in SECRETS:
        if not value.isascii() or any(not 33 <= ord(c) <= 126 for c in value):
            raise ValueError(f"Проверьте формат ключа {key}.")
    elif key in {"ACE_API_URL", "YUE_API_URL", "RUNWARE_API_URL"}:
        try:
            url = urlsplit(value)
            if (url.scheme not in {"https", "http"} or not url.hostname or url.username is not None
                    or url.query or url.fragment or not value.isascii() or "\\" in value
                    or any(ord(c) < 33 or ord(c) == 127 for c in value)):
                raise ValueError
            if url.port == 0 or not httpx.URL(value).host:
                raise ValueError
        except (ValueError, httpx.InvalidURL):
            raise ValueError("Укажите HTTP(S)-адрес генератора без логина, пароля и параметров.") from None
        if key == "RUNWARE_API_URL" and url.scheme != "https":
            raise ValueError("Для RUNWARE_API_URL укажите HTTPS-адрес.")
        value = value.rstrip("/")
    elif key == "RUNWARE_MODEL" and (not value.isprintable() or any(c.isspace() for c in value)):
        raise ValueError("Укажите идентификатор модели Runware без пробелов.")
    elif key == "MUSIC_ENGINE" and value not in ENGINE_NAMES:
        raise ValueError("Выберите ACE-Step, YuE2 или Runware.")
    elif key == "YUE_NUM_INFERENCE_STEPS":
        if not value.isascii() or not value.isdecimal() or not 1 <= int(value) <= 2**31 - 1:
            raise ValueError("Число шагов YuE2 должно быть положительным целым.")
    elif key == "YUE_GUIDANCE_SCALE":
        try:
            guidance = float(value)
        except ValueError:
            guidance = math.nan
        if not math.isfinite(guidance) or guidance <= 0:
            raise ValueError("Сила следования стилю должна быть положительным числом.")
    elif key == "COST_MULTIPLIER":
        try:
            multiplier = Decimal(value.replace(",", "."))
            if not multiplier.is_finite() or multiplier < 0 or not math.isfinite(float(multiplier)):
                raise ValueError
        except (DecimalException, OverflowError, ValueError):
            raise ValueError("Введите неотрицательный множитель стоимости, например 1 или 2,5.") from None
        value = str(multiplier) if multiplier else "0"
    elif key in {"OPENROUTER_MODEL", "OPENROUTER_REVIEW_MODEL"} and (
            not re.fullmatch(r"[^\s/?#]+/[^\s?#]+", value) or not value.isprintable()):
        raise ValueError("Укажите модель OpenRouter в формате автор/модель.")
    elif key in {"OPENROUTER_REASONING_EFFORT", "OPENROUTER_REVIEW_REASONING_EFFORT"} and (
            value not in {"none", "minimal", "low", "medium", "high", "xhigh", "max"}):
        raise ValueError("Выберите допустимую глубину рассуждения.")
    elif key == "FORWARDED_ALLOW_IPS":
        try:
            peers = [part.strip() for part in value.split(",")]
            if any(not ipaddress.ip_network(peer).prefixlen for peer in peers):
                raise ValueError
        except ValueError:
            raise ValueError("Укажите доверенные IP-адреса или подсети прокси через запятую.") from None
        value = ",".join(peers)
    elif key == "UVICORN_LOG_LEVEL" and value not in LEVELS:
        raise ValueError("Выберите допустимый уровень журналирования.")
    return value


def _origin(url):
    return str(httpx.URL(url).copy_with(path="")) if url else None


class RuntimeSettings:
    def __init__(self, state, config, http):
        self.state = state
        self.http = http
        self.lock = asyncio.Lock()
        self.review_lock = asyncio.Lock()
        self.key_path = Path(config.data_dir) / ".private" / "settings.key"
        self.external = {name: getattr(config, attr) for name, attr in FIELDS.items()}
        self.external_key_origin = _origin(self._resolve({})["RUNWARE_API_URL"])
        self.overrides = {}
        with state.store.connect() as db:
            db.execute("CREATE TABLE IF NOT EXISTS global_override (name TEXT PRIMARY KEY, value TEXT NOT NULL)")
            for name, value in db.execute("SELECT name, value FROM global_override"):
                if name in FIELDS:
                    if name in SECRETS:
                        try:
                            value = self._cipher(create=False).decrypt(value.encode()).decode()
                            if name == "RUNWARE_API_KEY":
                                origin, value = value.split("\n", 1)
                                self.overrides["runware_key_origin"] = origin
                        except (InvalidToken, OSError, ValueError):
                            raise RuntimeError("Не удалось прочитать сохранённый ключ API. Восстановите файл .private/settings.key из копии этого тома.") from None
                    self.overrides[name] = value
        self.values = self._resolve(self.overrides)
        self.listeners = [logging.getLogger(name) for name in ("uvicorn.error", "uvicorn.access", "uvicorn.asgi")]
        self.initial_levels = [log.level for log in self.listeners]
        self._apply(RUNTIME_KEYS)

    def _cipher(self, *, create):
        if create:
            self.key_path.parent.mkdir(mode=0o700, exist_ok=True)
            if not self.key_path.exists():
                # Publish a fully written key atomically even during overlapping restarts.
                with tempfile.NamedTemporaryFile(dir=self.key_path.parent) as staged:
                    staged.write(Fernet.generate_key())
                    staged.flush()
                    os.fsync(staged.fileno())
                    try:
                        os.link(staged.name, self.key_path)
                    except FileExistsError:
                        pass
        with os.fdopen(os.open(self.key_path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as source:
            if S_IMODE(os.fstat(source.fileno()).st_mode) != 0o600:
                os.fchmod(source.fileno(), 0o600)
            return Fernet(source.read())

    def seal(self, value: str) -> str:
        return self._cipher(create=True).encrypt(value.encode()).decode()

    def unseal(self, value: str) -> str:
        return self._cipher(create=False).decrypt(value.encode()).decode()

    def _resolve(self, overrides):
        values = {}
        for name in FIELDS:
            value = overrides.get(name, self.external[name])
            try:
                values[name] = _validate(name, value) if value else DEFAULTS.get(name)
            except ValueError:
                # A bad external setting must not prevent the admin from correcting it in the UI.
                # With an explicitly configured reviewer, keep paid reviews paused until corrected.
                values[name] = None if name in REVIEW_FIELDS or name in RUNWARE_KEYS else DEFAULTS.get(name)
        return values

    def snapshot(self):
        result = {}
        for name in FIELDS:
            if name in self.overrides:
                source = "override"
            elif self.external[name]:
                source = "external"
            else:
                source = "default" if name in DEFAULTS else "unset"
            result[name] = {"source": source, "value": None if source == "external" or name in SECRETS else self.values[name]}
        return result

    def _runware_connection(self, values, overrides):
        url, key, model = (values[name] for name in ("RUNWARE_API_URL", "RUNWARE_API_KEY", "RUNWARE_MODEL"))
        if not url or not model:
            return None, "Проверьте HTTPS-адрес API и модель Runware в глобальных настройках."
        if not key:
            return None, RUNWARE_UNSET
        if _origin(url) != overrides.get("runware_key_origin", self.external_key_origin):
            return None, "Для этого адреса Runware введите ключ API в глобальных настройках."
        return Runware(self.http, url, key, model), None

    def _engine_client(self, values):
        if values["MUSIC_ENGINE"] == "runware":
            return self.runware_client
        if values["MUSIC_ENGINE"] == "yue2":
            if values["YUE_API_URL"]:
                return Yue2(self.http, values["YUE_API_URL"], guidance=float(values["YUE_GUIDANCE_SCALE"]),
                            steps=int(values["YUE_NUM_INFERENCE_STEPS"]))
        elif values["ACE_API_URL"] and values["ACE_API_KEY"]:
            return AceStep(self.http, values["ACE_API_URL"], values["ACE_API_KEY"])
        return None

    def _check_engine_change(self, values, overrides):
        required = self.state.queue.required_configuration()
        if required is None:
            return
        if values["MUSIC_ENGINE"] == "runware":
            client, _ = self._runware_connection(values, overrides)
        else:
            client = self._engine_client(values)
        identities = (getattr(client, "configuration_id", None), getattr(client, "legacy_configuration_id", None))
        if (values["MUSIC_ENGINE"] != required["engine"] or
                required["configuration_id"] and required["configuration_id"] not in identities):
            raise HTTPException(409, "Очередь занята. Дождитесь завершения заявок или восстановите исходное подключение.")

    async def require_engine(self, expected):
        name = self.values["MUSIC_ENGINE"]
        if expected and name != expected:
            raise HTTPException(409, "Генератор изменился. Проверьте черновик и подтвердите ещё раз.")
        if not await self.state.health.generation_available():
            if name == "runware":
                raise HTTPException(503, self.runware_issue)
            label = self.state.health.names["ace"]
            raise HTTPException(503, f"{label} недоступен. Черновик сохранён.")

    async def update(self, changes, *, persist=None):
        if not changes.keys() <= RUNTIME_KEYS:
            raise ValueError("Неизвестный параметр сервисов.")
        patch = {key: _validate(key, value) if value is not None else None for key, value in changes.items()}
        async with self.lock:
            overrides = dict(self.overrides)
            for key, value in patch.items():
                if value is None:
                    overrides.pop(key, None)
                else:
                    overrides[key] = value
            values = self._resolve(overrides)
            changed = {key for key in FIELDS if self.values[key] != values[key]}
            if "RUNWARE_API_KEY" in patch:
                if patch["RUNWARE_API_KEY"] is None:
                    overrides.pop("runware_key_origin", None)
                else:
                    origin = _origin(values["RUNWARE_API_URL"])
                    if not origin:
                        raise ValueError("Укажите корректный HTTPS-адрес перед сохранением ключа Runware.")
                    overrides["runware_key_origin"] = origin
                if overrides.get("runware_key_origin") != self.overrides.get("runware_key_origin"):
                    changed.add("RUNWARE_API_KEY")
            if "UVICORN_LOG_LEVEL" in patch:
                changed.add("UVICORN_LOG_LEVEL")
            connection_keys = ENGINE_CONNECTION_KEYS[values["MUSIC_ENGINE"]]
            if "MUSIC_ENGINE" in changed or changed & connection_keys:
                self._check_engine_change(values, overrides)
            with self.state.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                for name, value in patch.items():
                    if value is None:
                        db.execute("DELETE FROM global_override WHERE name=?", (name,))
                    else:
                        if name in SECRETS:
                            if name == "RUNWARE_API_KEY":
                                # Keep the bearer secret and its intended recipient in one encrypted record.
                                value = overrides["runware_key_origin"] + "\n" + value
                            value = self._cipher(create=True).encrypt(value.encode()).decode()
                        db.execute("INSERT OR REPLACE INTO global_override(name,value) VALUES (?,?)", (name, value))
                if persist is not None:
                    persist(db)
            self.overrides = overrides
            self.values = values
            self._apply(changed)

    def _apply(self, changed):
        values = self.values
        health = self.state.health
        engine = values["MUSIC_ENGINE"]
        if changed & RUNWARE_KEYS:
            self.runware_client, self.runware_issue = self._runware_connection(values, self.overrides)
            if engine != "runware" and self.runware_client:
                # The container may have switched engines since the legacy job was approved.
                self.state.queue.bind_legacy_runware_jobs(self.runware_client)
        connection_changed = "MUSIC_ENGINE" in changed or bool(changed & ENGINE_CONNECTION_KEYS[engine])
        if connection_changed or (engine == "yue2" and changed & YUE_KEYS):
            self.state.queue.configure_engine(engine, self._engine_client(values))
            self.state.queue.can_submit = health.can_submit
        if connection_changed:
            client = self.state.queue.engine_client
            health.names["ace"] = ENGINE_NAMES[engine]
            logging.getLogger("uvicorn.error.panel").info("Активный генератор: %s", health.names["ace"])
            if engine == "runware":
                detail = "Ключ задан" if client else self.runware_issue
                health.configure("ace", None, detail, ready_without_probe=client is not None)
            elif engine == "yue2":
                health.configure("ace", client.health if client else None, "Укажите адрес YuE2 в глобальных настройках.")
            else:
                url, key = values["ACE_API_URL"], values["ACE_API_KEY"]
                probe = (lambda: check_endpoint(self.http, url + "/v1/stats", key, "ace")) if client else None
                health.configure("ace", probe, ACE_UNSET)
        if changed & ROUTER_KEYS:
            self.state.llm = None
            probe = None
            if values["OPENROUTER_MODEL"] and values["OPENROUTER_API_KEY"]:
                self.state.llm = OpenRouter(self.http, values["OPENROUTER_MODEL"], values["OPENROUTER_API_KEY"],
                                            values["OPENROUTER_REASONING_EFFORT"])
                self.state.model_error = "Проверяем модель OpenRouter."
                probe = self.check_router
            else:
                self.state.model_error = ROUTER_UNSET
            health.configure("openrouter", probe, ROUTER_UNSET)
        if "OPENROUTER_API_KEY" in changed or changed.intersection(REVIEW_FIELDS):
            self.review_ready = False
            self.review_client = None
            model, effort = values["OPENROUTER_REVIEW_MODEL"], values["OPENROUTER_REVIEW_REASONING_EFFORT"]
            if model and effort and values["OPENROUTER_API_KEY"]:
                self.review_client = OpenRouter(self.http, model, values["OPENROUTER_API_KEY"], effort)
        if "UVICORN_LOG_LEVEL" in changed:
            configured = self.overrides.get("UVICORN_LOG_LEVEL") or self.external["UVICORN_LOG_LEVEL"]
            for log, initial in zip(self.listeners, self.initial_levels):
                log.setLevel(LEVELS[values["UVICORN_LOG_LEVEL"]] if configured else initial)

    async def ensure_review_model(self):
        async with self.review_lock:
            client = self.review_client
            if client is None:
                raise OpenRouterError("Проверьте ключ OpenRouter, модель для проверки текста и её уровень рассуждения.")
            if not self.review_ready:
                await client.check_model(for_review=True)
                if client is not self.review_client:
                    raise OpenRouterError("Настройки OpenRouter изменились. Повторите проверку текста.")
                self.review_ready = True
            return client

    async def ensure_model(self):
        async with self.lock:
            if self.state.llm is None:
                raise OpenRouterError(ROUTER_UNSET)
            if self.state.model_error:
                try:
                    await self.state.llm.check_model()
                except ValueError as exc:
                    self.state.model_error = str(exc)
                    raise
                self.state.model_error = None
                logging.getLogger("uvicorn.error.panel").info("Модель OpenRouter готова к созданию черновиков.")

    async def check_router(self):
        await self.ensure_model()
        await check_endpoint(self.http, BASE_URL + "/key", self.values["OPENROUTER_API_KEY"], "openrouter")

    def close(self):
        for log, initial in zip(self.listeners, self.initial_levels):
            log.setLevel(initial)


class RuntimeProxyHeaders:
    """Uvicorn must pass the original peer address (--no-proxy-headers)."""

    def __init__(self, app, state):
        self.app = app
        self.state = state
        self.trusted = None
        self.proxy = None

    async def __call__(self, scope, receive, send):
        if scope["type"] not in {"http", "websocket"}:
            return await self.app(scope, receive, send)
        trusted = self.state.runtime.values["FORWARDED_ALLOW_IPS"]
        if self.trusted != trusted:
            self.proxy = ProxyHeadersMiddleware(self.app, trusted_hosts=trusted)
            self.trusted = trusted
        await self.proxy(scope, receive, send)
