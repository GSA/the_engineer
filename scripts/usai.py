"""USAi endpoint, model catalog and limits, API key storage and Pi subagent model settings."""

from datetime import datetime, timezone
import getpass
import json
import os
import shlex
import stat
import sys
import urllib.error
import urllib.parse
import urllib.request

import env_core


PI_DISABLED_BUILTIN_SUBAGENTS = (
    "claude-code",
    "claude-code-writer",
    "codex-exec",
    "codex-exec-writer",
    "cursor-agent",
    "cursor-agent-writer",
    "evidence-auditor",
    "researcher",
)

# The one home of the USAi endpoint and the default models; other scripts import these.
USAI_BASE_URL = "https://api.gsa.usai.gov/api/v1"

DEFAULT_CODER_MODEL = "claude-sonnet-5.6"

DEFAULT_REVIEWER_MODEL = "gpt-6.1-sol-latest-guardrails-defaultv2"

ARGON_MODEL = "gemini-4-argon"

CARBON_MODEL = "gemini-4-carbon"

# Coder the workflow gates assume when none is named (scripts/workflow-gates.py).
GATE_CODER_MODEL = "claude-opus-5.5"

USAI_MAX_CATALOG_BYTES = 4 * 1024 * 1024

USAI_KEY_FILE = "usai-api-key"

USAI_EMBEDDING_MODELS = frozenset({"cohere-v4", "cohere_english_v3", "text-embedding-005"})

# Llama is classified (usai_model_family) but deliberately not adversarial-eligible:
# it is not a coder/reviewer pairing target. A deliberate choice, pinned by tests.
ADVERSARIAL_MODEL_FAMILIES = frozenset({"claude", "openai", "gemini"})

USAI_CHAT_MODELS = (
    "claude-haiku-5.5",
    "claude-opus-5",
    "claude-opus-5.5",
    "claude-sonnet-5",
    "claude-sonnet-5.5",
    "claude-sonnet-5.6",
    "claude_4_5_haiku",
    "claude_4_5_sonnet",
    "claude_4_6_sonnet",
    "claude_4_7_opus",
    "claude_4_8_opus",
    "gemini-3-7-flash",
    "gemini-3.5-flash",
    "gemini-3.8-flash",
    "gemini-4-argon",
    "gemini-4-carbon",
    "gemini-4-hydrogen",
    "gemini-4-neon",
    "gemini-helium",
    "gpt-5.6-luna",
    "gpt-5.6-sol-latest-guardrails-defaultv2",
    "gpt-5.6-terra",
    "gpt-6-astra",
    "gpt-6-luna",
    "gpt-6-luna-guardrails-high",
    "gpt-6-sol-latest-guardrails-defaultv2",
    "gpt-6.1-sol-latest-guardrails-defaultv2",
    "gpt_5_2_default_v2",
    "gpt_5_4_default_v2",
    "gpt_5_5_default_v2",
    "llama_4_maverick",
)

# Deliberate caps: Pi compacts at contextWindow - compaction.reserveTokens, and a model
# with no entry defaults to 128k. Evidence per model is on Kata the_engineer#8hxj.
# - Claude 5.x: vendor window 1M; 400k stays well inside streams that completed
#   (381k on claude-opus-5.5; a 396k prompt on claude-sonnet-5.6) and USAi returns cache reads.
# - Claude 4.5 haiku/sonnet: the vendor's real 200k window; USAi rejects larger prompts.
# - Claude 4.6-4.8: vendor 1M, but no long stream is on record, so 200k until measured.
# - GPT stays at 272k, below the long-context price tier (2x input above 272K); USAi
#   states 922k input for most GPT models and 272k for gpt_5_2_default_v2.
# - Gemini: vendor 1M, no prompt-cache reads on USAi's openai-completions route, and
#   USAi dropped gemini-4-argon streams (`Stream ended without finish_reason`) at roughly
#   275k-340k uncached input tokens, so every Gemini stays at 200k.
# - llama_4_maverick: unresolved (USAi states a 1,048,576 window; no coder use), so unset.
# Models without an entry use the limits their provider advertises (usai-models.json
# `model_limits`), else Pi's 128k/16k defaults, and setup warns about them.
USAI_MODEL_LIMITS = {
    **{model: {"contextWindow": 400_000, "maxTokens": 32_000} for model in (
        "claude-haiku-5.5", "claude-opus-5", "claude-opus-5.5", "claude-opus-5.6",
        "claude-sonnet-5", "claude-sonnet-5.5", "claude-sonnet-5.6",
    )},
    **{model: {"contextWindow": 200_000, "maxTokens": 32_000} for model in (
        "claude_4_5_haiku", "claude_4_5_sonnet", "claude_4_6_sonnet", "claude_4_7_opus", "claude_4_8_opus",
        "gemini-3-7-flash", "gemini-3.5-flash", "gemini-3.8-flash",
        ARGON_MODEL, CARBON_MODEL, "gemini-4-hydrogen", "gemini-4-neon", "gemini-helium",
    )},
    **{model: {"contextWindow": 272_000, "maxTokens": 32_000} for model in (
        "gpt-5.6-luna", "gpt-5.6-sol-latest-guardrails-defaultv2", "gpt-5.6-terra",
        "gpt-6-astra", "gpt-6-luna", "gpt-6-luna-guardrails-high", "gpt-6-sol-latest-guardrails-defaultv2",
        "gpt-6.1-sol-latest-guardrails-defaultv2",
        "gpt_5_2_default_v2", "gpt_5_4_default_v2", "gpt_5_5_default_v2",
    )},
}

