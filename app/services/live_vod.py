import logging
import re
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urljoin

import httpx

logger = logging.getLogger("live_vod")


def _parse_pdt_ts(pdt_val: str) -> Optional[float]:
    try:
        return datetime.fromisoformat(pdt_val.strip().replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


class LiveVodProxyService:
    """Spravuje živě synchronizovaný HLS fallback z HbbTV VOD a start-over timeshift proxy.

    1) Pro živé vysílání DRM pořadů bez Widevine na klientovi servíruje sliding-window
       HLS playlist z nešifrovaného HbbTV VOD streamu.
    2) Pro catch-up / start-over běžících pořadů bez VOD (např. živé zprávy, sport)
       vyřezává z 3hodinového ČT timeshift bufferu přesný rozsah od start_ts (RFC 8216 EVENT).
    """

    def __init__(self):
        # Cache master playlistu: {cache_key: {"text": str, "url": str, "tracks": dict, "expiry": float}}
        self._master_cache: Dict[str, Dict[str, Any]] = {}
        # Cache media playlistu: {(cache_key, track_id): {"text": str, "url": str, "expiry": float}}
        self._media_cache: Dict[Tuple[str, str], Dict[str, Any]] = {}

    @staticmethod
    def parse_master_playlist(master_text: str, source_url: str) -> Dict[str, Any]:
        """Rozparsuje HLS master playlist na hlavičky, audio/subtitle média a video varianty."""
        lines = [line.strip() for line in master_text.splitlines() if line.strip()]
        headers: List[str] = []
        audios: List[Dict[str, Any]] = []
        subtitles: List[Dict[str, Any]] = []
        variants: List[Tuple[str, str, int, str]] = []

        i = 0
        while i < len(lines):
            line = lines[i]
            if line.startswith("#EXTM3U") or line.startswith("#EXT-X-VERSION") or line.startswith("#EXT-X-INDEPENDENT"):
                headers.append(line)
                i += 1
            elif line.startswith("#EXT-X-MEDIA:TYPE=AUDIO"):
                grp_m = re.search(r'GROUP-ID="([^"]+)"', line)
                uri_m = re.search(r'URI="([^"]+)"', line)
                audios.append({
                    "line": line,
                    "group_id": grp_m.group(1) if grp_m else None,
                    "uri": urljoin(source_url, uri_m.group(1)) if uri_m else None,
                    "idx": len(audios),
                })
                i += 1
            elif line.startswith("#EXT-X-MEDIA:TYPE=SUBTITLES"):
                grp_m = re.search(r'GROUP-ID="([^"]+)"', line)
                uri_m = re.search(r'URI="([^"]+)"', line)
                subtitles.append({
                    "line": line,
                    "group_id": grp_m.group(1) if grp_m else None,
                    "uri": urljoin(source_url, uri_m.group(1)) if uri_m else None,
                    "idx": len(subtitles),
                })
                i += 1
            elif line.startswith("#EXT-X-STREAM-INF:"):
                inf_line = line
                uri_line = lines[i + 1] if i + 1 < len(lines) else ""
                i += 2
                bw_m = re.search(r"BANDWIDTH=(\d+)", inf_line)
                bw = int(bw_m.group(1)) if bw_m else 0
                res_m = re.search(r'RESOLUTION="?(\d+x\d+)"?', inf_line)
                res = res_m.group(1) if res_m else ""
                variants.append((inf_line, urljoin(source_url, uri_line), bw, res))
            else:
                i += 1

        return {
            "headers": headers,
            "audios": audios,
            "subtitles": subtitles,
            "variants": variants,
        }

    @staticmethod
    def select_variants(
        variants: List[Tuple[str, str, int, str]],
        quality: Optional[str] = None
    ) -> List[Tuple[str, str, int, str]]:
        """Seřadí varianty od nejvyššího bitratu a vyfiltruje podle požadované kvality."""
        sorted_vars = sorted(variants, key=lambda x: x[2], reverse=True)
        if not sorted_vars:
            return []

        if quality == "all":
            return sorted_vars
        if quality == "720p":
            selected = [v for v in sorted_vars if "1280x720" in v[3] or (2500000 <= v[2] <= 4500000)]
        elif quality in ("576p", "540p"):
            selected = [v for v in sorted_vars if 1500000 <= v[2] <= 2500000]
        else:
            selected = [v for v in sorted_vars if "1920x1080" in v[3] or v[2] >= 5000000]

        return selected or sorted_vars[:1]

    @staticmethod
    def filter_audio_for_variants(
        audios: List[Dict[str, Any]],
        selected_variants: List[Tuple[str, str, int, str]]
    ) -> List[Dict[str, Any]]:
        """Ponechá jen AUDIO skupiny odkazované vybranými variantami."""
        needed_groups = set()
        for inf_line, _, _, _ in selected_variants:
            m = re.search(r'AUDIO="([^"]+)"', inf_line)
            if m:
                needed_groups.add(m.group(1))
        if not needed_groups:
            return []
        return [a for a in audios if a.get("group_id") in needed_groups]

    def _register_tracks_from_parsed(
        self,
        cache_key: str,
        parsed: Dict[str, Any],
        master_text: str,
        final_url: str,
        ttl: int = 600
    ) -> Dict[str, str]:
        tracks: Dict[str, str] = {}
        for idx, (_, abs_uri, _, _) in enumerate(parsed["variants"]):
            tracks[f"v{idx}"] = abs_uri
        for a in parsed["audios"]:
            if a.get("uri"):
                tracks[f"a{a['idx']}"] = a["uri"]
        for s in parsed["subtitles"]:
            if s.get("uri"):
                tracks[f"s{s['idx']}"] = s["uri"]

        self._master_cache[cache_key] = {
            "text": master_text,
            "url": final_url,
            "tracks": tracks,
            "expiry": time.time() + ttl,
        }
        return tracks

    async def _fetch_master_cached(self, cache_key: str, master_url: str, ttl: int = 600) -> Tuple[str, str, Dict[str, str]]:
        now_ts = time.time()
        cached = self._master_cache.get(cache_key)
        if cached and cached["expiry"] > now_ts:
            return cached["text"], cached["url"], cached["tracks"]

        async with httpx.AsyncClient(timeout=8.0, follow_redirects=True) as client:
            resp = await client.get(master_url)
            resp.raise_for_status()
            master_text = resp.text
            final_url = str(resp.url)

        parsed = self.parse_master_playlist(master_text, final_url)
        tracks = self._register_tracks_from_parsed(cache_key, parsed, master_text, final_url, ttl=ttl)
        return master_text, final_url, tracks

    async def get_master_and_tracks(self, idec: str, vod_master_url: str) -> Tuple[str, str, Dict[str, str]]:
        """Stáhne (nebo načte z cache) VOD master playlist a vrátí mapu track_id -> CDN URL."""
        return await self._fetch_master_cached(f"vod:{idec}", vod_master_url, ttl=600)

    async def get_timeshift_master_and_tracks(self, ch_code: str, timeshift_url: str) -> Tuple[str, str, Dict[str, str]]:
        """Stáhne (nebo načte z cache) ČT timeshift master playlist a vrátí mapu track_id -> CDN URL."""
        return await self._fetch_master_cached(f"ts:{ch_code}", timeshift_url, ttl=120)

    def build_live_vod_master_playlist(
        self,
        master_text: str,
        source_url: str,
        base_url: str,
        ch_code: str,
        idec: str,
        starts_at: Optional[float],
        quality: Optional[str] = None,
        has_subtitles: bool = False
    ) -> str:
        """Sestaví přepsaný master playlist ukazující na lokální live-synced media playlisty."""
        parsed = self.parse_master_playlist(master_text, source_url)
        self._register_tracks_from_parsed(f"vod:{idec}", parsed, master_text, source_url, ttl=600)

        selected = self.select_variants(parsed["variants"], quality=quality)
        filtered_audios = self.filter_audio_for_variants(parsed["audios"], selected)

        start_param = f"?start={int(starts_at)}" if starts_at else ""
        var_idx_by_uri = {uri: idx for idx, (_, uri, _, _) in enumerate(parsed["variants"])}

        out_lines: List[str] = []
        out_lines.extend(parsed["headers"] or ["#EXTM3U", "#EXT-X-VERSION:4"])

        for a in filtered_audios:
            line = a["line"]
            if a.get("uri"):
                proxy_audio_uri = f"{base_url}/api/live-vod/{ch_code}/{idec}/a{a['idx']}.m3u8{start_param}"
                line = re.sub(r'URI="[^"]+"', f'URI="{proxy_audio_uri}"', line)
            out_lines.append(line)

        if has_subtitles:
            sub_uri = f"{base_url}/api/hls/subtitles/{idec}.m3u8"
            out_lines.append(
                f'#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="subs",NAME="Čeština",DEFAULT=YES,AUTOSELECT=YES,LANGUAGE="cs",URI="{sub_uri}"'
            )
        else:
            for s in parsed["subtitles"]:
                out_lines.append(s["line"])

        for inf_line, abs_uri, _, _ in selected:
            if has_subtitles:
                if "SUBTITLES=" in inf_line:
                    inf_line = re.sub(r'SUBTITLES="[^"]+"', 'SUBTITLES="subs"', inf_line)
                else:
                    inf_line += ',SUBTITLES="subs"'
            v_idx = var_idx_by_uri.get(abs_uri, 0)
            proxy_var_uri = f"{base_url}/api/live-vod/{ch_code}/{idec}/v{v_idx}.m3u8{start_param}"
            out_lines.append(inf_line)
            out_lines.append(proxy_var_uri)

        return "\n".join(out_lines)

    def build_timeshift_master_playlist(
        self,
        master_text: str,
        source_url: str,
        base_url: str,
        ch_code: str,
        start_ts: int,
        duration: int,
        quality: Optional[str] = None
    ) -> str:
        """Sestaví přepsaný timeshift master playlist ukazující na lokální oříznutý timeshift proxy."""
        parsed = self.parse_master_playlist(master_text, source_url)
        self._register_tracks_from_parsed(f"ts:{ch_code}", parsed, master_text, source_url, ttl=120)

        selected = self.select_variants(parsed["variants"], quality=quality)
        filtered_audios = self.filter_audio_for_variants(parsed["audios"], selected)

        qs = f"?start={int(start_ts)}&duration={int(duration)}"
        var_idx_by_uri = {uri: idx for idx, (_, uri, _, _) in enumerate(parsed["variants"])}

        out_lines: List[str] = []
        out_lines.extend(parsed["headers"] or ["#EXTM3U", "#EXT-X-VERSION:4"])

        for a in filtered_audios:
            line = a["line"]
            if a.get("uri"):
                proxy_audio_uri = f"{base_url}/api/timeshift-proxy/{ch_code}/a{a['idx']}.m3u8{qs}"
                line = re.sub(r'URI="[^"]+"', f'URI="{proxy_audio_uri}"', line)
            out_lines.append(line)

        for s in parsed["subtitles"]:
            line = s["line"]
            if s.get("uri"):
                proxy_sub_uri = f"{base_url}/api/timeshift-proxy/{ch_code}/s{s['idx']}.m3u8{qs}"
                line = re.sub(r'URI="[^"]+"', f'URI="{proxy_sub_uri}"', line)
            out_lines.append(line)

        for inf_line, abs_uri, _, _ in selected:
            v_idx = var_idx_by_uri.get(abs_uri, 0)
            proxy_var_uri = f"{base_url}/api/timeshift-proxy/{ch_code}/v{v_idx}.m3u8{qs}"
            out_lines.append(inf_line)
            out_lines.append(proxy_var_uri)

        return "\n".join(out_lines)

    async def _fetch_media_cached(
        self,
        master_key: str,
        track_id: str,
        resolve_master_url_fn,
        media_ttl: int,
        master_ttl: int
    ) -> Tuple[str, str]:
        now_ts = time.time()
        cache_key = (master_key, track_id)
        cached = self._media_cache.get(cache_key)
        if cached and cached["expiry"] > now_ts:
            return cached["text"], cached["url"]

        master_cached = self._master_cache.get(master_key)
        track_url = None
        if master_cached and master_cached["expiry"] > now_ts:
            track_url = master_cached["tracks"].get(track_id)

        if not track_url:
            master_url = await resolve_master_url_fn()
            self._master_cache.pop(master_key, None)
            _, _, tracks = await self._fetch_master_cached(master_key, master_url, ttl=master_ttl)
            track_url = tracks.get(track_id)
            if not track_url:
                raise KeyError(f"Track {track_id} not found for {master_key}")

        async with httpx.AsyncClient(timeout=8.0, follow_redirects=True) as client:
            resp = await client.get(track_url)
            if resp.status_code in (401, 403, 404, 410):
                master_url = await resolve_master_url_fn()
                self._master_cache.pop(master_key, None)
                _, _, tracks = await self._fetch_master_cached(master_key, master_url, ttl=master_ttl)
                track_url = tracks.get(track_id) or track_url
                resp = await client.get(track_url)
            resp.raise_for_status()
            media_text = resp.text
            final_url = str(resp.url)

        self._media_cache[cache_key] = {
            "text": media_text,
            "url": final_url,
            "expiry": now_ts + media_ttl,
        }
        return media_text, final_url

    async def get_media_playlist(self, idec: str, track_id: str, resolve_vod_fn) -> Tuple[str, str]:
        """Vrátí původní VOD media playlist pro track_id (s automatickou obnovou CDN tokenu)."""
        async def _resolve_url():
            vod_data = await resolve_vod_fn(idec, allow_drm=False)
            if not vod_data or not vod_data.get("hls_url"):
                raise ValueError(f"VOD stream unavailable for {idec}")
            return vod_data["hls_url"]

        return await self._fetch_media_cached(
            master_key=f"vod:{idec}",
            track_id=track_id,
            resolve_master_url_fn=_resolve_url,
            media_ttl=300,
            master_ttl=600,
        )

    async def get_timeshift_media_playlist(self, ch_code: str, track_id: str, resolve_live_fn) -> Tuple[str, str]:
        """Vrátí živý 3h timeshift media playlist pro track_id (krátká 5s cache pro přibývající segmenty)."""
        async def _resolve_url():
            live_data = await resolve_live_fn(ch_code, allow_drm=False)
            if not live_data or not live_data.get("timeshift_url"):
                raise ValueError(f"Timeshift unavailable for {ch_code}")
            return live_data["timeshift_url"]

        return await self._fetch_media_cached(
            master_key=f"ts:{ch_code}",
            track_id=track_id,
            resolve_master_url_fn=_resolve_url,
            media_ttl=5,
            master_ttl=120,
        )

    @staticmethod
    def _parse_media_segments(media_text: str, media_url: str) -> Dict[str, Any]:
        lines = [line.strip() for line in media_text.splitlines() if line.strip()]
        version_line = "#EXT-X-VERSION:4"
        target_dur = 10
        orig_seq = 0
        extra_headers: List[str] = []
        segments: List[Dict[str, Any]] = []

        pending_inf: Optional[str] = None
        pending_dur: float = 10.0
        pending_byterange: Optional[str] = None
        pending_pdt: Optional[float] = None

        for line in lines:
            if line.startswith("#EXTM3U"):
                continue
            if line.startswith("#EXT-X-VERSION:"):
                version_line = line
            elif line.startswith("#EXT-X-TARGETDURATION:"):
                try:
                    target_dur = int(float(line.split(":", 1)[1]))
                except ValueError:
                    pass
            elif line.startswith("#EXT-X-MEDIA-SEQUENCE:"):
                try:
                    orig_seq = int(line.split(":", 1)[1])
                except ValueError:
                    pass
            elif line.startswith("#EXT-X-PLAYLIST-TYPE:") or line.startswith("#EXT-X-ENDLIST"):
                continue
            elif line.startswith("#EXT-X-MAP:") or line.startswith("#EXT-X-KEY:"):
                def _abs_uri(m):
                    return f'URI="{urljoin(media_url, m.group(1))}"'
                extra_headers.append(re.sub(r'URI="([^"]+)"', _abs_uri, line))
            elif line.startswith("#EXT-X-PROGRAM-DATE-TIME:"):
                pending_pdt = _parse_pdt_ts(line.split(":", 1)[1])
            elif line.startswith("#EXTINF:"):
                pending_inf = line
                dur_part = line.split(":", 1)[1].split(",", 1)[0]
                try:
                    pending_dur = float(dur_part)
                except ValueError:
                    pending_dur = float(target_dur)
            elif line.startswith("#EXT-X-BYTERANGE:"):
                pending_byterange = line
            elif line.startswith("#"):
                continue
            else:
                if pending_inf is not None:
                    segments.append({
                        "dur": pending_dur,
                        "inf": pending_inf,
                        "br": pending_byterange,
                        "pdt": pending_pdt,
                        "url": urljoin(media_url, line),
                    })
                    pending_inf = None
                    pending_byterange = None
                    pending_pdt = None

        return {
            "version_line": version_line,
            "target_dur": target_dur,
            "orig_seq": orig_seq,
            "extra_headers": extra_headers,
            "segments": segments,
        }

    @classmethod
    def slice_media_playlist_for_live(
        cls,
        media_text: str,
        media_url: str,
        starts_at: Optional[float],
        now_ts: Optional[float] = None,
        window_size: int = 6
    ) -> str:
        """Vyřízne z VOD media playlistu klouzavé živé okno podle času vysílání."""
        parsed = cls._parse_media_segments(media_text, media_url)
        segments = parsed["segments"]
        if not segments:
            return media_text

        total_dur = sum(s["dur"] for s in segments)
        ref_now = now_ts if now_ts is not None else time.time()
        elapsed = max(0.0, ref_now - starts_at) if starts_at else 0.0

        cum = 0.0
        cur_idx = len(segments) - 1
        for idx, seg in enumerate(segments):
            cum += seg["dur"]
            if cum >= elapsed:
                cur_idx = idx
                break

        finished = elapsed >= max(0.0, total_dur - 2.0)
        if finished:
            win_start = max(0, len(segments) - window_size)
            win_end = len(segments)
        else:
            win_start = max(0, cur_idx - 3)
            win_end = min(len(segments), win_start + window_size)

        out_lines = [
            "#EXTM3U",
            parsed["version_line"],
            f"#EXT-X-TARGETDURATION:{parsed['target_dur']}",
            f"#EXT-X-MEDIA-SEQUENCE:{win_start}",
        ]
        out_lines.extend(parsed["extra_headers"])

        seg_start_offset = sum(s["dur"] for s in segments[:win_start])
        for seg in segments[win_start:win_end]:
            if starts_at:
                pdt = datetime.fromtimestamp(starts_at + seg_start_offset, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                out_lines.append(f"#EXT-X-PROGRAM-DATE-TIME:{pdt}")
            out_lines.append(seg["inf"])
            if seg["br"]:
                out_lines.append(seg["br"])
            out_lines.append(seg["url"])
            seg_start_offset += seg["dur"]

        if finished:
            out_lines.append("#EXT-X-ENDLIST")

        return "\n".join(out_lines)

    @classmethod
    def slice_timeshift_playlist(
        cls,
        media_text: str,
        media_url: str,
        start_ts: int,
        duration: int
    ) -> str:
        """Vyřízne z 3h ČT timeshift playlistu segmenty od start_ts až do konce pořadu nebo živé hrany.

        Pokud pořad ještě neskončil (konec bufferu je před start_ts + duration), vrátí RFC 8216
        EVENT playlist bez #EXT-X-ENDLIST, aby přehrávač začal od začátku pořadu a plynule
        stahoval nově přibývající segmenty v reálném čase.
        """
        parsed = cls._parse_media_segments(media_text, media_url)
        segments = parsed["segments"]
        if not segments:
            return media_text

        # Spočítáme časové značky pro každý segment pomocí EXT-X-PROGRAM-DATE-TIME
        cur_ts: Optional[float] = None
        timed_segs: List[Tuple[int, float, float, Dict[str, Any]]] = []
        for idx, seg in enumerate(segments):
            if seg["pdt"] is not None:
                cur_ts = seg["pdt"]
            if cur_ts is None:
                return media_text
            seg_start = cur_ts
            seg_end = cur_ts + seg["dur"]
            timed_segs.append((idx, seg_start, seg_end, seg))
            cur_ts = seg_end

        end_ts = float(start_ts) + max(60, int(duration))
        after_start = [item for item in timed_segs if item[2] > float(start_ts)]
        if not after_start:
            after_start = timed_segs[-3:]

        last_avail_end = timed_segs[-1][2]
        finished = last_avail_end > (end_ts + 15.0)
        if finished:
            selected = [item for item in after_start if item[1] < end_ts] or after_start[:1]
        else:
            selected = after_start

        first_idx = selected[0][0]
        out_lines = [
            "#EXTM3U",
            parsed["version_line"],
            f"#EXT-X-TARGETDURATION:{parsed['target_dur']}",
            f"#EXT-X-MEDIA-SEQUENCE:{parsed['orig_seq'] + first_idx}",
            "#EXT-X-PLAYLIST-TYPE:EVENT",
        ]
        out_lines.extend(parsed["extra_headers"])

        for _, seg_start, _, seg in selected:
            pdt = datetime.fromtimestamp(seg_start, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            out_lines.append(f"#EXT-X-PROGRAM-DATE-TIME:{pdt}")
            out_lines.append(seg["inf"])
            if seg["br"]:
                out_lines.append(seg["br"])
            out_lines.append(seg["url"])

        if finished:
            out_lines.append("#EXT-X-ENDLIST")

        return "\n".join(out_lines)


live_vod_proxy = LiveVodProxyService()
