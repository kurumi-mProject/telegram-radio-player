"""Station-local YouTube catalogs; the playback queue remains a list of URLs."""
from collections import deque
import random

MODES = ('ordered', 'alternate', 'random')
MAX_CHANNELS = 12


def info(state):
    return {
        'mode': state.get('channel_mode', 'alternate'),
        'channels': [dict(id=key, title=c['title'], enabled=c['enabled'], count=len(c['tracks']))
                     for key, c in state.get('youtube_channels', {}).items()],
    }


def _enabled(state):
    return [c['tracks'] for c in state.get('youtube_channels', {}).values() if c['enabled']]


def _order(state, groups):
    mode = state.get('channel_mode', 'alternate')
    if mode == 'alternate':
        result = []
        pools = deque(deque(g) for g in groups if g)
        while pools:
            pool = pools.popleft()
            result.append(pool.popleft())
            if pool:
                pools.append(pool)
    else:
        result = [t for group in groups for t in group]
        if mode == 'random':
            random.shuffle(result)
    return list(dict.fromkeys(result))


def rebuild(state, extra=()):
    """Reorder only outstanding channel tracks, without resurrecting played ones."""
    queue = state.get('queue') or []
    owned = set(state.get('channel_pending') or [])
    manual = [t for t in queue if t not in owned]
    allowed = {t for t in queue if t in owned} | set(extra)
    allowed.difference_update(manual)
    allowed.discard(state.get('current'))
    pending = _order(state, [[t for t in g if t in allowed] for g in _enabled(state)])
    state.update(queue=manual + pending, channel_pending=pending.copy())


def add(state, catalog):
    channels = state.setdefault('youtube_channels', {})
    key = catalog.channel_id
    if key not in channels and len(channels) >= MAX_CHANNELS:
        raise ValueError(f'Можно подключить не больше {MAX_CHANNELS} каналов на станцию')
    previous = channels.get(key)
    channels[key] = dict(title=catalog.title or (previous or {}).get('title') or key,
                         tracks=catalog.urls, enabled=True)
    titles = state.setdefault('track_titles', {})
    titles.update(catalog.titles)
    if previous and previous['enabled']:
        extra = set(catalog.urls) - set(previous['tracks'])
    else:
        extra = catalog.urls
    rebuild(state, extra)


def toggle(state, key):
    channel = state.get('youtube_channels', {}).get(key)
    if channel is None:
        raise ValueError('Канал больше не доступен')
    channel['enabled'] = not channel['enabled']
    rebuild(state, channel['tracks'] if channel['enabled'] else ())
    return channel['enabled']


def refill(state):
    groups = _enabled(state)
    tracks = _order(state, groups)
    current = state.get('current')
    if len(tracks) > 1 and tracks[0] == current:
        tracks.append(tracks.pop(0))
    state['channel_pending'] = tracks.copy()
    return tracks


def forget_pending(state, track):
    if track in (pending := state.get('channel_pending') or []):
        pending.remove(track)


def disabled_tracks(state):
    entries = state.get('youtube_channels', {}).values()
    disabled = {t for c in entries if not c['enabled'] for t in c['tracks']}
    if disabled:
        disabled.difference_update(t for c in entries if c['enabled'] for t in c['tracks'])
    return disabled