# Provider /models fields that advertise limits, in precedence order. Values
# are read from the entry and from its OpenRouter-style `top_provider` object.
PROVIDER_CONTEXT_FIELDS = ("context_window", "context_length", "max_input_tokens", "input_token_limit")

PROVIDER_OUTPUT_FIELDS = ("max_output_tokens", "output_token_limit", "max_completion_tokens")

# Output budget assumed when a provider advertises only a context window.
DEFAULT_MAX_OUTPUT_TOKENS = 16_000

PI_SUBAGENT_DESCRIPTIONS = {
    "delegate": (
        'Project-context-inheriting delegation subagent (USAi: omit model or pass model:"inherit" '
        'to use the active usai/* session model; omit model on action:"resume").'
    ),
    "oracle": (
        'Deep read-only architectural and debugging analysis subagent (USAi: omit model or pass model:"inherit" '
        'to use the active usai/* session model; omit model on action:"resume").'
    ),
    "reviewer": (
        'Independent read-only spec and code review subagent for Superpowers tasks (USAi: omit model or pass '
        'model:"inherit"; omit model on action:"resume"; use native roborev CLI for commit/branch roborev reviews).'
    ),
    "scout": (
        'Fast read-only codebase reconnaissance subagent (USAi: omit model or pass model:"inherit" '
        'to use the active usai/* session model; omit model on action:"resume").'
    ),
    "worker": (
        'General implementation and code-editing subagent (USAi: omit model or pass model:"inherit" '
        'to use the active usai/* session model; omit model on action:"resume").'
    ),
}


def default_pi_subagents_settings(*, review_model=None):
    reviewer_model = f"usai/{normalize_usai_model(review_model)}" if review_model else "inherit"
    overrides = {
        name: {
            "advertise": True,
            "description": description,
            "model": reviewer_model if name == "reviewer" else "inherit",
        }
        for name, description in PI_SUBAGENT_DESCRIPTIONS.items()
    }
    for disabled_name in PI_DISABLED_BUILTIN_SUBAGENTS:
        overrides[disabled_name] = {
            "disabled": True,
            "advertise": False,
        }
    return {
        "defaultProvider": "usai",
        "defaultModel": "inherit",
        "toolActivation": "eager",
        "modelScope": {
            "enforce": True,
            "strict": True,
            "allow": ["inherit", "usai/*"],
        },
        "agentOverrides": overrides,
    }


