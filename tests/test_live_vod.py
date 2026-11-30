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


def test_slice_timeshift_playlist_in_progress_and_finished():
    # Simulace 3h timeshift bufferu od 10:00:00 UTC po 10s segmentech (20 segmentů = 200s)
    # 10:00:00 UTC = 1796032800
    base_ts = 1796032800
    ts_media = "\n".join(
        [
            "#EXTM3U",
            "#EXT-X-VERSION:4",
            "#EXT-X-TARGETDURATION:10",
            "#EXT-X-MEDIA-SEQUENCE:5000",
            "#EXT-X-PROGRAM-DATE-TIME:2026-11-30T10:00:00Z",
        ]
        + [f"#EXTINF:10.000,\nts_{i}.ts" for i in range(20)]
    )

    # 1. Pořad začal v base_ts + 50s a má trvat 300s (tedy ještě neskončil -> EVENT bez ENDLIST)
    running = live_vod_proxy.slice_timeshift_playlist(
        media_text=ts_media,
        media_url="https://cdn.example.com/ts/full.m3u8",
        start_ts=base_ts + 50,
        duration=300,
    )
    assert "#EXT-X-PLAYLIST-TYPE:EVENT" in running
    assert "#EXT-X-MEDIA-SEQUENCE:5005" in running
    assert "https://cdn.example.com/ts/ts_5.ts" in running
    assert "https://cdn.example.com/ts/ts_19.ts" in running
    assert "ts_4.ts" not in running
    assert "#EXT-X-ENDLIST" not in running

    # 2. Pořad začal v base_ts + 50s a trval 60s (tedy už dávno skončil -> EVENT s ENDLIST)
    finished = live_vod_proxy.slice_timeshift_playlist(
        media_text=ts_media,
        media_url="https://cdn.example.com/ts/full.m3u8",
        start_ts=base_ts + 50,
        duration=60,
    )
    assert "#EXT-X-PLAYLIST-TYPE:EVENT" in finished
    assert "#EXT-X-MEDIA-SEQUENCE:5005" in finished
    assert "https://cdn.example.com/ts/ts_5.ts" in finished
    assert "https://cdn.example.com/ts/ts_10.ts" in finished
    assert "ts_11.ts" not in finished
    assert "#EXT-X-ENDLIST" in finished


def test_startover_falls_back_to_timeshift_proxy_when_vod_not_ready_and_14d_epg():
    import datetime
    user = crud.get_user_by_username("admin")
    token = user["user_token"]
    now_ts = int(time.time())

    # 1. Ověření 14denního catch-up okna v /api/epg/schedule/CH_1
    old_start = now_ts - (12 * 86400)
    old_date = datetime.datetime.fromtimestamp(old_start).strftime("%d.%m.%Y")
    crud.upsert_epg_programme(
        prog_id=f"ct1.cz_{old_start}",
        channel_id="ct1.cz",
        date_str=old_date,
        start_ts=old_start,
        end_ts=old_start + 1800,
        start_time="10:00",
        title="Archivní pořad před 12 dny",
        description="",
        idec="",
        has_video=0,
    )
    sched_resp = client.get(f"/api/epg/schedule/CH_1?date={old_date}")
    assert sched_resp.status_code == 200
    items = sched_resp.json()["programmes"]
    match_12d = next((i for i in items if i["start_ts"] == old_start), None)
    assert match_12d is not None
    assert match_12d["can_catchup"] is True

    # 2. Právě běžící pořad na ČT24 bez VOD spadne na /api/timeshift-proxy
    live_start = now_ts - 600
    live_date = datetime.datetime.fromtimestamp(live_start).strftime("%d.%m.%Y")
    crud.upsert_epg_programme(
        prog_id=f"ct24.cz_{live_start}",
        channel_id="ct24.cz",
        date_str=live_date,
        start_ts=live_start,
        end_ts=live_start + 3600,
        start_time="10:00",
        title="Studio ČT24",
        description="",
        idec="226411058061130",
        has_video=0,
    )

    mock_live_24 = {
        "channel_id": "CH_24",
        "title": "ČT24",
        "url": "https://cdn.example.com/live24/master.m3u8",
        "hls_url": "https://cdn.example.com/live24/master.m3u8",
        "dash_url": None,
        "timeshift_url": "https://cdn.example.com/ts24/master.m3u8",
        "is_drm": False,
        "manifest_type": "hls",
    }
    ts_master = """#EXTM3U
#EXT-X-VERSION:4
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="1704",DEFAULT=YES,NAME="Czech",AUTOSELECT=YES,LANGUAGE="cs",URI="https://cdn.example.com/ts24/1704a/full.m3u8"
#EXT-X-STREAM-INF:PROGRAM-ID=1,BANDWIDTH=6447000,AUDIO="1704"
https://cdn.example.com/ts24/1704v0/full.m3u8
"""
    with patch.object(ct_service, "resolve_vod_stream", new=AsyncMock(return_value=None)), \
         patch.object(ct_service, "resolve_live_stream", new=AsyncMock(return_value=mock_live_24)), \
         patch.object(live_vod_proxy, "get_timeshift_master_and_tracks", new=AsyncMock(return_value=(ts_master, "https://cdn.example.com/ts24/master.m3u8", {"v0": "https://cdn.example.com/ts24/1704v0/full.m3u8"}))):
        ts_resp = client.get(f"/streaming/timeshift.php?token={token}&stream=3&start={live_start}&duration=3600")
        assert ts_resp.status_code == 200
        assert "/api/timeshift-proxy/CH_24/v0.m3u8" in ts_resp.text
        assert f"start={live_start}" in ts_resp.text

