import time
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from app.db import crud
from app.db.database import init_db
from app.main import app
from app.services.ct_service import ct_service
from app.services.live_vod import live_vod_proxy

client = TestClient(app)

SAMPLE_VOD_MASTER = """#EXTM3U
#EXT-X-VERSION:4
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="1506",DEFAULT=YES,NAME="Czech",AUTOSELECT=YES,LANGUAGE="cs",URI="https://cdn.example.com/1506a/full.m3u8"
#EXT-X-STREAM-INF:PROGRAM-ID=1,BANDWIDTH=6272000,AUDIO="1506"
https://cdn.example.com/1506v0/full.m3u8
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="1502",DEFAULT=YES,NAME="Czech",AUTOSELECT=YES,LANGUAGE="cs",URI="https://cdn.example.com/1502a/full.m3u8"
#EXT-X-STREAM-INF:PROGRAM-ID=1,BANDWIDTH=628000,AUDIO="1502"
https://cdn.example.com/1502v0/full.m3u8
"""

SAMPLE_VOD_MEDIA = "\n".join(
    ["#EXTM3U", "#EXT-X-VERSION:4", "#EXT-X-TARGETDURATION:10", "#EXT-X-PLAYLIST-TYPE:VOD"]
    + [f"#EXTINF:10.000,\nseg_{i}.ts" for i in range(20)]
    + ["#EXT-X-ENDLIST"]
)


@pytest.fixture(autouse=True)
def setup_db():
    init_db()
    live_vod_proxy._master_cache.clear()
    live_vod_proxy._media_cache.clear()


def test_build_live_vod_master_filters_audio_and_injects_subtitles():
    starts_at = 1796025720.0
    rewritten = live_vod_proxy.build_live_vod_master_playlist(
        master_text=SAMPLE_VOD_MASTER,
        source_url="https://cdn.example.com/master.m3u8",
        base_url="https://ct.thelittlerock.cz",
        ch_code="CH_1",
        idec="225381493040005",
        starts_at=starts_at,
        has_subtitles=True,
    )
    assert 'GROUP-ID="1506"' in rewritten
    assert 'GROUP-ID="1502"' not in rewritten
    assert 'BANDWIDTH=6272000' in rewritten
    assert 'BANDWIDTH=628000' not in rewritten
    assert 'https://ct.thelittlerock.cz/api/live-vod/CH_1/225381493040005/a0.m3u8?start=1796025720' in rewritten
    assert 'https://ct.thelittlerock.cz/api/live-vod/CH_1/225381493040005/v0.m3u8?start=1796025720' in rewritten
    assert 'https://ct.thelittlerock.cz/api/hls/subtitles/225381493040005.m3u8' in rewritten
    assert 'SUBTITLES="subs"' in rewritten


def test_slice_media_playlist_for_live_sliding_window_and_endlist():
    starts_at = 1000.0
    # 95s after start -> segment index 9 -> window [6, 12)
    running = live_vod_proxy.slice_media_playlist_for_live(
        media_text=SAMPLE_VOD_MEDIA,
        media_url="https://cdn.example.com/1506v0/full.m3u8",
        starts_at=starts_at,
        now_ts=1095.0,
        window_size=6,
    )
    assert "#EXT-X-MEDIA-SEQUENCE:6" in running
    assert "#EXT-X-PLAYLIST-TYPE:VOD" not in running
    assert "#EXT-X-ENDLIST" not in running
    assert "https://cdn.example.com/1506v0/seg_6.ts" in running
    assert "https://cdn.example.com/1506v0/seg_11.ts" in running
    assert "seg_12.ts" not in running

    # 205s after start (past 200s total) -> tail window + ENDLIST
    finished = live_vod_proxy.slice_media_playlist_for_live(
        media_text=SAMPLE_VOD_MEDIA,
        media_url="https://cdn.example.com/1506v0/full.m3u8",
        starts_at=starts_at,
        now_ts=1205.0,
        window_size=6,
    )
    assert "#EXT-X-MEDIA-SEQUENCE:14" in finished
    assert "https://cdn.example.com/1506v0/seg_19.ts" in finished
    assert "#EXT-X-ENDLIST" in finished


def test_live_endpoint_uses_vod_fallback_when_drm_active():
    user = crud.get_user_by_username("admin")
    token = user["user_token"]
    starts_at = time.time() - 55.0

    mock_live = {
        "channel_id": "CH_1",
        "title": "ČT1",
        "url": "https://cdn.example.com/live/master.m3u8",
        "hls_url": "https://cdn.example.com/live/master.m3u8",
        "dash_url": "https://cdn.example.com/live/manifest.mpd",
        "timeshift_url": "https://cdn.example.com/live/timeshift.m3u8",
        "is_drm": True,
        "manifest_type": "hls",
        "qualities": [],
        "audio_tracks": [],
        "subtitles": [],
        "current_idec": "225381493040005",
        "current_title": "Všechny velké a malé bytosti VI",
        "vod_fallback_url": "https://cdn.example.com/vod/master.m3u8",
        "vod_fallback_idec": "225381493040005",
        "vod_starts_at": starts_at,
        "vod_ends_at": starts_at + 2700,
        "vod_subtitles": [{"language": "ces", "label": "Čeština", "url": "https://cdn.example.com/sub.vtt"}],
    }

    with patch.object(ct_service, "resolve_live_stream", new=AsyncMock(return_value=mock_live)), \
         patch.object(live_vod_proxy, "get_master_and_tracks", new=AsyncMock(return_value=(SAMPLE_VOD_MASTER, "https://cdn.example.com/vod/master.m3u8", {"v0": "https://cdn.example.com/1506v0/full.m3u8", "a0": "https://cdn.example.com/1506a/full.m3u8"}))), \
         patch.object(live_vod_proxy, "get_media_playlist", new=AsyncMock(return_value=(SAMPLE_VOD_MEDIA, "https://cdn.example.com/1506v0/full.m3u8"))):

        # 1. Master playlist over /live/{token}/1.m3u8
        resp = client.get(f"/live/{token}/1.m3u8")
        assert resp.status_code == 200
        assert "application/vnd.apple.mpegurl" in resp.headers["content-type"]
        assert "/api/live-vod/CH_1/225381493040005/v0.m3u8" in resp.text
        assert "/api/live-vod/CH_1/225381493040005/a0.m3u8" in resp.text
        assert "/api/hls/subtitles/225381493040005.m3u8" in resp.text
        assert "BANDWIDTH=6272000" in resp.text
        assert "BANDWIDTH=628000" not in resp.text

        # 2. .ts extension redirects to .m3u8 live-vod fallback
        resp_ts = client.get(f"/live/{token}/1.ts", follow_redirects=False)
        assert resp_ts.status_code == 302
        assert f"/live/{token}/1.m3u8" in resp_ts.headers["location"]

        # 3. Media playlist endpoint returns live-synced window
        media_resp = client.get(f"/api/live-vod/CH_1/225381493040005/v0.m3u8?start={int(starts_at)}")
        assert media_resp.status_code == 200
        assert "#EXT-X-MEDIA-SEQUENCE:" in media_resp.text
        assert "https://cdn.example.com/1506v0/seg_" in media_resp.text
        assert "#EXT-X-ENDLIST" not in media_resp.text
