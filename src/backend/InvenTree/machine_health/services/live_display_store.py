"""Isolated Redis primary: guarded CAS, expiring payload, longer-lived order fence and connection leases.

No Django cache alias, pickle, KEYS scan, pub/sub history, automatic retry or startup IO.
Even reads require the current target marker. The marker is pre-enrolled outside the app's writable prefix.
"""

import os
import re
from functools import lru_cache

from .live_display_contract import (
    MAX_AGE_MS,
    Conflict,
    Unavailable,
    digest,
    document,
    pack,
)

MARKER = 'aimms:display:v1:target'
PREFIX = 'aimms:display:v1:data:'
_GUARD = """
if redis.call('GET',KEYS[1]) ~= ARGV[1] or redis.call('PTTL',KEYS[1]) ~= -1 then
  return redis.error_reply('DISPLAY_TARGET_UNVERIFIED')
end
local t=redis.call('TIME'); local now=t[1]*1000+math.floor(t[2]/1000)
"""
_WRITE = (
    _GUARD
    + """
-- For each enrolled edge: fixed-width plant instant + zero-padded int64, never a Lua double.
-- Inspect ALL targets before modifying any of them. Equality cannot renew either TTL.
local pending={}
for i=2,#KEYS,2 do
  local j=2+((i-2)/2)*7
  local order, fingerprint, stamp=ARGV[j],ARGV[j+1],ARGV[j+2]
  local observed,expires,fence=tonumber(ARGV[j+3]),tonumber(ARGV[j+4]),tonumber(ARGV[j+5])
  if observed>now then return -2 end
  local old=redis.call('GET',KEYS[i]); local payload=redis.call('GET',KEYS[i+1])
  if (not old and payload) or (old and (#old~=174 or redis.call('PTTL',KEYS[i])<0)) or
     (payload and redis.call('PTTL',KEYS[i+1])<0) then return redis.error_reply('DISPLAY_STATE_INVALID') end
  if old and string.sub(old,1,46)==order and string.sub(old,47,110)~=fingerprint then return -1 end
  if expires>now and (not old or order>string.sub(old,1,46)) then
    -- Redis scripts do not roll back earlier commands on a later ACL failure (Redis 7+).
    if not redis.acl_check_cmd('SET',KEYS[i],order..fingerprint..stamp,'PXAT',ARGV[j+5]) or
       not redis.acl_check_cmd('SET',KEYS[i+1],ARGV[j+6],'PXAT',ARGV[j+4]) then
      return redis.error_reply('DISPLAY_TARGET_UNVERIFIED')
    end
    table.insert(pending,{i,order..fingerprint..stamp,fence,ARGV[j+6],expires})
  end
end
for _,p in ipairs(pending) do
  redis.call('SET',KEYS[p[1]],p[2],'PXAT',p[3]); redis.call('SET',KEYS[p[1]+1],p[4],'PXAT',p[5])
end
return #pending
"""
)
_READ = (
    _GUARD
    + """
local ret={}
for i=2,#KEYS,2 do
  local mark=redis.call('GET',KEYS[i]); local body=redis.call('GET',KEYS[i+1]);
  if (not mark and body) or (mark and (#mark~=174 or redis.call('PTTL',KEYS[i])<0)) or
     (body and redis.call('PTTL',KEYS[i+1])<0) then return redis.error_reply('DISPLAY_STATE_INVALID') end
  table.insert(ret,{mark or false,body or false,redis.call('PTTL',KEYS[i+1])})
end
return {now, ret}
"""
)
_LEASE = (
    _GUARD
    + """
local mode,token=ARGV[2],ARGV[3]
for i=2,3 do redis.call('ZREMRANGEBYSCORE',KEYS[i],'-inf',now) end
if mode=='release' then for i=2,3 do redis.call('ZREM',KEYS[i],token) end; return 1 end
if mode=='renew' then
  if not redis.call('ZSCORE',KEYS[2],token) or not redis.call('ZSCORE',KEYS[3],token) then return 0 end
elseif mode=='acquire' then
  if redis.call('ZCARD',KEYS[2])>=2 or redis.call('ZCARD',KEYS[3])>=32 then return 0 end
else return 0 end
for i=2,3 do redis.call('ZADD',KEYS[i],now+15000,token); redis.call('PEXPIRE',KEYS[i],16000) end
return 1
"""
)


