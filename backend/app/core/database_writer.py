import logging
import queue
import signal
import threading
import time
import os
from collections import Counter
from typing import Any, Dict, List

from app.utils.database import DatabaseManager, DatabaseError

logger = logging.getLogger("app.core.database_writer")

# Maximum consecutive DB failures before circuit-breaker trips
_MAX_CONSECUTIVE_FAILURES = 50
# Maximum items to re-enqueue per failure (prevents queue oscillation)
_MAX_REENQUEUE = 500
# Maximum write attempts per queue item before it is permanently dropped.
# A permanently broken DB must not turn into an infinite re-enqueue loop
# (constant ERROR log spam + unbounded queue growth).
_MAX_ITEM_ATTEMPTS = 5
# Drain timeout in seconds during graceful shutdown
_DRAIN_TIMEOUT = 5.0
# Minimum batch accumulation window (seconds) for write amplification reduction
_BATCH_ACCUMULATE_WINDOW = 0.05


def database_writer_process(
    config: Dict[str, Any],
    db_queue: Any,
    stop_event: Any,
    heartbeat: Any,
):
    """Process dedicated to writing data to the database.
    Handles vehicle_data (primary), safety_alert, identified_vehicle,
    feed_metrics, track_summary, movement, negative_sample, safety_event,
    feed_health, weather_observation, and reid_identity message types.
    Validates all
    items, re-enqueues on transient failures, drains the queue on shutdown,
    and includes a circuit-breaker for persistent DB outages.
    """

    batch_size = config.get("database", {}).get("batch_size", 100)
    retention_days = config.get("database", {}).get("retention_days", 7)
    max_attempts = config.get("database", {}).get("connection_retries", 6)

    def signal_handler(signum, frame):
        logger.info("Database writer received termination signal.")
        stop_event.set()

    signal.signal(signal.SIGTERM, signal_handler)
    signal.signal(signal.SIGINT, signal_handler)

    # Stale-state guard: a previous instance may have been SIGKILLed before
    # clearing its stop key (the notebook kill path leaves RedisEvent SET --
    # a fresh writer would immediately "gracefully" exit and DB writes would
    # silently stop). Clear it at boot: only THIS process's own teardown (or
    # the parent's explicit stop) may set it.
    try:
        stop_event.clear()
        logger.info("Database writer stop event cleared for fresh start.")
    except Exception as e:
        logger.warning(f"Could not clear stop event at boot: {e}")

    def _stop_requested() -> bool:
        """True when the stop event is set OR Redis is unreachable.

        RedisEvent.is_set() raises ConnectionError once the Redis server is
        gone (notebook teardown kills redis before this process exits). The
        loop condition must treat that as 'stop' so the finally-block drain
        still runs, instead of escaping to the outer handler as
        'Fatal error in database writer process' with a full traceback.
        """
        try:
            return stop_event.is_set()
        except Exception as e:
            logger.warning(f"Stop-event check failed (Redis unreachable: {e}); treating as stop and draining queue.")
            return True

    db_manager = None
    consecutive_failures = 0
    circuit_trip_count = 0

    for attempt in range(1, max_attempts + 1):
        try:
            db_manager = DatabaseManager(config)
            logger.info("Database writer process started and connected to DB.")
            break
        except Exception as e:
            wait_time = min(2 ** attempt, 32)
            logger.warning(f"DB connection attempt {attempt}/{max_attempts} failed: {e}. Retrying in {wait_time}s...")
            time.sleep(wait_time)
    else:
        logger.error(f"Database writer: all {max_attempts} DB connection attempts exhausted. Exiting.")
        return

    last_metrics_log = time.time()
    # Proactive DB rotation state (single-writer process only). Interval
    # comes from database.rotation_interval_minutes; <= 0 disables (the
    # sentinel documented on DatabaseConfig -- never "unlimited").
    rotation_interval_seconds = float(
        ((config.get("database", {}) or {}).get("rotation_interval_minutes", 0) or 0)
    ) * 60.0
    last_rotation = time.time()
    # Boot marker: proves the knob was READ at startup (deploy-state claims
    # need a boot line, not just a clean git tree -- the first rotation
    # otherwise doesn't show up until the interval elapses).
    if rotation_interval_seconds > 0:
        logger.info(
            f"Periodic DB maintenance enabled: every {rotation_interval_seconds / 60.0:.0f} "
            "min (database.rotation_interval_minutes; durable snapshot or in-place VACUUM, "
            "live inode never swapped)."
        )
    else:
        logger.info(
            "Periodic DB maintenance disabled (database.rotation_interval_minutes <= 0)."
        )

    def prune_worker():
        """Background thread to prune old data without blocking the main loop."""
        last_prune = 0.0
        while not _stop_requested():
            try:
                # Check every 10 seconds to remain responsive to stop_event
                time.sleep(10)
                now = time.time()
                if now - last_prune >= 3600:
                    if _stop_requested():
                        break
                    # AUDIT FIX (2026-08-24): `with DatabaseManager(config)` raised
                    # AttributeError (no context-manager protocol), caught by the
                    # broad except below — hourly background pruning NEVER ran and
                    # vehicle_tracks grew unbounded between restarts. Instantiate
                    # directly; close() releases the engines.
                    prune_db = DatabaseManager(config)
                    try:
                        pruned = prune_db.prune_old_data(retention_days=retention_days)
                        if pruned:
                            logger.info(f"Background prune: removed {pruned} old records.")
                    finally:
                        # close() is async; from this worker thread run it to
                        # completion on a fresh loop instead of leaving an
                        # unawaited coroutine (engines never disposed).
                        import asyncio as _asyncio
                        try:
                            _loop = _asyncio.get_event_loop()
                            if _loop.is_running():
                                _loop.create_task(prune_db.close())
                            else:
                                _loop.run_until_complete(prune_db.close())
                        except RuntimeError:
                            _asyncio.run(prune_db.close())
                    last_prune = now
            except Exception as e:
                logger.error(f"Background prune failed: {e}")

    prune_thread = threading.Thread(target=prune_worker, daemon=True)
    prune_thread.start()

    try:
        while not _stop_requested():
            try:
                if heartbeat:
                    heartbeat.value = (time.time(), os.getpid())

                items: List[Dict] = []
                try:
                    first_item = db_queue.get(timeout=0.1)
                    items.append(first_item)
                except queue.Empty:
                    continue

                batch_deadline = time.time() + _BATCH_ACCUMULATE_WINDOW
                while len(items) < batch_size:
                    remaining = batch_deadline - time.time()
                    if remaining <= 0:
                        break
                    try:
                        item = db_queue.get(timeout=remaining)
                        items.append(item)
                    except queue.Empty:
                        break

                valid_items = []
                malformed_count = 0
                for item in items:
                    if isinstance(item, dict) and "type" in item:
                        valid_items.append(item)
                    else:
                        malformed_count += 1
                        logger.warning(f"Discarding malformed db_queue item (type={type(item).__name__}): {item!r}")

                if malformed_count:
                    logger.warning(f"Discarded {malformed_count} malformed items in this batch.")

                vehicle_batch = [it for it in valid_items if it["type"] == "vehicle_data"]
                alert_items = [it for it in valid_items if it["type"] == "safety_alert"]
                identified_batch = [it for it in valid_items if it["type"] == "identified_vehicle"]
                
                failed_items = []

                if vehicle_batch:
                    try:
                        rows = db_manager.save_vehicle_data_batch(vehicle_batch)
                        logger.debug(f"Wrote {rows} vehicle tracks to DB.")
                    except (DatabaseError, Exception) as e:
                        logger.error(f"Failed to write {len(vehicle_batch)} vehicle records: {e}")
                        failed_items.extend(vehicle_batch)

                if alert_items:
                    alert_data = []
                    malformed_alerts = 0
                    for it in alert_items:
                        if "data" in it:
                            alert_data.append(it["data"])
                        else:
                            malformed_alerts += 1
                            logger.warning(f"Malformed safety alert missing 'data' key: {it!r}")
                            failed_items.append(it)
                    if alert_data:
                        try:
                            db_manager.insert_alerts_batch(alert_data)
                        except (DatabaseError, Exception) as e:
                            logger.error(f"Failed to write {len(alert_data)} alerts: {e}")
                            failed_items.extend(it for it in alert_items if "data" in it)
                    if malformed_alerts:
                        logger.warning(f"Discarded {malformed_alerts} malformed alerts in this batch.")

                if identified_batch:
                    try:
                        rows = db_manager.upsert_identified_vehicles_batch(identified_batch)
                        logger.debug(f"Upserted {rows} identified vehicles to DB.")
                    except (DatabaseError, Exception) as e:
                        logger.error(f"Failed to upsert {len(identified_batch)} identified vehicles: {e}")
                        failed_items.extend(identified_batch)

                feed_metrics_batch = [it for it in valid_items if it["type"] == "feed_metrics"]
                if feed_metrics_batch:
                    metrics_data = []
                    malformed_metrics = 0
                    for it in feed_metrics_batch:
                        if "data" in it:
                            metrics_data.append(it["data"])
                        else:
                            malformed_metrics += 1
                            logger.warning(f"Malformed feed_metrics missing 'data' key: {it!r}")
                            failed_items.append(it)
                    if metrics_data:
                        try:
                            rows = db_manager.save_feed_metrics_batch(metrics_data)
                            logger.debug(f"Wrote {rows} feed metrics to DB.")
                        except (DatabaseError, Exception) as e:
                            logger.error(f"Failed to write {len(metrics_data)} feed metrics: {e}")
                            failed_items.extend(it for it in feed_metrics_batch if "data" in it)
                    if malformed_metrics:
                        logger.warning(f"Discarded {malformed_metrics} malformed feed_metrics in this batch.")

                # Data-expansion streams (2026-12): track lifecycle summaries,
                # raw safety events, feed-health snapshots and weather
                # observations all ride the same single-writer queue so only
                # this process ever touches SQLite.
                track_summary_batch = [
                    it["data"] for it in valid_items
                    if it["type"] == "track_summary" and isinstance(it.get("data"), dict)
                ]
                safety_event_batch = [
                    it["data"] for it in valid_items
                    if it["type"] == "safety_event" and isinstance(it.get("data"), dict)
                ]
                movement_batch = [
                    it["data"] for it in valid_items
                    if it["type"] == "movement" and isinstance(it.get("data"), dict)
                ]
                negative_sample_batch = [
                    it["data"] for it in valid_items
                    if it["type"] == "negative_sample" and isinstance(it.get("data"), dict)
                ]
                feed_health_batch = [
                    it["data"] for it in valid_items
                    if it["type"] == "feed_health" and isinstance(it.get("data"), dict)
                ]
                weather_batch = [
                    it["data"] for it in valid_items
                    if it["type"] == "weather_observation" and isinstance(it.get("data"), dict)
                ]
                if movement_batch:
                    try:
                        rows = db_manager.save_movements_batch(movement_batch)
                        logger.debug(f"Wrote {rows} turning movements to DB.")
                    except (DatabaseError, Exception) as e:
                        logger.error(f"Failed to write {len(movement_batch)} movements: {e}")
                        failed_items.extend(
                            it for it in valid_items
                            if it["type"] == "movement" and isinstance(it.get("data"), dict)
                        )
                if negative_sample_batch:
                    try:
                        rows = db_manager.insert_negative_samples_batch(negative_sample_batch)
                        logger.debug(f"Wrote {rows} hard-negative samples to DB.")
                    except (DatabaseError, Exception) as e:
                        logger.error(f"Failed to write {len(negative_sample_batch)} negative samples: {e}")
                        failed_items.extend(
                            it for it in valid_items
                            if it["type"] == "negative_sample" and isinstance(it.get("data"), dict)
                        )
                if track_summary_batch:
                    try:
                        db_manager.save_track_summaries_batch(track_summary_batch)
                    except (DatabaseError, Exception) as e:
                        logger.error(f"Failed to write {len(track_summary_batch)} track summaries: {e}")
                        failed_items.extend(
                            it for it in valid_items
                            if it["type"] == "track_summary" and isinstance(it.get("data"), dict)
                        )
                # These three streams never raise by contract, but an
                # unexpected escape (e.g. a bug in the write helpers) must
                # not abort the whole batch iteration and silently drop the
                # remaining types -- match the track-summary path: log,
                # re-enqueue, let the bounded retry below handle it.
                if safety_event_batch:
                    try:
                        rows = db_manager.insert_safety_events_batch(safety_event_batch)
                        if rows == 0:
                            logger.warning("Safety event batch wrote 0 rows (schema error?)")
                    except (DatabaseError, Exception) as e:
                        logger.error(f"Failed to write {len(safety_event_batch)} safety events: {e}")
                        failed_items.extend(
                            it for it in valid_items
                            if it["type"] == "safety_event" and isinstance(it.get("data"), dict)
                        )
                if feed_health_batch:
                    try:
                        db_manager.insert_feed_health_batch(feed_health_batch)
                    except (DatabaseError, Exception) as e:
                        logger.error(f"Failed to write {len(feed_health_batch)} feed health rows: {e}")
                        failed_items.extend(
                            it for it in valid_items
                            if it["type"] == "feed_health" and isinstance(it.get("data"), dict)
                        )
                if weather_batch:
                    try:
                        for obs in weather_batch:
                            db_manager.insert_weather_observation(obs)
                    except (DatabaseError, Exception) as e:
                        logger.error(f"Failed to write {len(weather_batch)} weather observations: {e}")
                        failed_items.extend(
                            it for it in valid_items
                            if it["type"] == "weather_observation" and isinstance(it.get("data"), dict)
                        )

                reid_batch = [it for it in valid_items if it["type"] == "reid_identity"]
                saved_reid = 0
                reid_failed = 0
                if reid_batch:
                    for it in reid_batch:
                        try:
                            # save_reid_identity returns False (it does NOT
                            # raise) when the write fails internally -- the
                            # old code counted that as a saved identity, so a
                            # wiped/recovering DB silently "saved" zero rows
                            # while the summary claimed success. Honor the
                            # return value and re-enqueue real failures like
                            # every other stream.
                            if db_manager.save_reid_identity(**it["data"]):
                                saved_reid += 1
                            else:
                                reid_failed += 1
                                failed_items.append(it)
                        except Exception as e:
                            logger.error(f"Failed to save ReID identity {it.get('data', {}).get('global_id')}: {e}")
                            failed_items.append(it)
                    if saved_reid or reid_failed:
                        logger.info(
                            f"ReID identities: saved={saved_reid} "
                            f"failed={reid_failed} (batch of {len(reid_batch)})"
                        )

                # Gallery-bound prune of the reid_identities table, dispatched
                # by GlobalReIDManager._cleanup through this queue so only
                # this single writer touches SQLite.
                prune_batch = [it for it in valid_items if it["type"] == "prune_reid_identities"]
                for it in prune_batch:
                    try:
                        db_manager.prune_reid_identities(**it.get("data", {}))
                    except Exception as e:
                        logger.error(f"Failed to prune reid_identities: {e}")
                        failed_items.append(it)

                if failed_items:
                    # Bound per-item retries: with a permanently broken DB,
                    # unbounded re-enqueue turns every failure into log spam
                    # and unbounded queue growth. Items that exhausted their
                    # attempts are dropped here.
                    # EXCEPTION -- systemic outage: while failures are
                    # CONSECUTIVE (the DB is down / recovering, not a few bad
                    # items), per-item attempts are FROZEN. The Dec-15 run
                    # burned every queued item's 5 attempts within seconds of
                    # the corruption and dropped 66 batches of perfectly good
                    # data BEFORE the circuit breaker's first 30s pause -- the
                    # outage, not the data, was what needed to recover.
                    # Item-specific failures don't produce consecutive failing
                    # batches (the rest of each batch succeeds, resetting the
                    # counter), so they still age out exactly as before.
                    systemic_outage = consecutive_failures > 0
                    bounded = []
                    attempts_dropped = 0
                    for item in failed_items:
                        if isinstance(item, dict) and not systemic_outage:
                            item["_attempts"] = item.get("_attempts", 0) + 1
                            if item["_attempts"] >= _MAX_ITEM_ATTEMPTS:
                                attempts_dropped += 1
                                continue
                        bounded.append(item)
                    if attempts_dropped:
                        logger.warning(
                            f"Dropping {attempts_dropped} items after {_MAX_ITEM_ATTEMPTS} "
                            "failed write attempts each (DB not recovering)."
                        )
                    failed_items = bounded
                    dropped_count = len(failed_items) - _MAX_REENQUEUE
                    if dropped_count > 0:
                        logger.warning(f"Failure batch size ({len(failed_items)}) exceeds _MAX_REENQUEUE. Permanently dropping {dropped_count} items.")
                    re_enqueued = 0
                    for item in failed_items[:_MAX_REENQUEUE]:
                        try:
                            db_queue.put_nowait(item)
                            re_enqueued += 1
                        except queue.Full:
                            logger.warning(f"Queue full during re-enqueue. Dropped {len(failed_items) - re_enqueued} items.")
                            break
                    if re_enqueued:
                        logger.info(f"Re-enqueued {re_enqueued} failed items.")

                if failed_items:
                    consecutive_failures += 1
                    if consecutive_failures >= _MAX_CONSECUTIVE_FAILURES:
                        circuit_trip_count += 1
                        pause_duration = min(30 * (2 ** (circuit_trip_count - 1)), 300)
                        logger.critical(f"Circuit-breaker tripped (trip #{circuit_trip_count}) after {consecutive_failures} consecutive failures. Pausing {pause_duration}s before retry.")
                        time.sleep(pause_duration)
                        consecutive_failures = 0
                else:
                    consecutive_failures = 0
                    # circuit_trip_count is NOT reset on success to preserve progressive backoff

                now = time.time()
                total = len(valid_items)
                if total > 0 and (now - last_metrics_log > 30.0):
                    try:
                        q_depth = db_queue.qsize()
                    except (NotImplementedError, Exception):
                        q_depth = "unknown"
                    logger.info(f"Batch summary (30s): {total} items processed (vehicles={len(vehicle_batch)}, alerts={len(alert_items)}, identified={len(identified_batch)}, feed_metrics={len(feed_metrics_batch)}, track_summaries={len(track_summary_batch)}, movements={len(movement_batch)}, negative_samples={len(negative_sample_batch)}, safety_events={len(safety_event_batch)}, reid_identities={len(reid_batch)}, reid_saved={saved_reid}, reid_failed={reid_failed}, failures={len(failed_items)}), queue_depth={q_depth}")
                    last_metrics_log = now

                # Periodic DB maintenance: refresh the durable snapshot (or
                # VACUUM in place) -- never swaps the live inode, so writes from
                # processes that hold their own connections to the live file are
                # never dropped. Skipped while the previous batch had failures
                # -- a sick DB heals via corruption recovery first. Must never
                # abort the writer loop.
                if (
                    rotation_interval_seconds > 0
                    and not failed_items
                    and (now - last_rotation) >= rotation_interval_seconds
                ):
                    try:
                        if db_manager.rotate_database():
                            last_rotation = now
                    except Exception as e:
                        logger.warning(f"Periodic DB maintenance errored: {e}")

            except Exception as e:
                logger.error(f"Error in database writer loop: {e}", exc_info=True)
                time.sleep(1)

    except Exception as e:
        logger.error(f"Fatal error in database writer process: {e}", exc_info=True)
    finally:
        drain_start = time.time()
        drained = 0
        while (time.time() - drain_start) < _DRAIN_TIMEOUT:
            try:
                item = db_queue.get_nowait()
                if isinstance(item, dict):
                    try:
                        msg_type = item.get("type")
                        if msg_type == "vehicle_data":
                            db_manager.save_vehicle_data_batch([item])
                        elif msg_type == "safety_alert":
                            if "data" in item:
                                db_manager.insert_alerts_batch([item["data"]])
                            else:
                                logger.warning(f"Malformed alert during drain: {item!r}")
                        elif msg_type == "identified_vehicle":
                            db_manager.upsert_identified_vehicles_batch([item])
                        elif msg_type == "feed_metrics":
                            if "data" in item:
                                db_manager.save_feed_metrics_batch([item["data"]])
                        elif msg_type == "reid_identity":
                            db_manager.save_reid_identity(**item["data"])
                        elif msg_type == "prune_reid_identities":
                            db_manager.prune_reid_identities(**item.get("data", {}))
                        elif msg_type == "track_summary":
                            db_manager.save_track_summaries_batch([item["data"]])
                        elif msg_type == "movement":
                            db_manager.save_movements_batch([item["data"]])
                        elif msg_type == "negative_sample":
                            db_manager.insert_negative_samples_batch([item["data"]])
                        elif msg_type == "safety_event":
                            db_manager.insert_safety_events_batch([item["data"]])
                        elif msg_type == "feed_health":
                            db_manager.insert_feed_health_batch([item["data"]])
                        elif msg_type == "weather_observation":
                            db_manager.insert_weather_observation(item["data"])
                        drained += 1
                    except Exception as e:
                        logger.critical(f"Critical data loss during drain for {msg_type}: {e}. Item: {item!r}")
                else:
                    logger.warning(f"Skipping malformed drain item: {item!r}")
            except queue.Empty:
                break

        if drained:
            logger.info(f"Drained {drained} items during shutdown.")

        if prune_thread:
            prune_thread.join(timeout=1.0)

        if db_manager:
            try:
                pruned = db_manager.prune_old_data(retention_days=retention_days)
                if pruned:
                    logger.info(f"Final prune: removed {pruned} old records.")
            except Exception as e:
                logger.error(f"Final prune failed: {e}")
            # close() is a COROUTINE (disposes the async SQLAlchemy engines).
            # Calling it bare created the coroutine and dropped it — engines
            # were never disposed and every restart leaked the pool. The prune
            # worker above already runs it via asyncio.run; mirror that.
            try:
                import asyncio as _aio
                _aio.run(db_manager.close())
            except Exception as e:
                logger.error(f"Error closing database manager: {e}")

        logger.info("Database writer process terminated.")
