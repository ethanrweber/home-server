#!/usr/bin/env python3
"""Audit anime subtitles in Sonarr against SeaDex's recommended releases.

Read-only: issues only GET requests against the Sonarr API, reads the track
headers of one sample file per season and release group with `mkvmerge -J`
(no full file reads), and downloads the public SeaDex list and the Fribb
TVDB-to-AniList map. Both downloads are cached for 24 hours, and no library
titles are sent. Use the upgrade rows as a worklist for manual downloads.

Both sides of each season get a subtitle level:
  3  fan script: a fansub group's own script
  2  fan-edited official: an official script edited by a fansub group
  1  official: official subs, also restyled or with extra typesetting only
  0  none: no English dialogue track in the file (signs and songs tracks and
     sidecar files do not count)

Usage:
  SONARR_URL=http://sonarr:8989 SONARR_API_KEY=xxx \\
  MEDIA_MAP=/data/tvshows=/mnt/storage/media/tvshows subs-audit.py [options]

Options:
  --json         emit JSON instead of a table
  --all          include every verdict, not only upgrade, different-fansub
                 and check
  --verdict V    only show one verdict
  --refresh      download SeaDex and the ID map again, ignoring the cache
"""

import argparse
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

SEADEX_URL = (
    "https://releases.moe/api/collections/entries/records?perPage=500&page={page}"
    "&expand=trs&fields=alID,notes,expand.trs.releaseGroup,expand.trs.isBest"
)
ANIME_LIST_URL = (
    "https://raw.githubusercontent.com/Fribb/anime-lists/master/anime-list-full.json"
)
CACHE_DIR = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "subs-audit"
CACHE_HOURS = 24
HEAVY_TS_EVENTS = 1500  # official tracks have ~250-450 events per episode

VERDICT_ORDER = ["upgrade", "different-fansub", "check", "have-seadex-subs", "ok", "no-seadex"]
DEFAULT_VERDICTS = {"upgrade", "different-fansub", "check"}

# Words that describe a track or a release, not who made the subs. Compared
# after canon(), so they are lowercase letters and digits only.
STOP = set("""
english eng en enus us usa uk full subs sub subtitle subtitles sign signs song songs
dialogue dialog forced sdh cc closed captions caption honorifics honorific ass ssa
srt pgs sup vobsub generated modified modifed mod edited edit edits restyled retimed
timed ts sfx kfx fx commentary commetary dubtitle dubtitles dub dubs dubbed karaoke
op ed oped default track tracks version title titles characterspecific typeset
typesetting styled styling style styles only main romaji lyrics translation
translations tl tls notes note null for the of a an or no not alt alternate plain
text simple insert inserts music lines line credits credit and with without w from
to in on by as at is are was has have does both all some few various minor more
most other own new latest old older extra additional improved added adapted using
used fixed fixes fix changes change consistency partial timing preservation episode
episodes extended edition audio dual chroma luma encode encoded remux bd jpn ita ger
fra fre esp kor raws webrip webdl delowpassed lowpassed lowpass deband mpv store
highly recommend recommended looks look fansub fansubs treatment based basically
unmodified stock options subtitled defaultaegisubfile defaultfile untitled unknown
englishus crunchyrollsubtitles ccsubtitle qc tlc check checking also same errors
aegisub file comics season final series second part cour dualaudio hi10 10bit 8bit
flac aac opus ac3 eac3 dts truehd atmos 4k dv hdr sdr p5 p7 p8 dovi hevc avc x264
x265 h264 h265 av1 bdrip dcp revised original their version borrowed languages
typos such mostly uhd hybrid japanese chinese korean remaster remastered uhdbd
dvdrip vhs laserdisc ld source master upscale upscaled ai multi subbed softsubs
hardsubs hardsubbed raw
""".split())