class LatestStore:
    def __init__(self, client, username, marker, purpose):
        self.pool = client.connection_pool
        self.purpose = purpose
        self.username = username.encode('utf-8')
        self.marker = marker

    def _call(self, script, keys, args):
        # One physical connection. No retry/reconnect between target verification and operation.
        conn = None
        try:
            conn = self.pool.get_connection()

            def command(*argv):
                conn.send_command(*argv, check_health=False)
                return conn.read_response()

            role = command('ROLE')
            if (
                not role
                or role[0] != b'master'
                or command('ACL', 'WHOAMI') != self.username
                or b'cluster_enabled:0' not in command('INFO', 'cluster').splitlines()
                or b'maxmemory_policy:noeviction'
                not in command('INFO', 'memory').splitlines()
            ):
                raise Unavailable('unverified Redis role, principal or eviction policy')
            return command(
                'EVAL', script, len(keys) + 1, MARKER, *keys, self.marker, *args
            )
        except Exception:
            if conn is not None:
                conn.disconnect()
            raise Unavailable('latest store unavailable') from None
        finally:
            if conn is not None:
                self.pool.release(conn)

    @staticmethod
    def _keys(subject):
        return (PREFIX + subject + ':mark', PREFIX + subject + ':sample')

    def write(self, changes):
        if self.purpose != 'WRITER':
            raise Unavailable('wrong display target role')
        keys, args = [], []
        for c in changes:
            keys.extend(self._keys(c.key))
            body = pack(c.sample)
            args.extend(
                (
                    c.order,
                    digest([c.key, c.stamp, c.sample]),
                    c.stamp,
                    c.observed_ms,
                    c.expires_ms,
                    c.observed_ms + MAX_AGE_MS + 60000,
                    body,
                )
            )
        n = self._call(_WRITE, keys, args)
        if n in (-1, -2):
            raise Conflict('contradictory tuple or future clock')

    def read(self, subjects):
        if self.purpose != 'READER':
            raise Unavailable('wrong display target role')
        keys = [key for s in subjects for key in self._keys(s)]
        now, cells = self._call(_READ, keys, [])
        if len(cells) != len(subjects):
            raise Unavailable('incomplete read')
        rows = []
        for subject, (mark, body, ttl) in zip(subjects, cells, strict=True):
            if mark is None:
                rows.append(('MISSING', None, None))
            else:
                stamp = mark[110:].decode('ascii')
                if body is None:
                    rows.append(('STALE', stamp, None))
                else:
                    sample = document(body)
                    if digest([subject, stamp, sample]).encode('ascii') != mark[46:110]:
                        raise Unavailable('unbound sample')
                    expires = (
                        sample.get('expires_ms') if isinstance(sample, dict) else None
                    )
                    if (
                        type(expires) is not int
                        or ttl < 0
                        or ttl > MAX_AGE_MS
                        or now + ttl > expires + 1
                    ):
                        raise Unavailable('invalid sample lifetime')
                    if expires <= now:
                        rows.append(('STALE', stamp, None))
                        continue
                    rows.append(('FRESH', stamp, sample))
        return rows

    def lease(self, actor_pk, token, operation):
        if self.purpose != 'READER':
            raise Unavailable('wrong display target role')
        return (
            self._call(
                _LEASE,
                [PREFIX + f'leases:user:{actor_pk}', PREFIX + 'leases:all'],
                [operation, token],
            )
            == 1
        )


@lru_cache(maxsize=2)
def _client(host, port, username, password, marker, purpose):
    from redis import Redis
    from redis.backoff import NoBackoff
    from redis.retry import Retry

    client = Redis(
        host=host,
        port=port,
        db=0,
        username=username,
        password=password,
        ssl=True,
        ssl_cert_reqs='required',
        ssl_check_hostname=True,
        decode_responses=False,
        protocol=2,
        socket_connect_timeout=1,
        socket_timeout=1,
        max_connections=40,
        retry=Retry(NoBackoff(), 0),
    )
    return LatestStore(client, username, marker, purpose)


def configured_store(purpose):
    """No fallback to an app/cache/broker default; credentials are resolved only on admitted calls."""

    def setting(k):
        return os.environ.get('AIMMS_LIVE_DISPLAY_REDIS_' + k, '')

    if purpose not in ('WRITER', 'READER'):
        raise Unavailable('unknown display role')
    host, port, marker = (setting(k) for k in ('HOST', 'PORT', 'MARKER'))
    writer, reader = setting('WRITER_USER'), setting('READER_USER')
    if writer == reader or not all(
        re.fullmatch(r'[A-Za-z0-9_.-]{1,64}', u) and u != 'default'
        for u in (writer, reader)
    ):
        raise Unavailable('dedicated display roles required')
    user = writer if purpose == 'WRITER' else reader
    password = setting(purpose + '_PASSWORD')
    if (
        not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9.-]{0,252}', host)
        or not re.fullmatch(r'[0-9]{1,5}', port)
        or not 1 <= int(port) <= 65535
        or not user
        or user == 'default'
        or not password
        or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,128}', marker)
    ):
        raise Unavailable('dedicated display target not configured')
    return _client(host, int(port), user, password, marker, purpose)
