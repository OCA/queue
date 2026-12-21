# Copyright (c) 2015-2016 ACSONE SA/NV (<http://acsone.eu>)
# Copyright 2015-2016 Camptocamp SA
# License LGPL-3.0 or later (http://www.gnu.org/licenses/lgpl.html)
"""
What is the job runner?
-----------------------
The job runner is the main process managing the dispatch of delayed jobs to
available Odoo workers

How does it work?
-----------------

* It starts as a thread in the Odoo main process or as a new worker
* It receives postgres NOTIFY messages each time jobs are
  added or updated in the queue_job table.
* It maintains an in-memory priority queue of jobs that
  is populated from the queue_job tables in all databases.
* It does not run jobs itself, but asks Odoo to run them through an
  anonymous ``/queue_job/runjob`` HTTP request.
"""

import fnmatch
import logging
import os
import selectors
import threading
import time
from collections import deque
from contextlib import closing, contextmanager

import psycopg2
import requests
from psycopg2.extensions import ISOLATION_LEVEL_AUTOCOMMIT

import odoo
from odoo.tools import config

from . import metrics, queue_job_config
from .channels import ENQUEUED, NOT_DONE, RELOAD_PAYLOAD, ChannelConfig, ChannelManager

SELECT_TIMEOUT = 60
ERROR_RECOVERY_DELAY = 5
PG_ADVISORY_LOCK_ID = 2293787760715711918

_logger = logging.getLogger(__name__)

select = selectors.DefaultSelector


class MasterElectionLost(Exception):
    pass


# Unfortunately, it is not possible to extend the Odoo
# server command line arguments, so we resort to environment variables
# to configure the runner (channels mostly).
#
# On the other hand, the odoo configuration file can be extended at will,
# so we check it in addition to the environment variables.


def _max_capacity() -> int:
    """Maximum number of jobs running at the same time across all databases

    It comes from the ``ODOO_QUEUE_JOB_MAX_CAPACITY`` environment
    variable, then ``max_capacity`` in the ``[queue_job]`` section of the
    configuration file.

    If none is configured, the max capacity defaults to 1.
    An explicit value of 0 means no job is dispatched at all.
    """
    value = os.environ.get("ODOO_QUEUE_JOB_MAX_CAPACITY") or queue_job_config.get(
        "max_capacity"
    )
    if value:
        return int(value)
    return 1


def _db_max_capacity() -> str:
    return (
        os.environ.get("ODOO_QUEUE_JOB_DB_MAX_CAPACITY")
        or queue_job_config.get("db_max_capacity")
        or ""
    )


def parse_db_max_capacity(spec):
    """Parse a per-database max capacity configuration string

    The string is a comma-separated list of ``pattern:capacity`` items, where
    ``pattern`` matches database names with fnmatch wildcards.

    The first matching pattern wins, so specific patterns must be first in the
    string.

    A single integer is applied to all databases, as a shorthand for
    ``*:capacity``.

    >>> parse_db_max_capacity('prod_*:20,staging:2,*:5')
    [('prod_*', 20), ('staging', 2), ('*', 5)]
    >>> parse_db_max_capacity('8')
    [('*', 8)]
    >>> parse_db_max_capacity('')
    []
    >>> parse_db_max_capacity(None)
    []
    """
    rules = []
    if not spec:
        return rules
    for item in spec.replace("\n", ",").split(","):
        item = item.strip()
        if not item:
            continue
        pattern, sep, capacity = item.rpartition(":")
        if not sep:
            pattern = "*"
        try:
            rules.append((pattern.strip(), int(capacity)))
        except ValueError as ex:
            raise ValueError(f"Invalid db max capacity {spec}: {capacity}") from ex
    return rules


def db_max_capacity_for(db_name, rules, default=None):
    """Max capacity of a database, first match wins

    >>> rules = parse_db_max_capacity('prod_*:20,staging:2,*:5')
    >>> db_max_capacity_for('prod_foo', rules)
    20
    >>> db_max_capacity_for('staging', rules)
    2
    >>> db_max_capacity_for('dev', rules)
    5
    >>> db_max_capacity_for('dev', [], default=7)
    7
    """
    for pattern, capacity in rules:
        if fnmatch.fnmatch(db_name, pattern):
            return capacity
    return default