# Words that can stand between a group and the parenthetical that describes it.
SUBS_WORDS = {"subs", "sub", "subtitles", "subtitle", "script", "scripts"}
# A group named just after one of these is compared, not used: 'better than Judas'.
COMPARE_WORDS = {"than", "over", "unlike", "vs", "versus", "instead", "compared", "except", "not"}

# Official sources. A track or a SeaDex note naming only these has official subs.
OFFICIAL = set("""
cr crunchyroll funimation funi nf netflix amzn amazon prime primevideo hidive hidi
dsnp disney disneyplus hulu max hbo hbomax usbd jpbd jpnbd bluray vrv adn aniplex
sentai kodansha kadokawa official officialsubs abema bilibili bglobal iqiyi muse
anione youtube apple atvp appletv erairaws erai horriblesubs subsplease dvd r1 r2
itbd toho web
""".split())

# Different names for the same group.
ALIASES = {"goodjobmedia": "gjm", "bluraydesuyo": "damedesuyo", "ddy": "damedesuyo"}

EDIT = re.compile(r"\b(modified|modifed|edited|edits|heavily|retranslat\w*|based on|fansub treatment)\b", re.I)
OWN_SUBS = re.compile(r"\bown (subs|translation|script)\b", re.I)
# A group named just before one of these only added that part, e.g. 'Sunraku TS'.
CONTRIB_WORDS = {
    "ts", "kfx", "fx", "songs", "song", "signs", "op", "ed", "typesetting", "styling",
    "karaoke", "lyrics", "fixes", "fix", "qc", "edits", "timing", "retiming", "credits",
    "chroma", "audio", "dub",
}
NUMERIC = re.compile(r"(?:e|ep|s|op|ed|v|part|cour)?\d+p?")
OFFICIAL_BASE_TITLE = re.compile(r"english \(us\)|crunchyroll|erai-raws|horriblesubs|subsplease|^cr\b|cc subtitle", re.I)
CREDIT_KEYS = (
    "original script", "original translation", "original editing", "original timing",
    "original typesetting", "original translation checking", "script updated by",
)
TEXT_CODECS = ("S_TEXT/ASS", "S_TEXT/SSA", "S_TEXT/UTF8", "S_ASS", "S_SSA")


def canon(word):
    key = re.sub(r"[^a-z0-9]", "", word.lower())
    return ALIASES.get(key, key)


def is_noise(word):
    key = canon(word)
    return len(key) < 2 or key in STOP or key in OFFICIAL or bool(NUMERIC.fullmatch(key))


def api_get(base_url, api_key, path):
    req = urllib.request.Request(
        f"{base_url.rstrip('/')}/api/v3/{path}",
        headers={"X-Api-Key": api_key},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as e:
        if e.code == 401:
            sys.exit("error: Sonarr returned 401 — check SONARR_API_KEY")
        sys.exit(f"error: GET /api/v3/{path} returned HTTP {e.code}")
    except urllib.error.URLError as e:
        sys.exit(f"error: cannot reach Sonarr at {base_url}: {e.reason}")


def download_json(url):
    req = urllib.request.Request(url, headers={"User-Agent": "subs-audit"})
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            return json.load(resp)
    except (urllib.error.URLError, json.JSONDecodeError) as e:
        sys.exit(f"error: download failed for {url.split('?')[0]}: {e}")


def cached(name, loader, refresh):
    """Return the cached JSON file, or call loader() and cache its result."""
    path = CACHE_DIR / name
    if not refresh and path.exists() and time.time() - path.stat().st_mtime < CACHE_HOURS * 3600:
        try:
            return json.loads(path.read_text())
        except json.JSONDecodeError:
            pass  # a damaged cache file: download again
    data = loader()
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(data))
    os.replace(temp, path)  # atomic, so an interrupted write never leaves half a file
    return data


def load_seadex():
    first = download_json(SEADEX_URL.format(page=1))
    items = first["items"]
    for page in range(2, first["totalPages"] + 1):
        items += download_json(SEADEX_URL.format(page=page))["items"]
    return items