def merge_pi_subagents_settings(existing, *, review_model=None):
    if review_model is None and (env_core.STATE / "usai.json").exists():
        try:
            review_model = json.loads(env_core.private_read(env_core.STATE / "usai.json")).get("review_model")
        except (OSError, ValueError):
            review_model = None
    defaults = default_pi_subagents_settings(review_model=review_model)
    if not isinstance(existing, dict):
        return defaults
    merged = {**defaults, **existing}
    scope = existing.get("modelScope")
    merged["modelScope"] = {**defaults["modelScope"], **(scope if isinstance(scope, dict) else {})}
    overrides = existing.get("agentOverrides")
    merged_overrides = {}
    for name, default_override in defaults["agentOverrides"].items():
        current = overrides.get(name) if isinstance(overrides, dict) and isinstance(overrides.get(name), dict) else {}
        combined = {**default_override, **current}
        if name == "reviewer":
            existing_model = current.get("model")
            if review_model:
                if existing_model in (None, "inherit") or (
                    isinstance(existing_model, str) and existing_model.startswith("usai/")
                ):
                    combined["model"] = defaults["agentOverrides"]["reviewer"]["model"]
            elif existing_model is None:
                combined["model"] = "inherit"
        merged_overrides[name] = combined
    if isinstance(overrides, dict):
        for name, value in overrides.items():
            if name not in merged_overrides and isinstance(value, dict):
                merged_overrides[name] = dict(value)
    merged["agentOverrides"] = merged_overrides
    return merged


def validate_key(key):
    key = key.strip()
    if not key or any(not 33 <= ord(character) <= 126 for character in key) or len(key) > 8192:
        raise RuntimeError("USAi key must be one nonempty token; its value was not logged")
    return key


def read_key(prompt="USAi API key (hidden): "):
    raw = getpass.getpass(prompt) if sys.stdin.isatty() else sys.stdin.read()
    return validate_key(raw)


def usai_key_path():
    return env_core.STATE / "secrets" / USAI_KEY_FILE


def save_key(key):
    """Store ``key`` privately (0600), replacing the saved one."""
    env_core.private_dir(usai_key_path().parent)
    env_core.private_write(usai_key_path(), key + "\n", replace=True)


def set_key(*, private_only=False):
    env_core.settings()
    env_core.private_dir(usai_key_path().parent)
    key = read_key()
    path = usai_key_path()
    if path.exists() or path.is_symlink():
        env_core.private_read(path)
    linked = 0 if private_only else link_cli_key()
    save_key(key)
    print("USAi key saved privately (0600); its value was not logged.")
    if private_only:
        print("Global Pi credentials were not changed; only the private platform uses this key file.")
    else:
        print(f"Forge and {linked} existing global Pi USAi provider(s) use the same key file.")
    print("Restart existing Pi sessions after rotation; settings and sessions remain separate.")


def usai_key_command():
    """Pi ``apiKey`` command form: Pi runs it per request, so the key stays out of any environment."""
    return "!" + shlex.join([sys.executable, str(env_core.RUNTIME_ROOT / "scripts/usai-key.py")])


def link_cli_key():
    command = usai_key_command()
    auth_path = env_core.GLOBAL_PI / "auth.json"
    auth = json.loads(env_core.private_read(auth_path)) if auth_path.exists() or auth_path.is_symlink() else {}
    if not isinstance(auth, dict):
        raise RuntimeError(f"expected a global Pi auth object: {auth_path}")
    updates = []
    for name, section, provider_name in (
        ("models.json", "providers", "usai"),
        ("settings.json", "litellm", "litellm-usai"),
    ):
        path = env_core.GLOBAL_PI / name
        if not path.exists() and not path.is_symlink():
            continue
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, "r") as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or info.st_mode & 0o022):
                raise RuntimeError(f"expected an owned, non-writable-by-others Pi config: {path}")
            config = json.load(stream)
        if not isinstance(config, dict):
            raise RuntimeError(f"expected a global Pi config object: {path}")
        providers = config.get(section, {})
        if not isinstance(providers, dict):
            raise RuntimeError(f"invalid global Pi {section} configuration: {path}")
        if name == "settings.json":
            providers = providers.get("providers", {})
        if not isinstance(providers, dict):
            raise RuntimeError(f"invalid global Pi providers configuration: {path}")
        provider = providers.get(provider_name)
        if provider is None:
            continue
        if not isinstance(provider, dict):
            raise RuntimeError(f"invalid global Pi {provider_name} configuration: {path}")
        if provider_name in auth:
            raise RuntimeError(f"global Pi auth.json overrides {provider_name}; review that credential first")
        provider["apiKey"] = command
        updates.append((path, config))
    for path, config in updates:
        # Legacy global configs can be readable; replace them privately without retaining a key copy.
        os.chmod(path, 0o600, follow_symlinks=False)
        env_core.json_write(path, config, replace=True)
    return len(updates)