def _channels():
    return os.environ.get("ODOO_QUEUE_JOB_CHANNELS") or queue_job_config.get("channels")


def _odoo_now():
    # important: this must return the same as postgresql
    # EXTRACT(EPOCH FROM TIMESTAMP dt)
    return time.time()


def _connection_info_for(db_name):
    db_or_uri, connection_info = odoo.sql_db.connection_info_for(db_name)

    for p in ("host", "port", "user", "password"):
        cfg = os.environ.get(
            f"ODOO_QUEUE_JOB_JOBRUNNER_DB_{p.upper()}"
        ) or queue_job_config.get("jobrunner_db_" + p)

        if cfg:
            connection_info[p] = cfg

    return connection_info


def _metrics_config() -> tuple[str, int | None]:
    listen_address = (
        os.environ.get("ODOO_QUEUE_JOB_METRICS_LISTEN_ADDRESS")
        or queue_job_config.get("metrics_listen_address")
        or "127.0.0.1"
    )
    port = os.environ.get("ODOO_QUEUE_JOB_METRICS_PORT") or queue_job_config.get(
        "metrics_port"
    )
    return listen_address, int(port) if port else None


def _async_http_get(scheme, host, port, user, password, db_name, job_uuid):
    # TODO: better way to HTTP GET asynchronously (grequest, ...)?
    #       if this was python3 I would be doing this with
    #       asyncio, aiohttp and aiopg
    def urlopen():
        url = f"{scheme}://{host}:{port}/queue_job/runjob?db={db_name}&job_uuid={job_uuid}"
        # pylint: disable=except-pass
        try:
            auth = None
            if user:
                auth = (user, password)
            # we are not interested in the result, so we set a short timeout
            # but not too short so we trap and log hard configuration errors
            response = requests.get(url, timeout=1, auth=auth)

            # raise_for_status will result in either nothing, a Client Error
            # for HTTP Response codes between 400 and 500 or a Server Error
            # for codes between 500 and 600
            response.raise_for_status()
        except requests.Timeout:
            # A timeout is a normal behaviour, it shouldn't be logged as an exception
            pass
        except Exception:
            _logger.exception("exception in GET %s", url)

    thread = threading.Thread(target=urlopen)
    thread.daemon = True
    thread.start()


