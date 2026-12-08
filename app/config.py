import os
from dataclasses import dataclass, field
from pathlib import Path


RUNWARE_API_URL = "https://api.runware.ai/v1"
RUNWARE_MODEL = "runware:ace-step@v1.5-xl-turbo"


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    ace_url: str
    ace_key: str = field(repr=False)
    router_key: str = field(repr=False)
    model: str
    username: str
    password: str = field(repr=False)
    effort: str = ""
    forwarded_allow_ips: str = ""
    log_level: str = ""
    review_model: str = ""
    review_effort: str = ""
    music_engine: str = ""
    yue_url: str = ""
    yue_guidance: str = ""
    yue_steps: str = ""
    runware_key: str = field(default="", repr=False)
    runware_url: str = ""
    runware_model: str = ""
    twitch_client_id: str = ""
    twitch_client_secret: str = field(default="", repr=False)
    twitch_public_url: str = ""
    cost_multiplier: str = ""

    @classmethod
    def from_env(cls):
        # Effective values, including settings saved by the admin, are resolved
        # after opening the data volume. An empty environment can be a valid fallback.
        return cls(
            Path(os.environ.get("DATA_DIR", "data")).resolve(),
            os.getenv("ACE_API_URL", ""), os.getenv("ACE_API_KEY", ""),
            os.getenv("OPENROUTER_API_KEY", ""), os.getenv("OPENROUTER_MODEL", ""),
            os.getenv("ADMIN_USERNAME", ""), os.getenv("ADMIN_PASSWORD", ""),
            os.getenv("OPENROUTER_REASONING_EFFORT", ""), os.getenv("FORWARDED_ALLOW_IPS", ""),
            os.getenv("UVICORN_LOG_LEVEL", ""),
            review_model=os.getenv("OPENROUTER_REVIEW_MODEL", ""),
            review_effort=os.getenv("OPENROUTER_REVIEW_REASONING_EFFORT", ""),
            music_engine=os.getenv("MUSIC_ENGINE", ""),
            yue_url=os.getenv("YUE_API_URL", ""),
            yue_guidance=os.getenv("YUE_GUIDANCE_SCALE", ""),
            yue_steps=os.getenv("YUE_NUM_INFERENCE_STEPS", ""),
            runware_key=os.getenv("RUNWARE_API_KEY", ""),
            runware_url=os.getenv("RUNWARE_API_URL", ""),
            runware_model=os.getenv("RUNWARE_MODEL", ""),
            twitch_client_id=os.getenv("TWITCH_CLIENT_ID", ""),
            twitch_client_secret=os.getenv("TWITCH_CLIENT_SECRET", ""),
            twitch_public_url=os.getenv("TWITCH_PUBLIC_URL", ""),
            cost_multiplier=os.getenv("COST_MULTIPLIER", ""),
        )