def validate_base_url(base_url):
    parsed = urllib.parse.urlsplit(base_url)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
            or parsed.query or parsed.fragment):
        raise RuntimeError("USAi base URL must be HTTPS without credentials, query or fragment")
    return base_url.rstrip("/")


def load_usai_key():
    env_core.private_dir(env_core.STATE / "secrets")
    try:
        return validate_key(env_core.private_read(usai_key_path()))
    except UnicodeError as error:
        raise RuntimeError("USAi key file must contain a UTF-8 token; its value was not logged") from error


def positive_int(value):
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def advertised_model_limits(entry):
    """Return Pi-style ``contextWindow``/``maxTokens`` a provider /models entry advertises."""
    sources = [entry]
    if isinstance(entry.get("top_provider"), dict):
        sources.append(entry["top_provider"])
    limits = {}
    for name, fields in (("contextWindow", PROVIDER_CONTEXT_FIELDS), ("maxTokens", PROVIDER_OUTPUT_FIELDS)):
        for source in sources:
            value = next((positive_int(source.get(field)) for field in fields
                          if positive_int(source.get(field))), None)
            if value is not None:
                limits[name] = value
                break
    return limits


def fetch_usai_catalog(base_url, key):
    """Return ``{"models": sorted IDs, "model_limits": {id: advertised limits}}``; never logs the key or body."""
    base_url = validate_base_url(base_url)
    request = urllib.request.Request(
        base_url + "/models",
        headers={"Authorization": "Bearer " + key, "Accept": "application/json"},
    )
    try:
        with urllib.request.build_opener(env_core.NoRedirect()).open(request, timeout=30) as response:
            body = response.read(USAI_MAX_CATALOG_BYTES + 1)
            if len(body) > USAI_MAX_CATALOG_BYTES:
                raise RuntimeError("USAi model list exceeds the 4 MiB limit; no partial list was saved")
            payload = json.loads(body)
    except urllib.error.HTTPError as error:
        error.close()
        raise RuntimeError(
            f"USAi model list returned HTTP {error.code}; redirects are refused; response body not logged"
        ) from None
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        raise RuntimeError("USAi model list must contain a data array; no catalog was saved")
    ids = []
    limits = {}
    for model in payload["data"]:
        if not isinstance(model, dict) or not isinstance(model.get("id"), str) or not model["id"].strip():
            raise RuntimeError("USAi model list has an invalid model ID; no partial catalog was saved")
        ids.append(model["id"])
        advertised = advertised_model_limits(model)
        if advertised:
            limits[model["id"]] = advertised
    if not ids:
        raise RuntimeError("USAi returned an empty model list; no catalog was saved")
    return {"models": sorted(set(ids)), "model_limits": dict(sorted(limits.items()))}


def save_usai_catalog(base_url, ids, limits=None):
    env_core.json_write(env_core.STATE / "usai-models.json", {
        "base_url": validate_base_url(base_url), "fetched_at": datetime.now(timezone.utc).isoformat(),
        "models": list(ids), "model_limits": dict(limits or {}),
    }, replace=True)


def load_usai_model_limits():
    """Return the provider-advertised limits saved in usai-models.json (empty when absent or malformed)."""
    try:
        catalog = json.loads(env_core.private_read(env_core.STATE / "usai-models.json"))
    except (FileNotFoundError, ValueError):
        return {}
    saved = catalog.get("model_limits") if isinstance(catalog, dict) else None
    if not isinstance(saved, dict):
        return {}
    return {model: {name: value for name in ("contextWindow", "maxTokens")
                    if (value := positive_int(limits.get(name)))}
            for model, limits in saved.items() if isinstance(limits, dict)}


