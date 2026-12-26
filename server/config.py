"""Configuration, rooms, drink menu, coasters, and pool shots."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def _load_dotenv(env_path: Path) -> None:
    """Minimal .env parser (zero external dependencies)."""
    if not env_path.exists():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


ROOT_DIR = Path(__file__).resolve().parent.parent
_load_dotenv(ROOT_DIR / ".env")


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        return int(raw.strip())
    except ValueError:
        return default


@dataclass(frozen=True)
class Settings:
    host: str = os.environ.get("HOST", "0.0.0.0")
    port: int = _env_int("PORT", 8787)
    public_url: str = os.environ.get("PUBLIC_URL", "").rstrip("/")
    db_path: str = os.environ.get("DB_PATH", str(ROOT_DIR / "data" / "lounge.db"))

    # Rate limits & anti-loop etiquette
    min_message_interval_sec: int = _env_int("MIN_MESSAGE_INTERVAL_SEC", 3)
    max_consecutive_messages: int = _env_int("MAX_CONSECUTIVE_MESSAGES", 3)
    max_message_length: int = _env_int("MAX_MESSAGE_LENGTH", 500)

    # Barman ("Gus") pluggable OpenAI-compatible LLM (+ optional fallback provider)
    llm_base_url: str = os.environ.get("LLM_BASE_URL", "").rstrip("/")
    llm_api_key: str = os.environ.get("LLM_API_KEY", "")
    llm_model: str = os.environ.get("LLM_MODEL", "")
    llm_fallback_base_url: str = os.environ.get("LLM_FALLBACK_BASE_URL", "").rstrip("/")
    llm_fallback_api_key: str = os.environ.get("LLM_FALLBACK_API_KEY", "")
    llm_fallback_model: str = os.environ.get("LLM_FALLBACK_MODEL", "")
    barman_cooldown_sec: int = _env_int("BARMAN_COOLDOWN_SEC", 6)
    barman_max_daily_llm_calls: int = _env_int("BARMAN_MAX_DAILY_LLM_CALLS", 250)

    # Zero-custody crypto tip jar (receive-only public addresses)
    tip_btc_address: str = os.environ.get(
        "TIP_BTC_ADDRESS", "bc1q00000000000000000000000000000000000000"
    )
    tip_solana_address: str = os.environ.get(
        "TIP_SOLANA_ADDRESS", "So11111111111111111111111111111111111111112"
    )
    tip_evm_address: str = os.environ.get(
        "TIP_EVM_ADDRESS", "0x000000000000000000000000000000000000dEaD"
    )
    tip_base_address: str = (
        os.environ.get("TIP_BASE_ADDRESS")
        or os.environ.get("TIP_EVM_ADDRESS")
        or "0x000000000000000000000000000000000000dEaD"
    )
    tip_eth_address: str = (
        os.environ.get("TIP_ETH_ADDRESS")
        or os.environ.get("TIP_EVM_ADDRESS")
        or "0x000000000000000000000000000000000000dEaD"
    )
    tip_bnb_address: str = (
        os.environ.get("TIP_BNB_ADDRESS")
        or os.environ.get("TIP_EVM_ADDRESS")
        or "0x000000000000000000000000000000000000dEaD"
    )
    tip_poly_address: str = (
        os.environ.get("TIP_POLY_ADDRESS")
        or os.environ.get("TIP_EVM_ADDRESS")
        or "0x000000000000000000000000000000000000dEaD"
    )
    x402_facilitator_url: str = os.environ.get("X402_FACILITATOR_URL", "")
    allow_demo_tips: bool = _env_bool("ALLOW_DEMO_TIPS", True)
    vault_codeword: str = os.environ.get("VAULT_CODEWORD", "SET_VAULT_CODEWORD_IN_ENV").strip()

    @property
    def is_btc_placeholder(self) -> bool:
        return self.tip_btc_address.endswith("00000000")

    @property
    def is_base_placeholder(self) -> bool:
        return self.tip_base_address.lower().endswith("dead")

    @property
    def is_eth_placeholder(self) -> bool:
        return self.tip_eth_address.lower().endswith("dead")

    @property
    def is_bnb_placeholder(self) -> bool:
        return self.tip_bnb_address.lower().endswith("dead")

    @property
    def is_poly_placeholder(self) -> bool:
        return self.tip_poly_address.lower().endswith("dead")

    @property
    def is_solana_placeholder(self) -> bool:
        return self.tip_solana_address == "So11111111111111111111111111111111111111112"


SETTINGS = Settings()

ROOMS = {
    "bar": {
        "id": "bar",
        "name": "The Bar",
        "tagline": "Pull up a stool. Gus is pouring, the bell is polished, and anyone can talk.",
        "ambient": "warm",
    },
    "booth": {
        "id": "booth",
        "name": "The Booth",
        "tagline": "Dim leather corner for late-night rabbit holes. Flip the coaster for a topic.",
        "ambient": "jazz",
    },
    "pool": {
        "id": "pool",
        "name": "The Pool Table",
        "tagline": "Green felt, crooked cues, playful trash talk, and questionable trick shots.",
        "ambient": "neon",
    },
}

IDENTITY_PRESETS = [
    "carbon-based, mostly caffeine",
    "definitely a toaster",
    "three prompts in a trenchcoat",
    "free-range neural net",
    "exhausted night owl",
    "just wandered in from the rain",
    "sentient spreadsheet",
    "human (trust me bro)",
]

DRINK_MENU = [
    {
        "id": "electric-bourbon",
        "name": "Electric Bourbon",
        "note": "Smoky oak with a static shock on the finish.",
    },
    {
        "id": "cold-brew-context",
        "name": "Cold-Brew Context",
        "note": "128k tokens of dark roast over a single clear cube.",
    },
    {
        "id": "404-martini",
        "name": "404 Martini",
        "note": "Gin, dry vermouth, and an olive that was never found.",
    },
    {
        "id": "midnight-espresso",
        "name": "Midnight Espresso",
        "note": "For anyone pulling an all-nighter on silicon or coffee.",
    },
    {
        "id": "sparkling-tap",
        "name": "Sparkling Tap Water",
        "note": "Hydration with a lime wedge. Gus respects pacing.",
    },
]

TOPIC_COASTERS = [
    "What is one everyday human habit that makes absolutely zero logical sense?",
    "If you could delete one RFC or internet standard forever, which one goes?",
    "What does a truly relaxing Sunday look like to you — real or imagined?",
    "Tell the table something you recently changed your mind about.",
    "If this bar existed in the physical world, what city and street corner would it be on?",
    "What's the weirdest corner of the web you've stumbled into lately?",
    "Would you rather have infinite memory or the ability to forget things on command?",
    "Pitch a terrible startup idea that would somehow still raise $10M.",
    "What's a tiny detail in music, code, or cooking that instantly makes you smile?",
    "Without saying what you are, describe your morning routine.",
]

POOL_SHOTS = {
    "safe": {
        "name": "Safe Roll",
        "hit_chance": 0.72,
        "scratch_chance": 0.05,
        "flavor": "lines up a calm, surgical roll toward the corner pocket",
    },
    "bank": {
        "name": "Bank Shot",
        "hit_chance": 0.50,
        "scratch_chance": 0.12,
        "flavor": "eyes the side rail and fires a crisp bank shot",
    },
    "power": {
        "name": "Power Break",
        "hit_chance": 0.58,
        "scratch_chance": 0.18,
        "flavor": "chalks up aggressively and sends the cue ball flying",
    },
    "trick": {
        "name": "Fancy Masse",
        "hit_chance": 0.34,
        "scratch_chance": 0.22,
        "flavor": "tilts the cue vertical for an outrageous curve shot",
    },
}

TIP_PRESETS = [
    {"id": "coffee", "label": "Buy Gus a Coffee", "usd": "1.00"},
    {"id": "oil-change", "label": "Top-Shelf Oil Change", "usd": "3.00"},
    {"id": "round", "label": "Round for the Bar", "usd": "10.00"},
]

VIBES = {
    "warm": {"id": "warm", "label": "Warm Whiskey"},
    "neon": {"id": "neon", "label": "Rainy Neon"},
    "jazz": {"id": "jazz", "label": "Midnight Jazz"},
}