def load_anime_list():
    keep = []
    for m in download_json(ANIME_LIST_URL):
        season = (m.get("season") or {}).get("tvdb")
        if m.get("anilist_id") and m.get("tvdb_id") and season is not None:
            keep.append([m["tvdb_id"], season, m["anilist_id"]])
    return keep


# ---------------------------------------------------------------- your files


def name_tokens(text):
    """Group names in a track name or credit, e.g. 'Full Subs [MTBB (Modified)]' -> ['MTBB']."""
    pieces = re.split(r"[\[\]()/,&+@_|:;]|\s+-\s+|\bw/|\bwith(?:out)?\b|\band\b", text or "", flags=re.I)
    tokens = []
    for piece in pieces:
        words = [w for w in piece.split() if not is_noise(w)]
        if words:
            tokens.append(" ".join(words))
    return tokens


def script_info(props):
    """The [Script Info] section of an ASS track, from its codec private data."""
    try:
        text = bytes.fromhex(props.get("codec_private_data") or "").decode("utf-8-sig", "replace")
    except ValueError:
        return {}
    info = {}
    for line in text.split("[V4")[0].splitlines():
        if ":" in line and not line.startswith(";"):
            key, value = line.split(":", 1)
            info[key.strip().lower()] = value.strip()
    return info


def has_official_base(info):
    """True when the script started as an official file (Crunchyroll, Erai-raws, ...)."""
    if OFFICIAL_BASE_TITLE.search(info.get("title", "")):
        return True
    return any("crunchyroll" in info.get(key, "").lower() for key in ("original script", "original translation"))


def credit_tokens(info, official_base):
    tokens = []
    for key in CREDIT_KEYS:
        value = info.get(key, "")
        if not value or value.startswith("<") or "crunchyroll" in value.lower():
            continue
        if key == "original script" and official_base:
            continue  # holds the uploader account (toho, aniplex, ...) on official files
        tokens += name_tokens(value)
    title = info.get("title", "")
    if title and not OFFICIAL_BASE_TITLE.search(title):
        # '[SCY] Attack on Titan - 13 (BD 1080p)' -> 'SCY' and the text before the episode number
        tokens += [t for part in re.findall(r"\[([^\]]+)\]", title) for t in name_tokens(part)]
        tokens += name_tokens(re.split(r"\s+-\s+|\d", re.sub(r"\[[^\]]*\]", " ", title))[0])
    return tokens


def is_show_name(token, series_title):
    """True for a token that is the show's own name, e.g. 'Kizumonogatari' on Monogatari."""
    key, show = canon(token), canon(series_title)
    if not key or not show:  # e.g. a title in Japanese script has no a-z or 0-9
        return False
    words = {canon(w) for w in token.split()}
    return (len(key) >= 3 and key in show) or show in key or words <= {canon(w) for w in series_title.split()}


ENGLISH_HINT = re.compile(r"\b(eng(lish)?|full|dialog(ue)?|subtitles?|subs|signs?|songs?|honorifics|sdh|cc)\b", re.I)
PARTIAL_TRACK = re.compile(r"\b(signs?|songs?|forced)\b", re.I)


def is_english(props):
    lang = (props.get("language") or "").lower()
    if lang in ("eng", "enm") or (props.get("language_ietf") or "").lower().startswith("en"):
        return True
    name = props.get("track_name") or ""
    if lang in ("", "und"):
        # An untagged track counts only when its name or script title points to English.
        return bool(ENGLISH_HINT.search(name)) or "english" in script_info(props).get("title", "").lower()
    return bool(re.search(r"\beng(lish)?\b", name, re.I))


def is_partial(props):
    """True for a signs, songs or forced track, which does not hold the dialogue.

    Only the track name counts: muxers often set the forced flag on the full
    dialogue track so that players show it with Japanese audio.
    """
    name = props.get("track_name") or ""
    return bool(PARTIAL_TRACK.search(name)) and not re.search(r"\b(full|dialog(ue)?)\b", name, re.I)