class Database:
    def __init__(self, db_name):
        self.db_name = db_name
        connection_info = _connection_info_for(db_name)
        self.conn = psycopg2.connect(**connection_info)
        try:
            self.conn.set_isolation_level(ISOLATION_LEVEL_AUTOCOMMIT)
            self.has_queue_job = self._has_queue_job()
            self.has_channel_config_columns = False
            if self.has_queue_job:
                self._acquire_master_lock()
                self._initialize()
                self.has_channel_config_columns = self._has_channel_config_columns()
        except BaseException:
            self.close()
            raise

    def close(self):
        # pylint: disable=except-pass
        # if close fail for any reason, it's either because it's already closed
        # and we don't care, or for any reason but anyway it will be closed on
        # del
        try:
            self.conn.close()
        except Exception:
            pass
        self.conn = None

    def _acquire_master_lock(self):
        """Acquire the master runner lock or raise MasterElectionLost"""
        with closing(self.conn.cursor()) as cr:
            cr.execute("SELECT pg_try_advisory_lock(%s)", (PG_ADVISORY_LOCK_ID,))
            if not cr.fetchone()[0]:
                msg = f"could not acquire master runner lock on {self.db_name}"
                raise MasterElectionLost(msg)

    def _has_queue_job(self):
        with closing(self.conn.cursor()) as cr:
            cr.execute(
                "SELECT 1 FROM pg_tables WHERE tablename=%s", ("ir_module_module",)
            )
            if not cr.fetchone():
                _logger.debug("%s doesn't seem to be an odoo db", self.db_name)
                return False
            cr.execute(
                "SELECT 1 FROM ir_module_module WHERE name=%s AND state=%s",
                ("queue_job", "installed"),
            )
            if not cr.fetchone():
                _logger.debug("queue_job is not installed for db %s", self.db_name)
                return False
            cr.execute(
                """SELECT COUNT(1)
                FROM information_schema.triggers
                WHERE event_object_table = %s
                AND trigger_name = %s""",
                ("queue_job", "queue_job_notify"),
            )
            if cr.fetchone()[0] != 3:  # INSERT, DELETE, UPDATE
                _logger.error(
                    "queue_job_notify trigger is missing in db %s", self.db_name
                )
                return False
            return True

    def _initialize(self):
        with closing(self.conn.cursor()) as cr:
            cr.execute("LISTEN queue_job")

    def _has_channel_config_columns(self):
        with closing(self.conn.cursor()) as cr:
            cr.execute(
                """
                SELECT count(*)
                FROM information_schema.columns
                WHERE table_name = %s
                AND column_name IN (
                    'capacity',
                    'sequential',
                    'throttle',
                    'paused',
                    'capacity_default',
                    'sequential_default'
                )
                """,
                ("queue_job_channel",),
            )
            return cr.fetchone()[0] == 6

    def load_channels_config(self):
        """Return the channels configuration stored in the database"""
        if not self.has_channel_config_columns:
            return None
        with closing(self.conn.cursor()) as cr:
            cr.execute(
                "SELECT complete_name, "
                "COALESCE(capacity, 0), "
                "COALESCE(sequential, false), "
                "COALESCE(throttle, 0), "
                "COALESCE(paused, false), "
                "COALESCE(capacity_default, 0), "
                "COALESCE(sequential_default, false) "
                "FROM queue_job_channel "
            )
            rows = cr.fetchall()
            configs = [
                ChannelConfig(
                    name=name,
                    capacity=capacity,
                    sequential=sequential,
                    throttle=throttle,
                    paused=paused,
                    capacity_default=capacity_default,
                    sequential_default=sequential_default,
                )
                for (
                    name,
                    capacity,
                    sequential,
                    throttle,
                    paused,
                    capacity_default,
                    sequential_default,
                ) in rows
            ]
            return configs

    @contextmanager
    def select_jobs(self, where, args):
        # pylint: disable=sql-injection
        # the checker thinks we are injecting values but we are not, we are
        # adding the where conditions, values are added later properly with
        # parameters
        query = (
            "SELECT channel, uuid, id as seq, date_created, "
            "priority, EXTRACT(EPOCH FROM eta), state "
            f"FROM queue_job WHERE {where}"
        )
        with closing(self.conn.cursor("select_jobs", withhold=True)) as cr:
            cr.execute(query, args)
            yield cr

    def keep_alive(self):
        query = "SELECT 1"
        with closing(self.conn.cursor()) as cr:
            cr.execute(query)

    def set_job_enqueued(self, uuid):
        with closing(self.conn.cursor()) as cr:
            cr.execute(
                "UPDATE queue_job SET state=%s, "
                "date_enqueued=date_trunc('seconds', "
                "                         now() at time zone 'utc') "
                "WHERE uuid=%s",
                (ENQUEUED, uuid),
            )

    def _query_requeue_dead_jobs(self):
        return """
            UPDATE
                queue_job
            SET
                state=(
                    CASE
                        WHEN
                            max_retries IS NOT NULL AND
                            max_retries != 0 AND -- infinite retries if max_retries is 0
                            retry IS NOT NULL AND
                            retry>max_retries
                        THEN 'failed'
                        ELSE 'pending'
                    END),
                retry=(
                    CASE
                        WHEN state='started'
                        THEN COALESCE(retry,0)+1 ELSE retry
                    END),
                exc_name=(
                    CASE
                        WHEN
                            max_retries IS NOT NULL AND
                            max_retries != 0 AND -- infinite retries if max_retries is 0
                            retry IS NOT NULL AND
                            retry>max_retries
                        THEN 'JobFoundDead'
                        ELSE exc_name
                    END),
                exc_info=(
                    CASE
                        WHEN
                            max_retries IS NOT NULL AND
                            max_retries != 0 AND -- infinite retries if max_retries is 0
                            retry IS NOT NULL AND
                            retry>max_retries
                        THEN 'Job found dead after too many retries'
                        ELSE exc_info
                    END)
            WHERE
                state IN ('enqueued','started')
                AND date_enqueued < (now() AT TIME ZONE 'utc' - INTERVAL '10 sec')
                AND (
                    id in (
                        SELECT
                            queue_job_id
                        FROM
                            queue_job_lock
                        WHERE
                            queue_job_lock.queue_job_id = queue_job.id
                        FOR NO KEY UPDATE SKIP LOCKED
                    )
                    OR NOT EXISTS (
                        SELECT
                            1
                        FROM
                            queue_job_lock
                        WHERE
                            queue_job_lock.queue_job_id = queue_job.id
                    )
                )
            RETURNING uuid
            """

    def requeue_dead_jobs(self):
        """
        Set started and enqueued jobs but not locked to pending

        A job is locked when it's being executed
        When a job is killed, it releases the lock

        If the number of retries exceeds the number of max retries,
        the job is set as 'failed' with the error 'JobFoundDead'.

        Adding a buffer on 'date_enqueued' to check
        that it has been enqueued for more than 10sec.
        This prevents from requeuing jobs before they are actually started.

        When Odoo shuts down normally, it waits for running jobs to finish.
        However, when the Odoo server crashes or is otherwise force-stopped,
        running jobs are interrupted while the runner has no chance to know
        they have been aborted.

        This also handles orphaned jobs (enqueued but never started, no lock).
        This edge case occurs when the runner marks a job as 'enqueued'
        but the HTTP request to start the job never reaches the Odoo server
        (e.g., due to server shutdown/crash between setting enqueued and
        the controller receiving the request).
        """

        with closing(self.conn.cursor()) as cr:
            query = self._query_requeue_dead_jobs()

            cr.execute(query)

            for (uuid,) in cr.fetchall():
                _logger.warning("Re-queued dead job with uuid: %s", uuid)
                metrics.dead_jobs_requeued_total.labels(db=metrics.db_label(self.db_name)).inc()


