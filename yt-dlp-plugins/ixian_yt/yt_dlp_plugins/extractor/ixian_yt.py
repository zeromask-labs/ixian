"""Share one public, versioned YouTube player script across yt-dlp processes."""

import re
from time import time

from yt_dlp.extractor.youtube import YoutubeIE as _YoutubeIE

_PLAYER = re.compile(r'https://www\.youtube\.com/s/player/[0-9a-fA-F]{8,}/[\w./-]+\.js')
_SECTION = 'ixian-youtube'
_MAX_AGE = 86400


class YoutubeIE(_YoutubeIE, plugin_name='ixian'):
    def _load_player(self, video_id, player_url, fatal=True):
        if (self._configuration_arg('ixian_player_cache') != ['1']
                or not _PLAYER.fullmatch(player_url or '')
                or not self.cache.enabled):
            return super()._load_player(video_id, player_url, fatal=fatal)

        # Use the same in-process cache as the extractor. The disk slot is
        # replaced atomically on a version change, even under concurrent loads.
        key = self._player_js_cache_key(player_url)
        if key in self._code_cache:
            return self._code_cache[key]
        cached = self.cache.load(_SECTION, 'player')
        if (isinstance(cached, dict) and cached.get('url') == player_url
                and isinstance(cached.get('saved'), (float, int))
                and 0 <= time() - cached['saved'] < _MAX_AGE
                and isinstance(cached.get('code'), str) and cached['code']):
            self._code_cache[key] = cached['code']
            return cached['code']

        code = super()._load_player(video_id, player_url, fatal=fatal)
        if code and len(code) <= 8 * 1024 * 1024:
            self.cache.store(_SECTION, 'player', dict(url=player_url, saved=time(), code=code))
        return code