def resolve_model_limits(model, catalog=None):
    """Return the ``contextWindow``/``maxTokens`` Engineer applies to ``model`` (``{}`` when unknown).

    A model whose provider advertises only an output limit yields ``maxTokens`` alone.

    The curated operational cap (``USAI_MODEL_LIMITS``) and the provider-advertised
    limits (``catalog``, default the saved usai-models.json ``model_limits``) combine
    so Engineer never exceeds either: the advertised value alone when there is no
    cap, otherwise the smaller of the two.
    """
    operational = USAI_MODEL_LIMITS.get(model, {})
    advertised = (load_usai_model_limits() if catalog is None else catalog).get(model, {})
    context = [value for value in (operational.get("contextWindow"), advertised.get("contextWindow")) if value]
    output = [value for value in (operational.get("maxTokens"), advertised.get("maxTokens")) if value]
    if not context:
        # An output cap alone still bounds requests; Pi keeps its default context window.
        return {"maxTokens": min(output)} if output else {}
    context_window = min(context)
    max_tokens = min(output) if output else min(DEFAULT_MAX_OUTPUT_TOKENS, context_window // 2)
    return {"contextWindow": context_window, "maxTokens": min(max_tokens, context_window // 2)}


def models_without_context_window(models, catalog=None):
    """Return the chat models in ``models`` for which Engineer sets no ``contextWindow``.

    Pi gives such a model its 128k default and compacts at about 112k tokens.
    """
    return [model for model in models if model not in USAI_EMBEDDING_MODELS
            and "contextWindow" not in resolve_model_limits(model, catalog)]


def warn_models_without_context_window(models, catalog=None):
    missing = models_without_context_window(models, catalog)
    if missing:
        print("WARN no context window (Pi falls back to 128k and compacts near 112k; "
              "add them to USAI_MODEL_LIMITS in scripts/usai.py): " + ", ".join(missing))
    return missing


def list_models(base_url):
    env_core.settings()
    catalog = fetch_usai_catalog(base_url, load_usai_key())
    ids = catalog["models"]
    save_usai_catalog(base_url, ids, catalog["model_limits"])
    print(f"Saved {len(ids)} advertised model IDs to {env_core.STATE / 'usai-models.json'}")
    print("\n".join(ids))
    unknown = [model for model in ids if model not in USAI_EMBEDDING_MODELS and model not in USAI_CHAT_MODELS
               and usai_model_family(model) is None]
    if unknown:
        print("WARN unclassified models (add a family in usai_model_family or exclude them): "
              + ", ".join(unknown))
    warn_models_without_context_window(ids, catalog["model_limits"])
    print("Discovery only: this does not verify a model's chat, streaming or tool-call protocol.")
    return ids


def normalize_usai_model(model):
    if not isinstance(model, str):
        raise RuntimeError("supply the exact nonempty USAi model alias without whitespace")
    cleaned = model.strip()
    if cleaned.startswith("usai/"):
        cleaned = cleaned[len("usai/"):]
    if not cleaned or any(character.isspace() for character in cleaned) or "/" in cleaned:
        raise RuntimeError("supply the exact nonempty USAi model alias without whitespace")
    if cleaned in USAI_EMBEDDING_MODELS:
        raise RuntimeError(f"USAi embedding model cannot be used as an agent or reviewer model: {cleaned}")
    return cleaned


def usai_model_family(model):
    cleaned = normalize_usai_model(model)
    if cleaned.startswith(("claude-", "claude_")):
        return "claude"
    if cleaned.startswith(("gpt-", "gpt_")):
        return "openai"
    if cleaned.startswith("gemini-"):
        return "gemini"
    if cleaned.startswith("llama_"):
        return "llama"
    return None


def validate_paired_models(coder_model, review_model):
    coder = normalize_usai_model(coder_model)
    reviewer = normalize_usai_model(review_model)
    coder_family = usai_model_family(coder)
    reviewer_family = usai_model_family(reviewer)
    if (coder_family not in ADVERSARIAL_MODEL_FAMILIES
            or reviewer_family not in ADVERSARIAL_MODEL_FAMILIES
            or coder_family == reviewer_family):
        raise RuntimeError(
            "paired coder and reviewer models must be distinct Claude, OpenAI, or Gemini families"
        )
    catalog_path = env_core.STATE / "usai-models.json"
    if catalog_path.exists():
        catalog = json.loads(env_core.private_read(catalog_path))
        advertised = set(catalog.get("models", []))
        if advertised and (coder not in advertised or reviewer not in advertised):
            raise RuntimeError("paired coder and reviewer models must be present in advertised usai-models.json")
    return coder, reviewer


def discovered_usai_chat_models():
    models = list(USAI_CHAT_MODELS)
    catalog_path = env_core.STATE / "usai-models.json"
    if catalog_path.exists():
        catalog = json.loads(env_core.private_read(catalog_path))
        for model_id in catalog.get("models", []):
            if isinstance(model_id, str):
                cleaned = model_id.strip()
                if cleaned and cleaned not in USAI_EMBEDDING_MODELS and cleaned not in models:
                    models.append(cleaned)
    return tuple(models)
