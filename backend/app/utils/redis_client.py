import redis
import redis.asyncio as async_redis
import logging
import threading
import asyncio
import time
from typing import Optional, Union
from app.config import get_current_config

logger = logging.getLogger("app.utils.redis_client")

class RedisClient:
    """
    Singleton manager for Redis connections.
    
    Maintains separate connection pools for decoded responses (UTF-8 strings) 
    and raw responses (bytes) to avoid repeated encoding/decoding overhead 
    and allow low-level binary operations. This approach doubles the number of 
    pools but optimizes per-call performance.
    
    Important:
    - For complete cleanup, both `shutdown()` and `shutdown_async()` must be called.
    - The `_async_lock` is lazy-initialized to prevent binding to an incorrect 
      or closed event loop during module import.
    """
    _instance: Optional[redis.Redis] = None
    _raw_instance: Optional[redis.Redis] = None
    _async_instance: Optional[async_redis.Redis] = None
    _async_raw_instance: Optional[async_redis.Redis] = None
    
    _lock = threading.Lock()
    _async_lock: Optional[asyncio.Lock] = None

    @classmethod
    def get_client(cls, decode_responses: bool = True) -> redis.Redis:
        if decode_responses:
            if cls._instance is None:
                with cls._lock:
                    if cls._instance is None:
                        config = get_current_config().redis
                        if not config.enabled:
                            raise RuntimeError("Redis is disabled in configuration")
                        
                        client = None
                        for attempt in range(3):
                            try:
                                client = redis.Redis(
                                    host=config.host,
                                    port=config.port,
                                    db=config.db,
                                    password=config.password,
                                    decode_responses=True,
                                    socket_timeout=10.0,
                                    socket_connect_timeout=5.0
                                )
                                client.ping()
                                logger.info(f"Connected to Redis (Sync - Decoded) at {config.host}:{config.port}")
                                break
                            except Exception as e:
                                if attempt == 2:
                                    logger.error(f"Failed to connect to Redis (Sync - Decoded) after 3 attempts: {e}")
                                    raise
                                wait_time = (attempt + 1) * 2
                                logger.warning(f"Redis connection attempt {attempt + 1} failed, retrying in {wait_time}s... Error: {e}")
                                time.sleep(wait_time)
                        cls._instance = client
            return cls._instance
        else:
            if cls._raw_instance is None:
                with cls._lock:
                    if cls._raw_instance is None:
                        config = get_current_config().redis
                        if not config.enabled:
                            raise RuntimeError("Redis is disabled in configuration")
                        
                        client = None
                        for attempt in range(3):
                            try:
                                client = redis.Redis(
                                    host=config.host,
                                    port=config.port,
                                    db=config.db,
                                    password=config.password,
                                    decode_responses=False,
                                    socket_timeout=10.0,
                                    socket_connect_timeout=5.0
                                )
                                client.ping()
                                logger.info(f"Connected to Redis (Sync - Raw) at {config.host}:{config.port}")
                                break
                            except Exception as e:
                                if attempt == 2:
                                    logger.error(f"Failed to connect to Redis (Sync - Raw) after 3 attempts: {e}")
                                    raise
                                wait_time = (attempt + 1) * 2
                                logger.warning(f"Redis connection attempt {attempt + 1} failed, retrying in {wait_time}s... Error: {e}")
                                time.sleep(wait_time)
                        cls._raw_instance = client
            return cls._raw_instance

    @classmethod
    async def get_async_client(cls, decode_responses: bool = True) -> async_redis.Redis:
        if cls._async_lock is None:
            with cls._lock:
                if cls._async_lock is None:
                    cls._async_lock = asyncio.Lock()

        instance_attr = '_async_instance' if decode_responses else '_async_raw_instance'
        instance = getattr(cls, instance_attr)
        if instance is not None:
            return instance

        config = get_current_config().redis
        if not config.enabled:
            raise RuntimeError("Redis is disabled in configuration")

        try:
            # Create client and ping outside the lock to avoid blocking other callers
            client = async_redis.Redis(
                host=config.host,
                port=config.port,
                db=config.db,
                password=config.password,
                decode_responses=decode_responses,
                socket_timeout=10.0,
                socket_connect_timeout=5.0
            )
            await client.ping()

            async with cls._async_lock:
                if getattr(cls, instance_attr) is None:
                    setattr(cls, instance_attr, client)
                    logger.info(f"Connected to Redis (Async - {'Decoded' if decode_responses else 'Raw'}) at {config.host}:{config.port}")
                else:
                    # Concurrent initialization happened; close the redundant client
                    await client.close()
        except Exception as e:
            logger.error(f"Failed to connect to Redis (Async - {'Decoded' if decode_responses else 'Raw'}): {e}")
            raise

        return getattr(cls, instance_attr)

    @classmethod
    def shutdown(cls):
        """Gracefully closes all active Redis connection pools."""
        with cls._lock:
            for attr in ['_instance', '_raw_instance']:
                client = getattr(cls, attr)
                if client:
                    try:
                        client.close()
                        logger.debug(f"Closed sync redis client {attr}")
                    except Exception as e:
                        logger.error(f"Error closing {attr}: {e}")
            cls._instance = None
            cls._raw_instance = None

    @classmethod
    async def shutdown_async(cls):
        """Gracefully closes all active async Redis connection pools."""
        if cls._async_lock is None:
            return

        async with cls._async_lock:
            for attr in ['_async_instance', '_async_raw_instance']:
                client = getattr(cls, attr)
                if client:
                    try:
                        await client.close()
                        logger.debug(f"Closed async redis client {attr}")
                    except Exception as e:
                        logger.error(f"Error closing {attr}: {e}")
            cls._async_instance = None
            cls._async_raw_instance = None

    @classmethod
    async def shutdown_all(cls):
        """
        Performs a complete cleanup of all Redis connection pools.
        Calls both sync and async shutdown methods.
        """
        cls.shutdown()
        await cls.shutdown_async()

    @classmethod
    def reset(cls):
        """
        Invalidates all singleton instances and closes their connection pools.
        Should be called when configuration is reloaded to ensure 
        clients are recreated with new connection parameters.
        """
        with cls._lock:
            # AUDIT FIX (2026-08-24): with redis-py>=5, asyncio.Redis.close() is a
            # coroutine — calling it synchronously never executes and the pool
            # leaks. Reset() is sync (called from reload_config), so close only
            # the SYNC clients here; async clients are just detached. Their pools
            # are GC'd once in-flight calls finish; a full awaited teardown is
            # available via shutdown_all().
            for attr in ['_instance', '_raw_instance']:
                client = getattr(cls, attr)
                if client:
                    try:
                        client.close()
                        logger.debug(f"Closed Redis client {attr} during reset.")
                    except Exception as e:
                        logger.error(f"Error closing {attr} during reset: {e}")

            for attr in ['_async_instance', '_async_raw_instance']:
                client = getattr(cls, attr)
                if client:
                    logger.debug(f"Detached async Redis client {attr} without sync close (coroutine).")
            
            cls._instance = None
            cls._raw_instance = None
            cls._async_instance = None
            cls._async_raw_instance = None
            logger.info("RedisClient singleton instances have been reset.")