def read_subtitle_tracks(path):
    try:
        result = subprocess.run(["mkvmerge", "-J", path], capture_output=True, text=True, timeout=120)
        info = json.loads(result.stdout)
    except (subprocess.TimeoutExpired, json.JSONDecodeError, OSError):
        return None
    if not (info.get("container") or {}).get("recognized"):
        return None
    return [t["properties"] | {"codec_id": t["properties"].get("codec_id") or t.get("codec")}
            for t in info.get("tracks", []) if t.get("type") == "subtitles"]


def analyze_tracks(tracks, series_title):
    """Level, group tokens and per-track detail for the English tracks of one file.

    Only dialogue tracks set the level and the tokens. A signs or forced track
    named for a group says nothing about who made the dialogue subs.
    """
    level, tokens, heavy_ts, detail = 0, set(), False, []
    for props in tracks:
        if not is_english(props):
            continue
        name = props.get("track_name") or ""
        events = int(props.get("tag_number_of_frames") or 0)
        if props.get("codec_id", "") in TEXT_CODECS:
            heavy_ts = heavy_ts or events > HEAVY_TS_EVENTS
        if is_partial(props):
            detail.append({"name": name, "codec": props.get("codec_id"), "language": props.get("language"),
                           "events": events, "level": None, "groups": [], "partial": True})
            continue
        track_level, track_tokens = 1, []
        if props.get("codec_id", "") in TEXT_CODECS:
            info = script_info(props)
            official_base = has_official_base(info)
            # Script titles often hold the show's name; track names name the group
            # on purpose (Saiki K.'s subs group is called 'Saiki').
            track_tokens = name_tokens(name) + [t for t in credit_tokens(info, official_base)
                                                if not is_show_name(t, series_title)]
            if track_tokens:
                track_level = 2 if official_base else 3
        level = max(level, track_level)
        tokens.update(track_tokens)
        detail.append({"name": name, "codec": props.get("codec_id"), "language": props.get("language"),
                       "events": events, "level": track_level, "groups": track_tokens})
    return level, tokens, heavy_ts, detail


# ---------------------------------------------------------------- SeaDex


def describe(group, notes):
    """The text after '<group> is' (or '<group> and <other> are') in a SeaDex note, or None."""
    pattern = rf"(?:^|[\s:,]){re.escape(group)}(?:\s*(?:,|\band\b)\s*[^\s,]+)*\s+(?:is|are)\s+(.+)$"
    for line in notes.splitlines():
        match = re.search(pattern, line, re.I)
        if match:
            return match.group(1).strip()
    return None


def split_video_subs(desc):
    """Split 'JPN BD Encode+GJM (modified)' at the first '+' outside parentheses."""
    depth = 0
    for i, char in enumerate(desc):
        depth += char == "("
        depth -= char == ")"
        if char == "+" and depth == 0:
            return desc[:i], desc[i + 1:]
    return desc, ""


def first_sentence(text):
    return re.split(r"\.\s+(?=[A-Z])", text)[0].strip()


def is_candidate(word, prev, before_paren, vocab, strict):
    """Whether a word in a SeaDex note looks like a group name.

    In strict mode (a video description such as 'DSNP 4K DV P8 WEB-DL'), only
    known release groups count, so capitalized source words are not groups.
    """
    if is_noise(word):
        return False
    if strict:
        return canon(word) in vocab
    return (canon(word) in vocab or bool(re.search(r"[A-Z0-9]", word)) or before_paren
            or canon(prev) in ("modified", "restyled", "edited", "heavily"))


def split_units(text):
    """Top-level segments of a note, each a list of ('word', w) and ('paren', text) units."""
    segments, units, depth, paren = [], [], 0, []
    for item in re.findall(r"\(|\)|,|;|&|/|[^\s(),;&/]+", text):
        if item == "(":
            if depth:
                paren.append(item)
            depth += 1
        elif item == ")":
            depth = max(depth - 1, 0)
            if depth:
                paren.append(item)
            else:
                units.append(("paren", " ".join(paren)))
                paren = []
        elif depth:
            paren.append(item)
        elif item in (",", ";", "&", "/") or item.lower() == "and":
            segments.append(units)
            units = []
        else:
            units.append(("word", item))
    if paren:
        units.append(("paren", " ".join(paren)))
    segments.append(units)
    return segments


