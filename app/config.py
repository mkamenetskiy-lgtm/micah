"""Config loading. config.json lives at the repo root (gitignored);
config.example.json is the committed template. Secrets never live in the
config file -- they come from env vars only (ANTHROPIC_API_KEY,
TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID).

Model constants live under "model". The code falls back to MODEL_DEFAULTS
(the validated values currently hard-coded in core/) for any key the file
omits, and every stored estimate is tagged with the "constants_version"
snapshot in force when it was computed.
"""

import json
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = REPO_ROOT / "config.json"
EXAMPLE_CONFIG_PATH = REPO_ROOT / "config.example.json"

REQUIRED_SECTIONS = ("show", "markets", "threads", "model", "signals", "cadence")

# Fallback defaults mirror core/ingest.py's tunables plus the montecarlo /
# coherence knobs. If you recalibrate, change config.json AND bump
# constants_version there; never edit these silently.
MODEL_DEFAULTS = {
    "T1_BASE": 0.92, "T1_MARGIN_BONUS": 0.01, "T1_CAP": 0.96,
    "T2_BASE": 0.78, "T2_CORROB_BONUS": 0.02, "T2_CAP": 0.88,
    "T3_BLOCK_SHARE": 0.85, "T4_SHRINK": 0.5,
    "FLOOR": 0.01, "CEIL": 0.97,
    "mc_drift": 0.0, "mc_jury": 0.0, "coherence_k": 1.0,
    "constants_version": "v1",
}

SIGNAL_DEFAULTS = {"edge_threshold": 0.08, "realert_delta": 0.05,
                   "min_evidence_tier": "T2"}

CADENCE_DEFAULTS = {"poll_minutes": 20, "ingest_per_day": 2,
                    "ingest_hot_minutes": 60, "hot_window_hours": 24}


class ConfigError(Exception):
    """Raised for a missing, unparsable, or structurally invalid config."""


def load_config(path: str | Path | None = None) -> dict:
    """Load and validate config. Raises ConfigError with an actionable
    message on any problem; never returns a half-valid config."""
    p = Path(path) if path else DEFAULT_CONFIG_PATH
    if not p.exists():
        raise ConfigError(
            f"config file not found at {p} -- copy config.example.json to "
            f"config.json and fill it in (cp config.example.json config.json)")
    try:
        cfg = json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise ConfigError(f"config file {p} is not valid JSON: {e}") from e
    if not isinstance(cfg, dict):
        raise ConfigError(f"config file {p} must contain a JSON object at the top level")

    missing = [s for s in REQUIRED_SECTIONS if s not in cfg]
    if missing:
        raise ConfigError(
            f"config file {p} is missing required section(s): {', '.join(missing)} "
            f"-- see config.example.json for the expected shape")

    cfg["model"] = {**MODEL_DEFAULTS, **cfg["model"]}
    cfg["signals"] = {**SIGNAL_DEFAULTS, **cfg["signals"]}
    cfg["cadence"] = {**CADENCE_DEFAULTS, **cfg["cadence"]}
    _validate(cfg, p)
    return cfg


def _validate(cfg: dict, p: Path) -> None:
    m = cfg["model"]
    if not (0.0 < m["FLOOR"] < m["CEIL"] < 1.0):
        raise ConfigError(
            f"config {p}: model FLOOR/CEIL must satisfy 0 < FLOOR < CEIL < 1 "
            f"(got FLOOR={m['FLOOR']}, CEIL={m['CEIL']}) -- no probability is ever 0 or 1")
    for key in ("T1_BASE", "T1_CAP", "T2_BASE", "T2_CAP", "T3_BLOCK_SHARE", "T4_SHRINK"):
        v = m[key]
        if not (isinstance(v, (int, float)) and 0.0 < v < 1.0):
            raise ConfigError(f"config {p}: model {key} must be a number strictly between 0 and 1 (got {v!r})")
    if not str(m.get("constants_version", "")).strip():
        raise ConfigError(f"config {p}: model constants_version must be a non-empty string")

    if not isinstance(cfg["markets"], list) or not cfg["markets"]:
        raise ConfigError(f"config {p}: markets must be a non-empty list")
    for mkt in cfg["markets"]:
        # Kalshi's hierarchy is series -> event -> markets (one yes/no market
        # per player). Config names the EVENT; the poller discovers the
        # per-player markets via GET /markets?event_ticker=...
        if not isinstance(mkt, dict) or "kind" not in mkt or "event_ticker" not in mkt:
            raise ConfigError(f"config {p}: each market needs 'kind' and 'event_ticker' "
                              f"(got {mkt!r}) -- e.g. KXBIGBROTHERELIMINATION-26JUL16")

    if "tag" not in cfg["show"] or not str(cfg["show"]["tag"]).strip():
        raise ConfigError(f"config {p}: show.tag is required (used in prediction ids)")

    for key, v in cfg["cadence"].items():
        if not (isinstance(v, (int, float)) and v > 0):
            raise ConfigError(f"config {p}: cadence.{key} must be a positive number (got {v!r})")

    if not (0.0 < cfg["signals"]["edge_threshold"] < 1.0):
        raise ConfigError(f"config {p}: signals.edge_threshold must be strictly between 0 and 1")


def model_constants(cfg: dict) -> dict:
    """The model-constants snapshot (including constants_version) to tag
    onto every stored estimate."""
    return dict(cfg["model"])
