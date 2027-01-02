import time
import numpy as np
import pickle
import os
import threading
from typing import Any, Dict, List, Optional, Tuple
import logging
from threading import RLock

logger = logging.getLogger("app.services.reid")

class GlobalReIDManager:
    def __init__(self, config: dict):
        self.config = config
        # reid config lives under vehicle_detection.reid in config.yaml -- SAME
        # key as ml/reid_manager.py & ml/reid_model.py (both read
        # vehicle_detection.reid). Reading the top-level `reid` key (absent in
        # the shipped config) silently fell back to every default: the operator's
        # similarity_threshold: 0.80 never applied and the effective threshold
        # was the 0.85 default -- stricter, so a re-created track after a
        # detection gap more often FAILED to match the gallery and was
        # re-registered as a NEW global id (the "re-recording old vehicles as
        # new" symptom). Honor the nested key like every sibling class does.
        self.reid_cfg = config.get("vehicle_detection", {}).get("reid", {})
        self.similarity_threshold = self.reid_cfg.get("similarity_threshold", 0.85)
        self.max_gallery_size = self.reid_cfg.get("max_gallery_size", 1000)
        self.ttl_seconds = self.reid_cfg.get("ttl_seconds", 3600)
        self.persistence_path = self.reid_cfg.get("persistence_path", "backend/data/reid_gallery.pkl")
        # Embedding dimension the gallery was built with. Loaded gallery state
        # (pickle / Redis) from an older embedder can have a different dim --
        # every vstack path guards against mixing dims, and match_or_register
        # self-heals by resetting the gallery on mismatch.
        self.embedding_dim = int(self.reid_cfg.get("embedding_dim", 128))
        # Single-owner persistence: only coordinator/owner process saves pickle on cleanup.
        # Subprocess inference workers query Redis/DB and skip periodic disk churn.
        self.is_owner = self.reid_cfg.get("is_owner", False)

        # Embedding smoothing factor (centroid update)
        self.alpha = self.reid_cfg.get("embedding_smoothing", 0.1)
        self.counter_key = "reid:global_counter"
        # ReID churn telemetry: a MATCH = a re-detected/returning vehicle mapped
        # to an EXISTING global id (good); a REG = a brand-new id. On a looped
        # feed, regs >> matches means re-entering vehicles keep getting NEW ids
        # (re-registration), i.e. the similarity threshold is too strict or the
        # embedding is unstable. Logged periodically with the gallery size.
        self._reid_matches = 0
        self._reid_regs = 0
        self._reid_last_log = 0.0
        self._reid_log_period = float(self.reid_cfg.get("log_interval_seconds", 60.0))

        # Thread safety lock
        self._lock = RLock()

        # Redis Connection
        self.redis_cfg = config.get("redis", {})
        self.redis = None
        self._stop_sub = False
        
        try:
            import redis
            if self.redis_cfg.get("enabled", False):
                # Use connection pool for stability
                pool = redis.ConnectionPool(
                    host=self.redis_cfg.get("host", "localhost"),
                    port=self.redis_cfg.get("port", 6379),
                    db=self.redis_cfg.get("db", 0),
                    password=self.redis_cfg.get("password"),
                    decode_responses=False,
                    max_connections=self.redis_cfg.get("max_connections", 10),
                    retry_on_timeout=self.redis_cfg.get("retry_on_timeout", True),
                    socket_keepalive=self.redis_cfg.get("socket_keepalive", True),
                    socket_connect_timeout=self.redis_cfg.get("socket_connect_timeout", 5),
                    socket_timeout=self.redis_cfg.get("socket_timeout", 5),
                    health_check_interval=self.redis_cfg.get("health_check_interval", 30),
                )
                self.redis = redis.Redis(connection_pool=pool)
                logger.info(f"Connected to Redis for ReID at {self.redis_cfg.get('host')}:{self.redis_cfg.get('port')} (pool: max_connections={self.redis_cfg.get('max_connections', 10)})")
                
                # Start Pub/Sub listener for real-time sync
                self._sub_thread = threading.Thread(target=self._listen_for_updates, daemon=True)
                self._sub_thread.start()
        except Exception as e:
            logger.error(f"Failed to connect to Redis: {e}")

        # Initialize internal state
        self.metadata_store: Dict[str, Dict] = {}
        self.local_to_global: Dict[str, Dict[str, str]] = {}
        self._active_local_ids: Dict[str, set] = {}
        self._last_touch_sync: Dict[str, float] = {}
        self.last_cleanup_time = time.time()
        self.last_sync_time = time.time()
        # Throttle the FULL Redis re-sync (see _sync_from_redis). match_or_register
        # requests a full sync whenever the in-memory gallery misses a vector AND
        # the last full sync was >10s ago; without this floor, every cache miss on
        # a cold/partially-warmed instance re-pulls the ENTIRE remote gallery
        # (~1500-2000 ids each time) and vstacks it in again -- the observed
        # "Syncing N new identities" storm (55 bursts in ~4 min) that floods the log
        # and churns Redis with ~100k round-trips/run. Steady-state upkeep is owned
        # by the pub/sub listener (_sync_single_id_from_redis); the full pull is a
        # cold-start / catch-up path only and must not run more often than this.
        self.full_sync_interval = self.reid_cfg.get("full_sync_interval_seconds", 30.0)
        self.last_full_sync_time = 0.0  # force one full pull on first miss
        self.gallery_ids: List[str] = []
        self.gallery_matrix: Optional[np.ndarray] = None 
        
        self.db_manager = None
        # One-shot warm-start flag. The DB -> gallery edge exists at worker
        # STARTUP only (AD re-decomposition, identity-store DP: breaks the
        # identity<->persistence design cycle). Runtime gallery state moves
        # one-way: gallery -> db_writes (persist) and Redis pub/sub ->
        # gallery (sync). A full re-pull mid-run would replace live identity
        # state with a stale snapshot.
        self._warm_started = False
        # Warm start is DEFERRED to the first trigger (set_db_manager, or the
        # first match_or_register via _ensure_warm_started): DB first, Redis
        # fallback, pickle last resort, exactly once per process, source
        # logged (and a COLD GALLERY verdict when all three are empty).
        # Loading the pickle unconditionally here used to pre-populate
        # gallery_ids, which made the DB pull in set_db_manager unreachable
        # (its `not self.gallery_ids` guard never fired) -- two stores for one
        # FR, one silently dead.

    def set_db_manager(self, db_manager):
        self.db_manager = db_manager
        if not self._warm_started:
            self.load_state()  # declared order: DB -> Redis -> pickle; one-shot

    def _ensure_warm_started(self):
        """Lazy one-shot warm start for processes that never got set_db_manager."""
        if not self._warm_started:
            self.load_state()

    def _persist_reid_identity(self, global_id: str, embeddings: Any, metadata: Dict, last_seen: float):
        """Persist a ReID identity via the single-writer db_writes queue.

        Inference workers must not write SQLite directly -- multi-process
        writes are what corrupted vehicle.db on the Nov-12 Kaggle run. The
        DatabaseWriter process owns all queue-driven writes. Items are
        pickled to match RedisQueue serialization (key q:db_writes). Falls
        back to a direct save if the queue push fails, so the gallery is
        never silently dropped.
        """
        data = {
            "global_id": global_id,
            "embeddings": embeddings,
            "metadata": self.metadata_store.get(global_id, {}).get("metadata", metadata),
            "last_seen": last_seen,
        }
        try:
            if self.redis:
                self.redis.rpush("q:db_writes", pickle.dumps({"type": "reid_identity", "data": data}))
                return
        except Exception as e:
            logger.warning(f"ReID identity queue push failed ({e}); falling back to direct DB write.")
        if self.db_manager is not None:
            self.db_manager.save_reid_identity(**data)

    def shutdown(self):
        """Gracefully shuts down the ReID manager and persists state."""
        self._stop_sub = True
        # Audit M4: join the listener so "shutdown" is actually shutdown. The
        # thread spends up to 5s in its retry sleep, so bound the wait there;
        # it is a daemon anyway, so a timeout is safe.
        thread = getattr(self, "_sub_thread", None)
        if thread and thread.is_alive():
            thread.join(timeout=6.0)
        # Single-owner persistence (same rule as _cleanup): inference workers
        # share this persistence path with the feed_manager owner -- an
        # unconditional save here lets a worker clobber the owner's pickle
        # with a partial gallery.
        if not self.db_manager and self.is_owner:
            self.save_state()
        logger.info("GlobalReIDManager shutdown complete.")

    def save_state(self):
        try:
            os.makedirs(os.path.dirname(self.persistence_path), exist_ok=True)
            with self._lock:
                state = {
                    "metadata_store": self.metadata_store,
                    "local_to_global": self.local_to_global,
                    "gallery_ids": self.gallery_ids,
                    "gallery_matrix": self.gallery_matrix
                }
            # Atomic write: every inference worker process owns a manager
            # pointed at this same path and saves on its own cadence, so a
            # direct pickle.dump can interleave into a torn file that fails
            # to unpickle on restart. Write tmp + os.replace instead. The tmp
            # name carries the pid: a shared tmp path lets concurrent writers
            # steal/rename each other's temp file (ENOENT + torn renames).
            tmp_path = "%s.%d.tmp" % (self.persistence_path, os.getpid())
            with open(tmp_path, 'wb') as f:
                pickle.dump(state, f)
            os.replace(tmp_path, self.persistence_path)
            logger.info(f"ReID state saved to {self.persistence_path}")
        except Exception as e:
            logger.error(f"Failed to save ReID state: {e}")

    def load_state(self) -> None:
        """One-shot gallery warm-start (STARTUP ONLY -- see __init__).

        The DB -> gallery pull happens exactly once per process. A second
        call is refused rather than silently retried: replacing live
        identity state with a stale snapshot is the identity<->persistence
        cycle the AD re-decomposition removed.
        """
        if self._warm_started:
            logger.error(
                "ReID warm-start REFUSED: gallery already warm-started once "
                "this process; refusing to replace live identity state with a "
                "stale snapshot (the DB -> gallery edge is startup-only)."
            )
            return
        self._warm_started = True
        # Source order: Database -> Redis -> pickle. The DB is the most
        # complete store (full metadata JSON); Redis is the cross-process
        # live gallery that SURVIVES DB corruption (the match_or_register
        # sync block writes reid:emb/meta/gallery unconditionally), which
        # is the Jan-1 cold-gallery-every-run recovery path; the pickle is
        # the owner-process last resort. The final verdict is logged even
        # when cold, so a run's logs say WHERE identity state came from
        # (or that it came from nowhere) without inferring from absent lines.
        if self._load_from_db():
            return
        if self._load_from_redis():
            return
        self._load_from_pickle()
        if not self.gallery_ids:
            logger.warning(
                "ReID warm start verdict: COLD GALLERY -- no identities in "
                "DB, Redis or pickle; every vehicle will re-register as a "
                "new global id until the gallery refills."
            )

    def _load_from_db(self) -> bool:
        """Startup pull of the gallery from the DB. Returns True on load."""
        if not self.db_manager:
            return False
        try:
            identities = self.db_manager.get_recent_reid_identities(limit=self.max_gallery_size)
            if identities:
                loaded_ids = []
                loaded_embs = []
                for idt in identities:
                    gid = idt["global_id"]
                    emb_bytes = idt["embeddings"]
                    if not emb_bytes: continue

                    embedding = self._deserialize_embedding(emb_bytes)
                    # Skip embeddings with mismatched dimension (old embedder)
                    if embedding is None:
                        continue
                    loaded_ids.append(gid)
                    loaded_embs.append(embedding)

                    with self._lock:
                        self.metadata_store[gid] = idt["metadata"]
                        self.metadata_store[gid]["last_seen"] = idt["last_seen"]

                if loaded_ids:
                    with self._lock:
                        self.gallery_ids = loaded_ids
                        self.gallery_matrix = np.vstack(loaded_embs)
                    logger.info(f"ReID state loaded from Database. Total IDs: {len(self.gallery_ids)}")
                    return True
        except Exception as e:
            logger.error(f"Failed to load ReID state from DB: {e}")
        return False

    def _load_from_redis(self) -> bool:
        """Warm-start pull from the Redis gallery. Returns True on load.

        Reuses _sync_from_redis -- the SAME batched-pipeline, dim-guarded
        merge the runtime sync uses -- so there is one implementation of
        the Redis gallery pull. The gallery is empty at warm start, so
        the merge is a full pull. Redis entries carry the gallery TTL
        (ttl_seconds), so this recovers identities seen within the last
        TTL window: the cross-restart / post-DB-corruption path the DB
        pull missed on Jan-1 (DB wiped by corruption, pickle empty or
        stale -> cold gallery every run despite a fully maintained
        reid:gallery in Redis).
        """
        if not self.redis:
            return False
        try:
            self._sync_from_redis()
        except Exception as e:
            logger.error(f"Failed to load ReID state from Redis: {e}")
            return False
        if self.gallery_ids:
            logger.info(
                f"ReID state loaded from Redis. Total IDs: "
                f"{len(self.gallery_ids)}"
            )
            return True
        return False

    def _load_from_pickle(self) -> None:
        """Pickle gallery snapshot (startup default / fallback path)."""
        if not os.path.exists(self.persistence_path):
            return

        try:
            with open(self.persistence_path, 'rb') as f:
                state = pickle.load(f)
                with self._lock:
                    self.metadata_store = state.get("metadata_store", {})
                    self.local_to_global = state.get("local_to_global", {})
                    self.gallery_ids = state.get("gallery_ids", [])
                    self.gallery_matrix = state.get("gallery_matrix")
                    # Dim guard: a pickle from an older embedder (e.g. 64-dim
                    # vs the current 128-dim) would corrupt every subsequent
                    # dot product / vstack. Discard the gallery if its
                    # dimension doesn't match the configured embedding_dim.
                    if self.gallery_matrix is not None:
                        try:
                            self.gallery_matrix = np.asarray(self.gallery_matrix, dtype=np.float32)
                            if (self.gallery_matrix.ndim != 2
                                    or self.gallery_matrix.shape[1] != self.embedding_dim
                                    or len(self.gallery_ids) != self.gallery_matrix.shape[0]):
                                logger.warning(
                                    f"Discarding stale pickle ReID gallery: "
                                    f"matrix {self.gallery_matrix.shape} vs expected "
                                    f"(N, {self.embedding_dim}), ids={len(self.gallery_ids)}"
                                )
                                self._discard_gallery_locked()
                        except Exception:
                            self._discard_gallery_locked()
            logger.info(f"ReID state loaded from Pickle. Total IDs: {len(self.gallery_ids)}")
        except Exception as e:
            logger.error(f"Failed to load ReID state from pickle: {e}")

    def _discard_gallery_locked(self) -> None:
        """Drop the gallery AND the lookups that reference its IDs (caller
        holds self._lock). Leaving local_to_global/metadata_store behind
        keeps bindings to global IDs no longer present in gallery_ids."""
        self.gallery_matrix = None
        self.gallery_ids = []
        self.local_to_global = {}
        self.metadata_store = {}

    def _normalize(self, vector: np.ndarray) -> np.ndarray:
        # Canonicalize dtype: all gallery math and byte serialization assume
        # float32 (see ReIDEmbedder's autocast note).
        vector = np.asarray(vector, dtype=np.float32)
        norm = np.linalg.norm(vector)
        return vector / norm if norm > 1e-6 else vector

    def _deserialize_embedding(self, emb_bytes: bytes) -> Optional[np.ndarray]:
        """Decode a stored embedding according to the configured dim.

        Older GPU runs wrote float16 embeddings raw (128 fp16 = 256 bytes, which
        np.frombuffer(float32) misreads as 64 dims). Accept both: if the byte
        length matches embedding_dim as float16, decode it as such; otherwise
        decode float32 and let the dim guards reject genuine stale entries.
        Returns a normalized float32 vector, or None if unreadable/wrong dim.
        """
        if not emb_bytes:
            return None
        n = len(emb_bytes)
        try:
            if n == self.embedding_dim * 4:
                vec = np.frombuffer(emb_bytes, dtype=np.float32)
            elif n == self.embedding_dim * 2:
                vec = np.frombuffer(emb_bytes, dtype=np.float16)
            else:
                vec = np.frombuffer(emb_bytes, dtype=np.float32)
        except Exception:
            return None
        if vec.shape[0] != self.embedding_dim:
            return None
        return self._normalize(vec.astype(np.float32, copy=False))

    def get_global_id(self, feed_id: str, local_id: str) -> Optional[str]:
        with self._lock:
            return self.local_to_global.get(feed_id, {}).get(local_id)

    def update_active_tracks(self, feed_id: str, local_ids):
        """Declare simultaneous observations; old tracks may re-enter later."""
        with self._lock:
            ids = set(map(str, local_ids))
            if ids:
                self._active_local_ids[feed_id] = ids
            else:
                self._active_local_ids.pop(feed_id, None)
                self._last_touch_sync.pop(feed_id, None)

    def touch_identities(self, feed_id: str, local_ids):
        """Refresh observed identities locally; batch remote leases at <=1 Hz."""
        now = time.time()
        with self._lock:
            mapping = self.local_to_global.get(feed_id, {})
            observed = {lid: mapping[lid] for lid in map(str, local_ids) if lid in mapping}
            gids = set(observed.values())
            interval = min(1.0, max(0.01, self.ttl_seconds / 3.0))
            due = now - self._last_touch_sync.get(feed_id, float("-inf")) >= interval
            rows = []
            for gid in gids:
                if gid not in self.metadata_store or gid not in self.gallery_ids:
                    continue
                self.metadata_store[gid]["last_seen"] = now
                if due and self.redis and self.gallery_matrix is not None:
                    idx = self.gallery_ids.index(gid)
                    rows.append((gid, self.gallery_matrix[idx].astype(np.float32).tobytes(),
                                 self.metadata_store[gid].get("metadata", {}).get("class_name", "unknown")))
        if self.redis and rows and due:
            try:
                pipe = self.redis.pipeline()
                for gid, embedding, class_name in rows:
                    pipe.set(f"reid:emb:{gid}", embedding, ex=self.ttl_seconds)
                    pipe.hset(f"reid:meta:{gid}", mapping={"last_seen": str(now), "class_name": class_name})
                    pipe.expire(f"reid:meta:{gid}", self.ttl_seconds)
                pipe.hset(f"reid:map:{feed_id}", mapping=observed)
                pipe.expire(f"reid:map:{feed_id}", self.ttl_seconds)
                pipe.execute()
                with self._lock:
                    self._last_touch_sync[feed_id] = now
            except Exception as exc:
                logger.warning(f"ReID lease refresh failed: {exc}")

    def distinct_vehicle_count(self) -> int:
        """Number of distinct global vehicle identities currently tracked.

        This is the authoritative system-wide unique-vehicle count: a vehicle
        seen in multiple feeds shares a single global_id here, so the size is
        deduplicated across feeds (used by the KPI `total_flow`, audit #2).
        Bounded by TTL + max_gallery_size, so it reflects distinct vehicles
        within the retention window rather than all-time.
        """
        with self._lock:
            return len(self.gallery_ids)

    def match_only(self, embedding: np.ndarray) -> Optional[str]:
        embedding = self._normalize(embedding)
        with self._lock:
            if self.gallery_matrix is not None and len(self.gallery_ids) > 0:
                scores = np.dot(self.gallery_matrix, embedding)
                best_idx = np.argmax(scores)
                if scores[best_idx] > self.similarity_threshold:
                    return self.gallery_ids[best_idx]
        return None

    def match_or_register(self, feed_id: str, local_id: str, embedding: np.ndarray, metadata: dict, confidence: Optional[float] = None) -> str:
        embedding = self._normalize(np.asarray(embedding, dtype=np.float32))
        now = time.time()
        self._ensure_warm_started()

        # 0. In-memory local->global check FIRST (zero network).
        # This process already mapped this local_id this session, so we must
        # return from memory before any Redis round-trip. The previous ordering
        # did a Redis hget on EVERY call -- even for known tracks -- which, under
        # traffic load (many vehicles re-detected each frame), became a synchronous
        # Redis storm that pinned each inference worker to ~1-2 fps/feed and capped
        # the whole pipeline's detectable-frame rate well below ingestion. Known
        # tracks now resolve in-process; only genuinely new local_ids fall through
        # to Redis (step 1) for cross-worker sharing.
        with self._lock:
            if feed_id in self.local_to_global and local_id in self.local_to_global[feed_id]:
                global_id = self.local_to_global[feed_id][local_id]
                if global_id in self.metadata_store:
                    self.metadata_store[global_id]["last_seen"] = now
                    if self.gallery_matrix is not None and global_id in self.gallery_ids:
                        idx = self.gallery_ids.index(global_id)
                        self.gallery_matrix[idx] = self._normalize(
                            (1.0 - self.alpha) * self.gallery_matrix[idx] + self.alpha * embedding
                        )
                return global_id

        # 1. Redis Cache Check (fallback for tracks mapped in another worker)
        if self.redis:
            try:
                mapping_key = f"reid:map:{feed_id}"
                gid_bytes = self.redis.hget(mapping_key, local_id)
                if gid_bytes:
                    candidate = gid_bytes.decode('utf-8')
                    with self._lock:
                        active = self._active_local_ids.get(feed_id, set())
                        if any(lid != local_id and lid in active and gid == candidate
                               for lid, gid in self.local_to_global.get(feed_id, {}).items()):
                            gid_bytes = None
                if gid_bytes:
                    gid = gid_bytes.decode('utf-8')
                    self.redis.expire(mapping_key, self.ttl_seconds)
                    
                    # CRITICAL FIX: Update local state and centroid on cache hit
                    with self._lock:
                        if gid in self.metadata_store:
                            self.metadata_store[gid]["last_seen"] = now
                            if self.gallery_matrix is not None and gid in self.gallery_ids:
                                idx = self.gallery_ids.index(gid)
                                self.gallery_matrix[idx] = self._normalize(
                                    (1.0 - self.alpha) * self.gallery_matrix[idx] + self.alpha * embedding
                                )
                        if gid not in self.gallery_ids:
                            # Dim guard (same intent as the DB-load/full-sync
                            # 128 checks): a stale Redis entry from an old
                            # embedder (64-dim) would corrupt the gallery
                            # matrix shape and break every subsequent dot
                            # product. An empty gallery accepts any dim -- the
                            # first embedding establishes it (same convention
                            # as tracking.py's assoc path).
                            if (self.gallery_matrix is not None
                                    and embedding.shape[0] != self.gallery_matrix.shape[1]):
                                logger.warning(
                                    f"Skipping Redis cache hit for {gid}: "
                                    f"embedding dim {embedding.shape[0]} != gallery dim "
                                    f"{self.gallery_matrix.shape[1]}"
                                )
                                if feed_id not in self.local_to_global:
                                    self.local_to_global[feed_id] = {}
                                self.local_to_global[feed_id][local_id] = gid
                                return gid
                            row = embedding.reshape(1, -1)
                            self.gallery_matrix = row if self.gallery_matrix is None else np.vstack([self.gallery_matrix, row])
                            self.gallery_ids.append(gid)
                        if gid not in self.metadata_store:
                            self.metadata_store[gid] = {"last_seen": now, "metadata": metadata, "confidence": confidence}
                        # Mirror into in-memory map so subsequent frames skip Redis
                        if feed_id not in self.local_to_global:
                            self.local_to_global[feed_id] = {}
                        self.local_to_global[feed_id][local_id] = gid
                    return gid
            except Exception as e:
                logger.error(f"Redis ReID cache error: {e}")

        # Refresh before allocating or binding a new identity. Never retry after
        # installing the mapping: the cache fast path would skip publication.
        sync_due = False
        with self._lock:
            if self.redis and (now - self.last_full_sync_time >= self.full_sync_interval):
                self.last_full_sync_time = now
                self.last_sync_time = now
                sync_due = True
        if sync_due:
            self._sync_from_redis()

        # 2. Local Matching Logic
        global_id = None
        sync_emb = None
        new_reg = False
        
        with self._lock:
            # Check existing local mapping
            if feed_id in self.local_to_global and local_id in self.local_to_global[feed_id]:
                global_id = self.local_to_global[feed_id][local_id]
                if global_id in self.metadata_store:
                    self.metadata_store[global_id]["last_seen"] = now

            # Fallback to vector search (dimension guard)
            if not global_id and self.gallery_matrix is not None and len(self.gallery_ids) > 0 and self.gallery_matrix.shape[1] == embedding.shape[0]:
                scores = np.dot(self.gallery_matrix, embedding)
                active_ids = self._active_local_ids.get(feed_id, set())
                occupied = {gid for lid, gid in self.local_to_global.get(feed_id, {}).items()
                            if lid != local_id and lid in active_ids}
                for idx, gid in enumerate(self.gallery_ids):
                    if gid in occupied:
                        scores[idx] = -np.inf
                best_idx = np.argmax(scores)
                if scores[best_idx] > self.similarity_threshold:
                    global_id = self.gallery_ids[best_idx]
                    self._reid_matches += 1
                    self.metadata_store[global_id]["last_seen"] = now
                    # Update centroid
                    updated_emb = self._normalize((1.0 - self.alpha) * self.gallery_matrix[best_idx] + self.alpha * embedding)
                    self.gallery_matrix[best_idx] = updated_emb
                    sync_emb = updated_emb

            # Registration
            if not global_id:
                redis_available = False
                if self.redis:
                    try:
                        new_id_num = self.redis.incr(self.counter_key)
                        global_id = f"GLB_{new_id_num}"
                        redis_available = True
                    except Exception as e:
                        logger.warning(f"Redis INCR failed: {e}")
                
                if not global_id:
                    import uuid
                    global_id = f"GLB_{uuid.uuid4().hex[:12]}"
                
                # Update Local State
                if self.gallery_matrix is None:
                    self.gallery_matrix = embedding.reshape(1, -1)
                elif embedding.shape[0] != self.gallery_matrix.shape[1]:
                    # Dimension mismatch: the gallery was built with a different
                    # embedding_dim (e.g. a stale 64-dim pickle/Redis gallery vs
                    # the current 128-dim embedder). The old gallery is
                    # incompatible -- reset it so the new embedding establishes
                    # the dimension and the feed self-heals instead of crashing
                    # on vstack. This is the guard the search path (line ~444)
                    # already had; registration was missing it.
                    logger.warning(
                        f"ReID gallery dimension mismatch: gallery dim "
                        f"{self.gallery_matrix.shape[1]} != embedding dim "
                        f"{embedding.shape[0]}. Resetting gallery."
                    )
                    self.gallery_matrix = embedding.reshape(1, -1)
                    self.gallery_ids = []
                else:
                    self.gallery_matrix = np.vstack([self.gallery_matrix, embedding])
                
                self.gallery_ids.append(global_id)
                self.metadata_store[global_id] = {"last_seen": now, "metadata": metadata, "confidence": confidence}
                self._reid_regs += 1
                sync_emb = embedding
                new_reg = True
                self._last_redis_status = redis_available

            # Update mappings
            if feed_id not in self.local_to_global:
                self.local_to_global[feed_id] = {}
            self.local_to_global[feed_id][local_id] = global_id

        # 3. Publish the resolved identity outside the lock.

        if sync_emb is not None:
            if self.redis:
                try:
                    # If Redis was unavailable during ID generation, skip the push
                    if not new_reg or getattr(self, '_last_redis_status', True):
                        emb_bytes = sync_emb.astype(np.float32, copy=False).tobytes()
                        self.redis.set(f"reid:emb:{global_id}", emb_bytes, ex=self.ttl_seconds)
                        if not new_reg:
                            self.redis.publish("reid:update_identity", f"{global_id}|{emb_bytes.hex()}")
                        else:
                            self.redis.hset(f"reid:meta:{global_id}", mapping={
                                "last_seen": str(now),
                                "class_name": metadata.get("class_name", "unknown")
                            })
                            self.redis.rpush("reid:gallery", global_id)
                            self.redis.publish("reid:new_identity", global_id)
                except Exception as e:
                    logger.error(f"Redis sync error: {e}")

            if self.db_manager:
                self._persist_reid_identity(global_id, sync_emb, metadata, now)

        if self.redis:
            try:
                self.redis.hset(f"reid:map:{feed_id}", local_id, global_id)
            except Exception as e:
                logger.error(f"Failed to sync map to Redis: {e}")

        if now - self.last_cleanup_time > 60:
            self._cleanup(now)

        # ReID churn telemetry (throttled): expose match vs register so we can
        # distinguish re-registration of re-entering vehicles from genuinely new
        # ones. regs >> matches on a looped feed => threshold too strict / embed
        # unstable => re-record old vehicles as new global ids.
        if now - self._reid_last_log >= self._reid_log_period:
            self._reid_last_log = now
            logger.info(
                f"[ReID] gallery={len(self.gallery_ids)} "
                f"matches={self._reid_matches} regs={self._reid_regs} "
                f"threshold={self.similarity_threshold}"
            )

        return global_id

    def _listen_for_updates(self):
        if not self.redis: return
        while not self._stop_sub:
            pubsub = None
            try:
                # Audit M4 (2026-08-23): the pubsub object is created OUTSIDE the
                # retry loop's scope and closed in `finally`. Previously a fresh
                # pubsub() was created per reconnect attempt without closing the
                # old one — every Redis disconnect leaked a socket + subscription.
                pubsub = self.redis.pubsub()
                pubsub.subscribe("reid:new_identity", "reid:update_identity")
                logger.info("Subscribed to ReID sync channels.")

                for message in pubsub.listen():
                    if self._stop_sub: break
                    if message['type'] == 'message':
                        channel = message['channel'].decode('utf-8')
                        data = message['data'].decode('utf-8')
                        if channel == "reid:new_identity":
                            self._sync_single_id_from_redis(data)
                        elif channel == "reid:update_identity":
                            gid, emb_hex = data.split('|')
                            emb_bytes = bytes.fromhex(emb_hex)
                            self._update_single_id_from_redis(gid, emb_bytes)
            except Exception as e:
                if not self._stop_sub:
                    logger.error(f"ReID Pub/Sub disconnected: {e}. Retrying in 5s...")
                    time.sleep(5)
                else:
                    break
            finally:
                # Always release the socket, whether we exited by stop-flag,
                # exception, or clean listen() termination.
                try:
                    if pubsub is not None:
                        pubsub.close()
                except Exception:
                    pass

    def _update_single_id_from_redis(self, gid: str, emb_bytes: bytes):
        if not self.redis or not gid: return
        embedding = self._deserialize_embedding(emb_bytes)
        if embedding is None:
            logger.warning(
                f"Skipping ReID update for {gid}: stored embedding does not match "
                f"gallery dim {self.embedding_dim}"
            )
            return
        with self._lock:
            if gid in self.gallery_ids:
                idx = self.gallery_ids.index(gid)
                # Dim guard: a stale 64-dim gallery entry vs a 128-dim update
                # (or vice versa) would broadcast-fail on assignment. Skip
                # mismatched updates; the identity re-registers cleanly on the
                # next match_or_register cycle.
                if embedding.shape[0] != self.gallery_matrix.shape[1]:
                    logger.warning(
                        f"Skipping ReID update for {gid}: embedding dim "
                        f"{embedding.shape[0]} != gallery dim "
                        f"{self.gallery_matrix.shape[1]}"
                    )
                    return
                self.gallery_matrix[idx] = embedding
                logger.debug(f"Synced Updated ReID: {gid}")

    def _enforce_cap_locked(self):
        """Evict oldest last_seen beyond max_gallery_size. Caller holds the lock.

        The pub/sub path (_sync_single_id_from_redis) and the Redis cache-hit
        path append without checking the cap; _cleanup trims every 60s, but a
        burst between cleanups could otherwise grow the gallery matrix past
        the bound. O(n log n) sort, bounded by the cap.
        """
        overflow = len(self.gallery_ids) - self.max_gallery_size
        if overflow <= 0:
            return
        order = sorted(
            range(len(self.gallery_ids)),
            key=lambda i: self.metadata_store.get(self.gallery_ids[i], {}).get("last_seen", 0),
        )
        drop = set(order[:overflow])
        keep = [i for i in range(len(self.gallery_ids)) if i not in drop]
        dropped_ids = {self.gallery_ids[i] for i in drop}
        self.gallery_ids = [self.gallery_ids[i] for i in keep]
        self.gallery_matrix = self.gallery_matrix[keep] if self.gallery_matrix is not None else None
        self.metadata_store = {g: m for g, m in self.metadata_store.items() if g not in dropped_ids}
        current = set(self.gallery_ids)
        for feed_id in list(self.local_to_global.keys()):
            self.local_to_global[feed_id] = {
                lid: gid for lid, gid in self.local_to_global[feed_id].items() if gid in current
            }
            if not self.local_to_global[feed_id]:
                del self.local_to_global[feed_id]
        logger.info(f"ReID cap: evicted {len(dropped_ids)} oldest identities (gallery={len(self.gallery_ids)}/{self.max_gallery_size}).")

    def _sync_single_id_from_redis(self, gid: str):
        if not self.redis or not gid: return
        if gid in self.gallery_ids: return
        try:
            meta = self.redis.hgetall(f"reid:meta:{gid}")
            if not meta: return
            emb_bytes = self.redis.get(f"reid:emb:{gid}")
            if not emb_bytes: return
            embedding = self._deserialize_embedding(emb_bytes)
            if embedding is None:
                logger.warning(
                    f"Skipping Redis sync for {gid}: embedding dim does not match "
                    f"gallery dim {self.embedding_dim}"
                )
                return
            with self._lock:
                if gid not in self.gallery_ids:
                    # Dim guard: skip Redis entries whose embedding dim doesn't
                    # match the gallery matrix (stale 64-dim entry vs the
                    # current 128-dim gallery). Crashing here would take down
                    # the pub/sub listener for every mismatched id.
                    if (self.gallery_matrix is not None
                            and embedding.shape[0] != self.gallery_matrix.shape[1]):
                        logger.warning(
                            f"Skipping Redis sync for {gid}: embedding dim "
                            f"{embedding.shape[0]} != gallery dim "
                            f"{self.gallery_matrix.shape[1]}"
                        )
                        return
                    self.gallery_ids.append(gid)
                    if self.gallery_matrix is None:
                        self.gallery_matrix = embedding.reshape(1, -1)
                    else:
                        self.gallery_matrix = np.vstack([self.gallery_matrix, embedding])
                    self.metadata_store[gid] = {
                        "last_seen": float(meta.get(b"last_seen", time.time())),
                        "metadata": {"class_name": meta.get(b"class_name", b"unknown").decode('utf-8')}
                    }
                    # Pub/sub appends bypass _cleanup's 60s cadence; enforce
                    # the gallery cap here so a sync burst can't grow the
                    # matrix unbounded between cleanups.
                    self._enforce_cap_locked()
        except Exception as e:
            logger.error(f"Failed to sync single ReID {gid}: {e}")

    def _sync_from_redis(self):
        if not self.redis: return
        try:
            remote_ids = self.redis.lrange("reid:gallery", 0, -1)
            remote_ids = [rid.decode('utf-8') for rid in remote_ids]
            
            with self._lock:
                local_id_set = set(self.gallery_ids)
            
            new_ids = [rid for rid in remote_ids if rid not in local_id_set]
            # Cap the pull to the local gallery's remaining capacity. The Redis
            # index is trimmed to max_gallery_size on cleanup, but the local
            # gallery is trimmed to the SAME bound on its own TTL schedule, so
            # without this cap a full-sized remote list perpetually shows
            # ~max_gallery_size "new" ids and every full sync re-pulls them
            # (the 2001-identity bursts observed in backend_services.log).
            capacity = self.max_gallery_size - len(local_id_set)
            if capacity <= 0:
                return
            new_ids = new_ids[:capacity]
            if not new_ids: return
            
            # Batched fetch: ONE pipeline round-trip for every missing id
            # instead of 2 sequential round-trips (hgetall + get) per id.
            # Previously a full-sized pull cost ~2N round-trips (the observed
            # ~100k round-trips/run). Network stays outside the lock; the merge
            # below takes it once and vstacks once (was: one full-matrix copy
            # per id, O(N^2) per sync).
            try:
                pipe = self.redis.pipeline()
                for gid in new_ids:
                    pipe.hgetall(f"reid:meta:{gid}")
                    pipe.get(f"reid:emb:{gid}")
                results = pipe.execute()
            except Exception as e:
                logger.error(f"Redis sync error: {e}")
                return
            fetched = []
            for i, gid in enumerate(new_ids):
                meta = results[2 * i]
                emb_bytes = results[2 * i + 1]
                if not meta or not emb_bytes:
                    continue
                try:
                    embedding = self._deserialize_embedding(emb_bytes)
                    # Filter mismatched dimensions (stale embedder output)
                    if embedding is None:
                        continue
                except Exception:
                    continue
                fetched.append((gid, embedding, meta))
            if not fetched:
                return
            logger.info(f"Syncing {len(fetched)} new identities from Redis.")
            with self._lock:
                known = set(self.gallery_ids)
                new_rows = []
                for gid, embedding, meta in fetched:
                    if gid in known:
                        continue
                    # Dim guard: skip Redis entries whose embedding dim doesn't
                    # match the gallery matrix (stale 64-dim gallery vs the
                    # current 128-dim embedder). Crashing here on vstack would
                    # take down the full sync for every mismatched id.
                    if (self.gallery_matrix is not None
                            and embedding.shape[0] != self.gallery_matrix.shape[1]):
                        logger.warning(
                            f"Skipping Redis batch sync for {gid}: embedding dim "
                            f"{embedding.shape[0]} != gallery dim "
                            f"{self.gallery_matrix.shape[1]}"
                        )
                        continue
                    known.add(gid)
                    self.gallery_ids.append(gid)
                    new_rows.append(embedding)
                    self.metadata_store[gid] = {
                        "last_seen": float(meta.get(b"last_seen", time.time())),
                        "metadata": {"class_name": meta.get(b"class_name", b"unknown").decode('utf-8')}
                    }
                if new_rows:
                    batch = np.vstack(new_rows)
                    if self.gallery_matrix is None:
                        self.gallery_matrix = batch
                    else:
                        self.gallery_matrix = np.vstack([self.gallery_matrix, batch])
        except Exception as e:
            logger.error(f"Redis sync error: {e}")

    def _cleanup(self, now: float):
        with self._lock:
            self.last_cleanup_time = now
            keep_indices = []
            expired_gids = set()
            for idx, gid in enumerate(self.gallery_ids):
                last_seen = self.metadata_store.get(gid, {}).get("last_seen", 0)
                if now - last_seen <= self.ttl_seconds:
                    keep_indices.append(idx)
                else:
                    expired_gids.add(gid)
                    if gid in self.metadata_store:
                        del self.metadata_store[gid]
            if len(keep_indices) > self.max_gallery_size:
                keep_indices.sort(key=lambda i: self.metadata_store[self.gallery_ids[i]]["last_seen"], reverse=True)
                indices_to_remove = keep_indices[self.max_gallery_size:]
                keep_indices = keep_indices[:self.max_gallery_size]
                for i in indices_to_remove:
                    gid = self.gallery_ids[i]
                    expired_gids.add(gid)
                    if gid in self.metadata_store:
                        del self.metadata_store[gid]
            if len(keep_indices) < len(self.gallery_ids):
                self.gallery_ids = [self.gallery_ids[i] for i in keep_indices]
                if self.gallery_ids:
                    self.gallery_matrix = self.gallery_matrix[keep_indices]
                else:
                    self.gallery_matrix = None
                
                # Prune using O(1) set lookups
                current_gids = set(self.gallery_ids)
                for feed_id in list(self.local_to_global.keys()):
                    self.local_to_global[feed_id] = {
                        lid: gid for lid, gid in self.local_to_global[feed_id].items() 
                        if gid in current_gids
                    }
                    if not self.local_to_global[feed_id]:
                        del self.local_to_global[feed_id]

                self.metadata_store = {gid: meta for gid, meta in self.metadata_store.items() if gid in current_gids}
                logger.info(f"ReID Cleanup: Removed {len(expired_gids)} vehicles.")

        if self.redis:
            try:
                # Keep the Redis index aligned with the LOCAL gallery bound.
                # It was max_gallery_size*2, which guaranteed the remote list
                # always exceeded what any instance can hold, so every full
                # sync saw ~1000+ permanent "new" ids (sync-storm root cause).
                self.redis.ltrim("reid:gallery", -self.max_gallery_size, -1)
            except Exception as e:
                logger.error(f"Failed to trim Redis gallery: {e}")

        # Only designated owner process saves pickle during cleanup;
        # workers query Redis/DB and avoid periodic disk churn.
        if not self.db_manager and self.is_owner:
            self.save_state()

        # Gallery-bound prune of the PERSISTED reid_identities table. Goes
        # through the single-writer db_writes queue when Redis is up (workers
        # must not write SQLite directly -- multi-process writes corrupted
        # vehicle.db on the Nov-12 run); direct call only for a db_manager-
        # backed, non-Redis manager (same fallback rule as
        # _persist_reid_identity).
        if self.reid_cfg.get("db_prune_enabled", True):
            prune = {
                "keep": int(self.reid_cfg.get("db_prune_keep", 5000)),
                "max_age_seconds": float(self.ttl_seconds),
            }
            try:
                if self.redis:
                    self.redis.rpush("q:db_writes", pickle.dumps({"type": "prune_reid_identities", "data": prune}))
                elif self.db_manager is not None:
                    self.db_manager.prune_reid_identities(**prune)
            except Exception as e:
                logger.warning(f"ReID DB prune dispatch failed: {e}")