def get_redis_client(decode_responses: bool = True) -> redis.Redis:
    return RedisClient.get_client(decode_responses=decode_responses)

async def get_async_redis_client(decode_responses: bool = True) -> async_redis.Redis:
    return await RedisClient.get_async_client(decode_responses=decode_responses)


class RedisHealth:
    """Declared failure edge for the shared Redis bus.

    AD (Suh) re-decomposition: the message bus is an infrastructure DP that
    sits under every FR. Instead of letting each consumer discover an outage
    on its own (2026-12-04: Redis died, 151 ERROR lines over 20 min, and
    /health still answered ok -- a zombie app), one tracker owns the edge:
    after DEGRADED_AFTER consecutive failed pings the bus is declared
    degraded, /health reports 503, and transition/recovery log exactly once.
    """
    DEGRADED_AFTER = 3
    _lock = threading.Lock()
    _consecutive_failures = 0
    _degraded = False
    _degraded_since: Optional[float] = None

    @classmethod
    def note_failure(cls) -> bool:
        """Record one failed Redis call. True on the ok->degraded transition."""
        with cls._lock:
            cls._consecutive_failures += 1
            if not cls._degraded and cls._consecutive_failures >= cls.DEGRADED_AFTER:
                cls._degraded = True
                cls._degraded_since = time.time()
                logger.error(
                    f"Redis bus DEGRADED after {cls._consecutive_failures} consecutive "
                    f"failures. /health will report 503 until recovery."
                )
                return True
            if cls._degraded:
                logger.debug(
                    f"Redis still degraded ({cls._consecutive_failures} consecutive failures)"
                )
            return False

    @classmethod
    def note_success(cls) -> bool:
        """Record one successful Redis call. True if this recovered a degraded bus."""
        with cls._lock:
            was_degraded = cls._degraded
            cls._consecutive_failures = 0
            cls._degraded = False
            cls._degraded_since = None
            if was_degraded:
                logger.info("Redis bus recovered; /health back to 200.")
                return True
            return False

    @classmethod
    def status(cls) -> dict:
        with cls._lock:
            return {
                "status": "degraded" if cls._degraded else "ok",
                "consecutive_failures": cls._consecutive_failures,
                "degraded_since": cls._degraded_since,
            }


async def redis_health_loop(interval: float = 5.0):
    """Background ping loop: the single detector for Redis outages.

    Pings every `interval` seconds; failures feed RedisHealth (flips to
    degraded after RedisHealth.DEGRADED_AFTER consecutive misses), successes
    reset it. Runs as a lifespan background task, cancelled on shutdown.
    """
    try:
        if not get_current_config().redis.enabled:
            logger.info("Redis disabled in config; health loop not started.")
            return
    except Exception:
        pass
    while True:
        try:
            client = await get_async_redis_client()
            await client.ping()
            RedisHealth.note_success()
        except Exception:
            RedisHealth.note_failure()
        await asyncio.sleep(interval)
