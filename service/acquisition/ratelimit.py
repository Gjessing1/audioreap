"""How fast we may fetch from YouTube, and when to stay away: one gate for every worker.

Being blocked is worse than being slow, so the gate does three things:

  • spaces out the starts of downloads, a little irregularly, whatever is in the queue;
  • stops *everything* the moment YouTube refuses one download (see ``states.refusal_kind``),
    and starts again with a single one;
  • stays away longer each time that wasn't enough.

A refusal is a "throttle" (HTTP 429 or 403: minutes) or a "block" (the "not a bot" check:
an hour, then two, then four…). State lives in Redis, shared by worker and web app:

  ar:rl:next            epoch seconds; the earliest the next download may start
  ar:rl:interval        spacing between starts; grows on a refusal, shrinks on success
  ar:rl:cooldown        epoch seconds; nothing is fetched before this
  ar:rl:strikes:<kind>  pauses in a row; decides how long the next one is

Each step is one Lua script, so that two workers can't claim the same slot.
"""
from __future__ import annotations

import logging
import random
import time

from service.acquisition.states import RefusalKind, refusal_kind

logger = logging.getLogger(__name__)

_K_NEXT = "ar:rl:next"
_K_INTERVAL = "ar:rl:interval"
_K_COOLDOWN = "ar:rl:cooldown"
_K_STRIKES = "ar:rl:strikes:"

_BACKOFF_FACTOR = 1.5
_RECOVER_FACTOR = 0.9
# Downloads at exactly equal intervals look like what they are.
_JITTER = (0.7, 1.4)
# The longest pause of each kind, however often it was refused.
_LONGEST_PAUSE = {"throttle": 3600.0, "block": 24 * 3600.0}
# Must outlast the longest pause; after two days without downloads we start afresh.
_TTL = 48 * 3600

# Claim the next slot: returns its start.
_RESERVE_LUA = """
local now = tonumber(ARGV[1])
local interval = tonumber(redis.call('GET', KEYS[2]) or ARGV[2])
local base = tonumber(ARGV[2])
if interval < base then interval = base end
local start = math.max(now, tonumber(redis.call('GET', KEYS[1]) or 0),
                       tonumber(redis.call('GET', KEYS[3]) or 0))
redis.call('SET', KEYS[1], string.format('%.3f', start + interval * tonumber(ARGV[3])), 'EX', ARGV[4])
return string.format('%.3f', start)
"""

# Arm the pause and widen the spacing: returns the pause in seconds. A refusal during a pause
# is a download that was already under way, so it is no new strike.
_PENALIZE_LUA = """
local now = tonumber(ARGV[1])
local first = tonumber(ARGV[5])
local ttl = tonumber(ARGV[7])
local interval = tonumber(redis.call('GET', KEYS[2]) or ARGV[3])
interval = math.min(interval * tonumber(ARGV[2]), tonumber(ARGV[4]))
redis.call('SET', KEYS[2], tostring(interval), 'EX', ttl)
local cooldown = tonumber(redis.call('GET', KEYS[3]) or 0)
local strikes = tonumber(redis.call('GET', KEYS[4]) or 0)
if cooldown <= now or strikes == 0 then
  strikes = strikes + 1
  redis.call('SET', KEYS[4], strikes, 'EX', ttl)
end
local pause = math.min(first * 2 ^ math.min(strikes - 1, 20), math.max(first, tonumber(ARGV[6])))
local till = math.max(cooldown, now + pause)
redis.call('SET', KEYS[3], string.format('%.3f', till), 'EX', ttl)
if till > tonumber(redis.call('GET', KEYS[1]) or 0) then
  redis.call('SET', KEYS[1], string.format('%.3f', till), 'EX', ttl)
end
return string.format('%.3f', till - now)
"""

# A download went well: ease the spacing back, and forget one throttle. Blocks are only
# forgotten with time: one that went well right after a block says little.
_REWARD_LUA = """
local base = tonumber(ARGV[1])
local interval = tonumber(redis.call('GET', KEYS[1]) or 0)
if interval > 0 then
  redis.call('SET', KEYS[1], tostring(math.max(interval * tonumber(ARGV[2]), base)), 'EX', ARGV[3])
end
if tonumber(redis.call('GET', KEYS[2]) or 0) > 0 then redis.call('DECR', KEYS[2]) end
return 1
"""