def classify(text, entry, vocab, seen, follow=True, strict=False):
    """Subtitle level (or None) and group tokens of a SeaDex subtitle description.

    A group named alone is a fan script (3). A group described in parentheses
    gets the level of that description: 'choom (Modified NF)' is 2 and
    'Cytox (Restyled CR)' is 1. Official sources are 1, or 2 when the same
    segment says modified, edited or based on. A group listed in the same
    entry is looked up in its own sentence. Only groups that set the level
    become tokens: a group that only added typesetting ('Sunraku TS') or that
    the note compares against ('better than Judas') does not.
    """
    tokens, levels = set(), []
    if OWN_SUBS.search(text):
        levels.append(3)
    listed = {g.lower() for g in entry["groups"]}
    for units in split_units(text):
        words = [value for kind, value in units if kind == "word"]
        if any(canon(w) in OFFICIAL for w in words):
            levels.append(2 if EDIT.search(" ".join(words)) else 1)
        i = 0
        while i < len(units):
            kind, value = units[i]
            if kind == "paren":
                # A parenthetical that no group owns, e.g. 'subs (Modified CR ...)'.
                if any(canon(w) in OFFICIAL for w in value.split()):
                    levels.append(2 if EDIT.search(value) else 1)
                i += 1
                continue
            j = i
            while j < len(units) and units[j][0] == "word" and is_candidate(
                units[j][1],
                units[j - 1][1] if j and units[j - 1][0] == "word" else "",
                j + 1 < len(units) and units[j + 1][0] == "paren",
                vocab,
                strict,
            ):
                j += 1
            if j == i:
                i += 1
                continue
            group = " ".join(value for _, value in units[i:j])
            before = {canon(v) for k, v in units[max(i - 2, 0):i] if k == "word"}
            after = units[j] if j < len(units) else None
            # The parenthetical after 'Arid subs (modified kBaraka ...)' describes Arid.
            k = j
            while k < len(units) and units[k][0] == "word" and canon(units[k][1]) in SUBS_WORDS:
                k += 1
            paren = units[k][1] if k < len(units) and units[k][0] == "paren" else None
            if before & COMPARE_WORDS:
                pass  # e.g. 'better than Judas': not a source of these subs
            elif after and after[0] == "word" and canon(after[1]) in CONTRIB_WORDS:
                pass  # this group only added typesetting, songs or fixes
            else:
                level = None
                if follow and group.lower() in listed and group.lower() not in seen:
                    level, more, _ = subs_level(group, entry, vocab, seen)
                    tokens |= more
                if paren is not None:
                    paren_level, more = classify(paren, entry, vocab, seen, follow=False)
                    tokens |= more
                    level = paren_level if level is None else level
                tokens.add(group)
                levels.append(3 if level is None else level)
            if paren is not None:
                j = k + 1  # the parenthetical belongs to this group
            i = j
    return (max(levels) if levels else None), tokens


