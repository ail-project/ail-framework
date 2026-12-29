#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Publish live AIL audit events from Kvrocks on a dedicated ZeroMQ socket."""

import logging
import logging.config
import os
import signal
import sys
from threading import Event

import redis
import zmq

sys.path.append(os.environ['AIL_BIN'])
##################################
# Import Project packages
##################################
from lib import ail_audit as audit
from lib import ail_logger
from lib.ConfigLoader import ConfigLoader

logger = logging.getLogger(__name__)
TOPIC = 'ail_json_audit'


def publish(db, publisher, stop):
    """Start at the current tail, retaining the cursor across temporary read failures."""
    cursor = None
    while not stop.is_set():
        try:
            if cursor is None:
                # A fixed ID avoids losing events between timed-out XREAD calls.
                latest = db.xrevrange('audit:events', count=1)
                cursor = latest[0][0] if latest else b'0-0'
                logger.info('Listening for new AIL audit events')
            streams = db.xread({'audit:events': cursor}, count=100, block=1000)
        except redis.RedisError as error:
            logger.warning('Audit stream unavailable (%s), retrying', type(error).__name__)
            stop.wait(2)
            continue

        if not streams:
            continue
        for stream_id, fields in streams[0][1]:
            if stop.is_set():
                return
            cursor = stream_id
            event = audit.decode_entry(stream_id, fields)
            if event is None:
                continue
            try:
                if not event.get('ail_uuid'):
                    raise ValueError('Missing AIL UUID')
                publisher.send_string(f'{TOPIC} {audit.encode_event(event)}')
            except (TypeError, ValueError, RecursionError):
                logger.error('Invalid audit event at stream ID %s', event['id'])


def main():
    config = ConfigLoader()
    if not audit.ENABLED or not config.get_config_boolean('Audit_ZMQ', 'enabled'):
        return 0

    logging.config.dictConfig(ail_logger.get_config(name='flask'))
    stop = Event()

    def shutdown(signum, frame):
        stop.set()

    for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(signum, shutdown)

    # Decode each entry separately so one corrupt payload cannot block the stream.
    with config.get_db_conn('Kvrocks_Audit', decode_responses=False) as db, zmq.Context() as context:
        with context.socket(zmq.PUB) as publisher:
            publisher.linger = 0
            try:
                publisher.bind(config.get_config_str('Audit_ZMQ', 'bind'))
                publish(db, publisher, stop)
            except zmq.ZMQError as error:
                logger.error('Audit publisher failed (%s)', zmq.strerror(error.errno))
                return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