class YtdlpRateGate:
    """The gate. ``redis`` is any redis.asyncio client (arq's ``ArqRedis`` works).

    Without Redis it lets everything through: no queue runs without it either.
    """

    def __init__(self, redis: object, settings: object) -> None:
        self._redis = redis
        self._base = float(getattr(settings, "ytdlp_min_download_interval_seconds", 30.0))
        self._max = float(getattr(settings, "ytdlp_max_download_interval_seconds", 300.0))
        self._first_pause: dict[RefusalKind, float] = {
            "throttle": float(getattr(settings, "ytdlp_rate_cooldown_seconds", 600.0)),
            "block": float(getattr(settings, "ytdlp_block_cooldown_seconds", 3600.0)),
        }

    async def reserve(self) -> float:
        """Claim the next slot: the time (epoch seconds) at which the download may start."""
        try:
            return float(_decode(await self._redis.eval(  # type: ignore[attr-defined]
                _RESERVE_LUA, 3, _K_NEXT, _K_INTERVAL, _K_COOLDOWN,
                str(time.time()), str(self._base), str(random.uniform(*_JITTER)), str(_TTL),
            )))
        except Exception as exc:
            logger.warning("Rate gate: no slot from Redis, going ahead: %s", exc)
            return time.time()

    async def paused_until(self) -> float:
        """When the current pause ends (epoch seconds); 0 when there is none."""
        try:
            until = float(_decode(await self._redis.get(_K_COOLDOWN) or 0))  # type: ignore[attr-defined]
        except Exception as exc:
            logger.debug("Rate gate: pause unknown: %s", exc)
            return 0.0
        return until if until > time.time() else 0.0

    async def penalize(self, kind: RefusalKind = "throttle") -> None:
        """YouTube refused: nobody fetches anything for a while."""
        try:
            pause = await self._redis.eval(  # type: ignore[attr-defined]
                _PENALIZE_LUA, 4, _K_NEXT, _K_INTERVAL, _K_COOLDOWN, _K_STRIKES + kind,
                str(time.time()), str(_BACKOFF_FACTOR), str(self._base), str(self._max),
                str(self._first_pause[kind]), str(_LONGEST_PAUSE[kind]), str(_TTL),
            )
            logger.warning("YouTube refused (%s): nothing is fetched for %.0f s", kind, float(_decode(pause)))
        except Exception as exc:
            logger.warning("Rate gate: could not pause after a refusal: %s", exc)

    async def reward(self) -> None:
        """A download went well."""
        try:
            await self._redis.eval(  # type: ignore[attr-defined]
                _REWARD_LUA, 2, _K_INTERVAL, _K_STRIKES + "throttle",
                str(self._base), str(_RECOVER_FACTOR), str(_TTL),
            )
        except Exception as exc:
            logger.debug("Rate gate reward failed: %s", exc)


async def youtube_paused(refused: Exception | None = None) -> bool:
    """For the web app: is YouTube to be left alone now? ``refused`` is what went wrong with
    a request made from there; a refusal pauses the downloads as well."""
    import redis.asyncio as aioredis

    from service.config import settings

    if not settings.ytdlp_rate_limit_enabled:
        return False
    kind = refusal_kind(str(refused)) if refused else None
    if refused and not kind:
        return False
    try:
        client = aioredis.from_url(settings.redis_url, socket_connect_timeout=1, socket_timeout=1)
        try:
            gate = YtdlpRateGate(client, settings)
            if kind:
                await gate.penalize(kind)
            return bool(await gate.paused_until())
        finally:
            await client.aclose()
    except Exception as exc:
        logger.debug("rate gate not reachable: %s", exc)
        return False


def _decode(v: object) -> str:
    """Redis answers in bytes, or in str under decode_responses."""
    return v.decode() if isinstance(v, bytes) else str(v)