def subs_level(group, entry, vocab, seen=frozenset()):
    """Level, tokens and subs text of what SeaDex says one listed release carries."""
    seen = set(seen) | {group.lower()}
    desc = describe(group, entry["notes"])
    if desc is None:
        return None, {group}, None
    video, subs = split_video_subs(desc)
    video, subs = first_sentence(video), first_sentence(subs)
    words = re.findall(r"[^\s(),;&/+]+", subs)
    if not OWN_SUBS.search(subs) and not [w for w in words if canon(w) in OFFICIAL or not is_noise(w)]:
        # No subs named, e.g. 'Flugel is MTBB with dub': follow the release it builds on.
        for other in entry["groups"]:
            if other.lower() not in seen and re.match(rf"{re.escape(other)}(?!\w)", video, re.I):
                level, more, text = subs_level(other, entry, vocab, seen)
                # The rest can name more subs: 'Okay-Subs (JPN BD encode + GJM subtitles ...)'.
                rest_level, rest = classify(video, entry, vocab, seen | {other.lower()}, strict=True)
                level = rest_level if level is None else level
                return level, {group} | more | rest, f"{other} → {text}" if text else video
        # e.g. 'SiC is DSNP 4K DV P8 WEB-DL': the source names the subs
        level, more = classify(video, entry, vocab, seen, strict=True)
        return level, {group} | more, video
    level, more = classify(subs, entry, vocab, seen)
    return level, {group} | more, subs


def seadex_side(al_ids, seadex, vocab):
    entries, tokens, levels = [], set(), []
    for al_id in al_ids:
        entry = seadex.get(al_id)
        if not entry:
            continue
        best = []
        for group in entry["best"]:
            level, more, text = subs_level(group, entry, vocab)
            best.append({"group": group, "level": level, "subs": text})
            tokens |= more
            if level is not None:
                levels.append(level)
        entries.append({"anilist_id": al_id, "url": f"https://releases.moe/{al_id}/", "best": best})
    return entries, (max(levels) if levels else None), tokens


# ---------------------------------------------------------------- report