class QueueJobRunner:
    def __init__(
        self,
        scheme="http",
        host="localhost",
        port=8069,
        user=None,
        password=None,
        channel_config_string=None,
        max_capacity=None,
        db_max_capacity=None,
    ):
        self.scheme = scheme
        self.host = host
        self.port = port
        self.user = user
        self.password = password

        if channel_config_string is None:
            channel_config_string = _channels()

        self._server_wide_channel_manager = None
        if channel_config_string:
            channel_manager = ChannelManager()
            channel_manager.simple_configure(channel_config_string)
            self._server_wide_channel_manager = channel_manager
            self._server_wide_channel_manager.register_metrics(db_name=None)
            # max_capacity is always equal to the root channel in server-wide
            # configuration
            max_capacity = channel_manager.get_channel_by_name("root").capacity

        if max_capacity is None:
            max_capacity = _max_capacity()
        self.max_capacity = max(0, max_capacity)

        if db_max_capacity is None:
            db_max_capacity = _db_max_capacity()
        self.db_max_capacity_rules = parse_db_max_capacity(db_max_capacity)

        self._channel_manager_by_db = {}
        self._channel_managers = []

        self._round_robin_offset = 0

        self.db_by_name = {}
        self._stop = False
        self._stop_event = threading.Event()
        self._stop_pipe = os.pipe()
        self._metrics_server = None

    def __del__(self):
        # pylint: disable=except-pass
        try:
            os.close(self._stop_pipe[0])
        except OSError:
            pass
        try:
            os.close(self._stop_pipe[1])
        except OSError:
            pass

    @classmethod
    def from_environ_or_config(cls):
        scheme = os.environ.get("ODOO_QUEUE_JOB_SCHEME") or queue_job_config.get(
            "scheme"
        )
        host = (
            os.environ.get("ODOO_QUEUE_JOB_HOST")
            or queue_job_config.get("host")
            or config["http_interface"]
        )
        port = (
            os.environ.get("ODOO_QUEUE_JOB_PORT")
            or queue_job_config.get("port")
            or config["http_port"]
        )
        user = os.environ.get("ODOO_QUEUE_JOB_HTTP_AUTH_USER") or queue_job_config.get(
            "http_auth_user"
        )
        password = os.environ.get(
            "ODOO_QUEUE_JOB_HTTP_AUTH_PASSWORD"
        ) or queue_job_config.get("http_auth_password")
        runner = cls(
            scheme=scheme or "http",
            host=host or "localhost",
            port=port or 8069,
            user=user,
            password=password,
        )
        return runner

    def get_db_names(self):
        if config["db_name"]:
            db_names = config["db_name"].split(",")
        else:
            db_names = odoo.service.db.list_dbs(True)
        return db_names

    def close_databases(self, remove_jobs=True):
        for db_name, db in self.db_by_name.items():
            try:
                if remove_jobs:
                    self._channel_manager_by_db[db_name].remove_db(db_name)
                db.close()
            except Exception:
                _logger.warning("error closing database %s", db_name, exc_info=True)
        self.db_by_name = {}
        self._channel_manager_by_db = {}
        self._channel_managers = []

    @staticmethod
    def _create_paused_root_channel_manager(db_name=None):
        """Create a channel manager with a single root and paused channel

        It is used when the channels configuration cannot be used because
        of a misconfiguration or because a database schema is outdated.
        """
        channel_manager = ChannelManager()
        channel_manager.configure(
            [ChannelConfig(name="root", capacity=0, paused=True)], db_name=db_name
        )
        return channel_manager

    def _build_channel_manager(self, db):
        """Build and configure the channel manager of a database"""
        db_max = max(
            0,
            db_max_capacity_for(
                db.db_name, self.db_max_capacity_rules, default=self.max_capacity
            ),
        )

        channels_config = db.load_channels_config()
        if channels_config is None:
            # database not updated to the proper schema,
            # no job execution until it is properly upgraded
            _logger.error(
                "database %s schema is outdated, -u queue_job required", db.db_name
            )
            return self._create_paused_root_channel_manager(db_name=db.db_name)

        root_config = next(
            (config for config in channels_config if config.name == "root"), None
        )
        if root_config is None:
            root_config = ChannelConfig("root")
            channels_config.insert(0, root_config)

        if not db_max:
            # if a database is set at 0, it does not run any jobs, pause it
            root_config.paused = True
        elif not root_config.capacity:
            root_config.capacity = db_max
        else:
            root_config.capacity = min(root_config.capacity, db_max)

        channel_manager = ChannelManager()
        try:
            channel_manager.configure(channels_config, db_name=db.db_name)
        except ValueError:
            # A bad channel configuration on a single database
            # (e.g. sequential with a capacity != 1) should not
            # break other databases, use a paused root channel
            # instead. If the configuration is corrected on the DB,
            # the next reload should rebuild the channel manager.
            _logger.warning(
                "invalid channel configuration for db %s, pausing until resolution",
                db.db_name,
                exc_info=True,
            )
            return self._create_paused_root_channel_manager(db_name=db.db_name)
        return channel_manager

    def _register_db_server_wide(self, db):
        """Register the server-wide channel manager for a DB and reload its jobs"""
        db_name = db.db_name
        channel_manager = self._server_wide_channel_manager
        self._channel_manager_by_db[db_name] = channel_manager
        self._channel_managers = [self._server_wide_channel_manager]
        self._notify_existing_jobs(db, channel_manager)

    def _configure_db(self, db):
        """Build the channel manager for a database and reload its jobs"""
        db_name = db.db_name
        channel_manager = self._build_channel_manager(db)
        if db_name in self._channel_manager_by_db:
            self._channel_manager_by_db[db_name].unregister_metrics(db_name)
        self._channel_manager_by_db[db_name] = channel_manager
        self._channel_managers = list(self._channel_manager_by_db.values())
        self._notify_existing_jobs(db, channel_manager)
        _logger.info("channels configuration loaded for db %s", db_name)
        channel_manager.register_metrics(db_name)

    def _notify_existing_jobs(self, db, channel_manager):
        with db.select_jobs("state in %s", (NOT_DONE,)) as cr:
            for job_data in cr:
                channel_manager.notify(db.db_name, *job_data)

    def initialize_databases(self):
        for db_name in sorted(self.get_db_names()):
            # sorting is important to avoid deadlocks in acquiring the master lock
            db = Database(db_name)
            if db.has_queue_job:
                self.db_by_name[db_name] = db
                if self._server_wide_channel_manager:
                    self._register_db_server_wide(db)
                else:
                    self._configure_db(db)
                _logger.info("queue job runner ready for db %s", db_name)
            else:
                db.close()

    def initialize_metrics_server(self):
        metrics_listen_address, metrics_port = _metrics_config()
        if metrics_listen_address and metrics_port:
            self._metrics_server = metrics.make_metrics_server(
                metrics_listen_address, metrics_port
            )
            _logger.info(
                "jobrunner metrics served on http://%s:%d/metrics",
                metrics_listen_address,
                metrics_port,
            )
        else:
            self._metrics_server = None
            _logger.info("jobrunner metrics server not configured")

    def shutdown_metrics_server(self):
        if not self._metrics_server:
            return
        self._metrics_server.server_close()
        self._metrics_server = None

    def requeue_dead_jobs(self):
        for db in self.db_by_name.values():
            if db.has_queue_job:
                db.requeue_dead_jobs()

    def _all_running_count(self) -> int:
        return sum(
            channel_manager.running_count for channel_manager in self._channel_managers
        )

    def _dispatch_job(self, job):
        _logger.info("asking Odoo to run job %s on db %s", job.uuid, job.db_name)
        self.db_by_name[job.db_name].set_job_enqueued(job.uuid)
        metrics.jobs_scheduled_total.labels(db=metrics.db_label(job.db_name)).inc()
        _async_http_get(
            self.scheme,
            self.host,
            self.port,
            self.user,
            self.password,
            job.db_name,
            job.uuid,
        )

    def _round_robin_jobs(self, channel_managers, now):
        managers_count = len(channel_managers)
        # Ensure the channel managers are ordered in way that all have
        # equal chances to enqueue jobs. The manager that was last last
        # time will be first the next time and so on.
        job_generators = deque(
            (
                # store the actual position of the channel manager in the channel
                # managers list
                index % managers_count,
                channel_managers[index % managers_count].get_jobs_to_run(now),
            )
            for index in range(
                self._round_robin_offset, self._round_robin_offset + managers_count
            )
        )
        while job_generators:
            index, job_generator = job_generators.popleft()
            job = next(job_generator, None)
            if job is None:
                # generator exhausted for this tick, remove from the deque
                # it will come back next time
                continue
            job_generators.append((index, job_generator))
            self._round_robin_offset = index + 1
            yield job

    def run_jobs(self):
        channel_managers = self._channel_managers
        if not channel_managers:
            return

        jobs = self._round_robin_jobs(channel_managers, _odoo_now())
        while not self._stop:
            if self._all_running_count() >= self.max_capacity:
                _logger.debug(
                    "max capacity of %s reached, waiting for capacity",
                    self.max_capacity,
                )
                return
            job = next(jobs, None)
            if job is None:
                return
            self._dispatch_job(job)

    def process_notifications(self):
        reload_db_names = set()
        for db in self.db_by_name.values():
            if not db.conn.notifies:
                # If there are no activity in the queue_job table it seems that
                # tcp keepalives are not sent (in that very specific scenario),
                # causing some intermediaries (such as haproxy) to close the
                # connection, making the jobrunner to restart on a socket error
                db.keep_alive()
            while db.conn.notifies:
                if self._stop:
                    break
                notification = db.conn.notifies.pop()
                payload = notification.payload
                if payload == RELOAD_PAYLOAD and not self._server_wide_channel_manager:
                    reload_db_names.add(db.db_name)
                    continue

                uuid = payload
                channel_manager = self._channel_manager_by_db[db.db_name]
                with db.select_jobs("uuid = %s", (uuid,)) as cr:
                    job_datas = cr.fetchone()
                    if job_datas:
                        channel_manager.notify(db.db_name, *job_datas)
                    else:
                        channel_manager.remove_job(uuid)

        for db_name in reload_db_names:
            self._configure_db(self.db_by_name[db_name])

    def next_wakeup_time(self):
        # A wake-up time of 0 does not mean to wake immediately, but to stop
        # until we get new notifications (practically, set a SELECT_TIMEOUT,
        # and wait for notifications). Wake-ups of more than 0 are used to
        # dispatch jobs with ETA, as these will not notify anything when they
        # actually have to start.
        # So when getting the next wake-up time, we find the first channel
        # manager with ETA jobs (a wake-up time more than 0), and if none,
        # a wake-up time of zero is returned to go back to the select waiting
        # for notifications.
        wakeup_times = [
            wakeup_time
            for channel_manager in self._channel_managers
            if (wakeup_time := channel_manager.get_wakeup_time())
        ]
        return min(wakeup_times, default=0)

    def wait_notification(self):
        for db in self.db_by_name.values():
            if db.conn.notifies:
                # something is going on in the queue, no need to wait
                return
        # wait for something to happen in the queue_job tables
        # we'll select() on database connections and the stop pipe
        conns = [db.conn for db in self.db_by_name.values()]
        conns.append(self._stop_pipe[0])
        if self._metrics_server:
            conns.append(self._metrics_server.fileno())
        # look if the channels specify a wakeup time
        wakeup_time = self.next_wakeup_time()
        if not wakeup_time:
            # this could very well be no timeout at all, because
            # any activity in the job queue will wake us up, but
            # let's have a timeout anyway, just to be safe
            timeout = SELECT_TIMEOUT
        else:
            timeout = wakeup_time - _odoo_now()
        # wait for a notification or a timeout;
        # if timeout is negative (ie wakeup time in the past),
        # do not wait; this should rarely happen
        # because of how get_wakeup_time is designed; actually
        # if timeout remains a large negative number, it is most
        # probably a bug
        _logger.debug("select() timeout: %.2f sec", timeout)
        if timeout > 0:
            if conns and not self._stop:
                with select() as sel:
                    for conn in conns:
                        sel.register(conn, selectors.EVENT_READ)
                    events = sel.select(timeout=timeout)
                    for key, _mask in events:
                        if key.fileobj == self._stop_pipe[0]:
                            # stop-pipe is not a conn so doesn't need poll()
                            continue
                        elif (
                            self._metrics_server
                            and key.fileobj == self._metrics_server.fileno()
                        ):
                            # TODO: Room for improvement? handle_request does a
                            # select() which is redundant here because we know
                            # the socket is ready. _handle_request_noblock()
                            # seems better suited but is not public.
                            self._metrics_server.handle_request()
                        else:
                            # db conn
                            key.fileobj.poll()

    def sleep(self, seconds):
        """Wait for ``seconds``, or less if :meth:`stop` is called meanwhile.

        A plain ``time.sleep`` would hold the thread, and so the server
        shutdown that joins it, for up to the whole delay.
        """
        self._stop_event.wait(seconds)

    def stop(self):
        _logger.info("graceful stop requested")
        self._stop = True
        self._stop_event.set()
        # wakeup the select() in wait_notification
        os.write(self._stop_pipe[1], b".")

    def run(self):
        _logger.info("starting")
        while not self._stop:
            # outer loop does exception recovery
            try:
                # shutdown metrics server if one exists, because if we loose
                # the leader election, we don't want it to listen and never respond
                self.shutdown_metrics_server()
                _logger.debug("initializing database connections")
                # TODO: how to detect new databases or databases
                #       on which queue_job is installed after server start?
                self.initialize_databases()
                _logger.info("database connections ready")
                # at this point we have acquired the leader lock, so we can
                # start the metrics server
                self.initialize_metrics_server()
                # inner loop does the normal processing
                while not self._stop:
                    self.requeue_dead_jobs()
                    self.process_notifications()
                    self.run_jobs()
                    self.wait_notification()
            except KeyboardInterrupt:
                self.stop()
            except InterruptedError:
                # Interrupted system call, i.e. KeyboardInterrupt during select
                self.stop()
            except MasterElectionLost as e:
                _logger.debug(
                    "master election lost: %s, sleeping %ds and retrying",
                    e,
                    ERROR_RECOVERY_DELAY,
                )
                self.close_databases()
                self.sleep(ERROR_RECOVERY_DELAY)
            except Exception:
                _logger.exception(
                    "exception: sleeping %ds and retrying", ERROR_RECOVERY_DELAY
                )
                self.close_databases()
                self.sleep(ERROR_RECOVERY_DELAY)
        self.close_databases(remove_jobs=False)
        _logger.info("stopped")