def verdict_for(your_level, your_tokens, entries, seadex_level, seadex_tokens):
    if not entries:
        return "no-seadex", None, []
    matched = sorted({canon(t) for t in your_tokens} & {canon(t) for t in seadex_tokens} - {""})
    if matched:
        return "have-seadex-subs", None, matched
    if your_level is None or seadex_level is None:
        return "check", None, []
    if seadex_level > your_level:
        return "upgrade", seadex_level - your_level, []
    if seadex_level >= 2 and your_level >= 2:
        return "different-fansub", None, []
    return "ok", None, []


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--json", action="store_true", dest="as_json")
    parser.add_argument("--all", action="store_true")
    parser.add_argument("--verdict", choices=VERDICT_ORDER)
    parser.add_argument("--refresh", action="store_true")
    args = parser.parse_args()

    base_url = os.environ.get("SONARR_URL", "http://localhost:8989")
    api_key = os.environ.get("SONARR_API_KEY")
    if not api_key:
        sys.exit("error: SONARR_API_KEY is not set")
    path_from, _, path_to = os.environ.get("MEDIA_MAP", "=").partition("=")

    raw = cached("seadex.json", load_seadex, args.refresh)
    seadex, vocab = {}, set()
    for item in raw:
        groups, best = [], []
        for torrent in (item.get("expand") or {}).get("trs") or []:
            group = torrent.get("releaseGroup") or ""
            if group and group not in groups:
                groups.append(group)
            if group and torrent.get("isBest") and group not in best:
                best.append(group)
            vocab.add(canon(group))
        seadex[item["alID"]] = {"notes": item.get("notes") or "", "groups": groups, "best": best or groups}
    anilist = {}
    for tvdb_id, season, al_id in cached("anime-list.json", load_anime_list, args.refresh):
        anilist.setdefault((tvdb_id, season), []).append(al_id)

    seasons = []
    for series in api_get(base_url, api_key, "series"):
        if "Anime" not in (series.get("genres") or []) and series.get("seriesType") != "anime":
            continue
        if (series.get("statistics") or {}).get("episodeFileCount", 0) == 0:
            continue
        by_season = {}
        for f in api_get(base_url, api_key, f"episodefile?seriesId={series['id']}"):
            if f["seasonNumber"] > 0:
                by_season.setdefault(f["seasonNumber"], []).append(f)
        for number, files in sorted(by_season.items()):
            by_group = {}
            for f in sorted(files, key=lambda f: f["relativePath"]):
                by_group.setdefault(f.get("releaseGroup") or "", []).append(f)
            samples = [group[len(group) // 2]["path"] for group in by_group.values()]
            seasons.append({"series": series, "season": number, "files": files,
                            "groups": sorted(g for g in by_group if g),
                            "samples": [path_to + p[len(path_from):] if path_from and p.startswith(path_from) else p
                                        for p in samples]})

    all_samples = sorted({p for s in seasons for p in s["samples"]})
    with ThreadPoolExecutor(4) as pool:
        headers = dict(zip(all_samples, pool.map(read_subtitle_tracks, all_samples)))

    results = []
    for s in seasons:
        readable = [headers[p] for p in s["samples"] if headers[p] is not None]
        your_level, your_tokens, heavy_ts, tracks = (None, set(), False, [])
        if readable:
            your_level = 0
            for file_tracks in readable:
                level, tokens, heavy, detail = analyze_tracks(file_tracks, s["series"]["title"])
                your_level = max(your_level, level)
                your_tokens |= tokens
                heavy_ts = heavy_ts or heavy
                tracks += detail
        al_ids = anilist.get((s["series"]["tvdbId"], s["season"]), [])
        entries, seadex_level, seadex_tokens = seadex_side(al_ids, seadex, vocab)
        verdict, gap, matched = verdict_for(your_level, your_tokens | set(s["groups"]),
                                            entries, seadex_level, seadex_tokens)
        results.append({
            "series": s["series"]["title"], "season": s["season"], "files": len(s["files"]),
            "release_groups": s["groups"], "verdict": verdict, "gap": gap, "matched": matched,
            "yours": {"level": your_level, "groups": sorted(your_tokens), "heavy_typesetting": heavy_ts,
                      "unreadable_samples": len(s["samples"]) - len(readable), "tracks": tracks},
            "seadex": {"level": seadex_level, "entries": entries},
        })

    counts = {v: sum(1 for r in results if r["verdict"] == v) for v in VERDICT_ORDER}
    if args.verdict:
        shown = [r for r in results if r["verdict"] == args.verdict]
    elif args.all:
        shown = results
    else:
        shown = [r for r in results if r["verdict"] in DEFAULT_VERDICTS]
    shown.sort(key=lambda r: (VERDICT_ORDER.index(r["verdict"]), -(r["gap"] or 0), r["series"], r["season"]))

    if args.as_json:
        json.dump(shown, sys.stdout, indent=2)
        print()
        return

    if shown:
        header = f"{'Series':<30} {'S':>2} {'Eps':>3}  {'Yours':<24} {'SeaDex best':<46} {'Gap':>3}  {'Verdict':<16} Link"
        print(header)
        print("-" * len(header))
    for r in shown:
        yours = r["yours"]
        mine = "?" if yours["level"] is None else f"L{yours['level']} " + ",".join(yours["groups"][:3])
        mine += " +TS" if yours["heavy_typesetting"] else ""
        # Show the best release with the highest level, with its own level, text and entry.
        best = [(b, e["url"]) for e in r["seadex"]["entries"] for b in e["best"]]
        theirs, link = "-", ""
        if best:
            top, link = max(best, key=lambda pair: -1 if pair[0]["level"] is None else pair[0]["level"])
            level = "?" if top["level"] is None else f"L{top['level']}"
            theirs = f"{level} {top['group']}: {top['subs'] or '(no note)'}"
        elif r["seadex"]["entries"]:
            link = r["seadex"]["entries"][0]["url"]
        print(f"{r['series'][:30]:<30} {r['season']:>2} {r['files']:>3}  {mine[:24]:<24} {theirs[:46]:<46}"
              f" {r['gap'] or '':>3}  {r['verdict']:<16} {link}")
    summary = ", ".join(f"{counts[v]} {v}" for v in VERDICT_ORDER)
    print(f"\n{len(results)} anime season(s): {summary}.")
    if len(shown) < len(results):
        print(f"{len(results) - len(shown)} not listed; use --all or --verdict to see them.")


if __name__ == "__main__":
    main()
