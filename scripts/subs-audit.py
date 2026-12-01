#!/usr/bin/env python3
"""Audit anime subtitles in Sonarr against SeaDex's recommended releases.

Read-only: issues only GET requests against the Sonarr API, reads the track
headers of one sample file per season and release group with `mkvmerge -J`
(no full file reads), and downloads the public SeaDex list and the Fribb
TVDB-to-AniList map. Both downloads are cached for 24 hours, and no library
titles are sent.

Both sides of each season get a subtitle level:
  3  fan script: a fansub group's own script
  2  fan-edited official: an official script edited by a fansub group
  1  official: official subs, also restyled or with extra typesetting only
  0  none: no English dialogue track in the file (signs and songs tracks and
     sidecar files do not count)

Usage:
  SONARR_URL=http://sonarr:8989 SONARR_API_KEY=xxx \\
  SONARR_MOUNTS=/data/tvshows=/mnt/storage/media/tvshows subs-audit.py [options]

SONARR_MOUNTS holds one container=host path pair per line, as `docker inspect`
gives them for the Sonarr container. Sonarr's file paths are mapped through it.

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
from typing import NamedTuple

SEADEX_URL = (
    "https://releases.moe/api/collections/entries/records?perPage=500&page={page}"
    "&expand=trs&fields=alID,notes,expand.trs.releaseGroup,expand.trs.isBest"
)
ANIME_LIST_URL = (
    "https://raw.githubusercontent.com/Fribb/anime-lists/master/anime-list-full.json"
)
CACHE_DIR = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "subs-audit"
CACHE_HOURS = 24
HEAVY_TS_EVENTS = 1500

VERDICT_ORDER = ["upgrade", "different-fansub", "check", "have-seadex-subs", "ok", "no-seadex"]
DEFAULT_VERDICTS = {"upgrade", "different-fansub", "check"}

ALIASES = {"goodjobmedia": "gjm", "bluraydesuyo": "damedesuyo", "ddy": "damedesuyo"}


def canon(word):
    key = re.sub(r"[^a-z0-9]", "", word.lower())
    return ALIASES.get(key, key)


def word_set(text):
    return {canon(word) for word in text.split()}


STOP = word_set("""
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
""")

SUBS_WORDS = word_set("subs sub subtitles subtitle script scripts")
COMPARE_WORDS = word_set("than over unlike vs versus instead compared except not")
MODIFIER_WORDS = word_set("modified restyled edited heavily")

OFFICIAL = word_set("""
cr crunchyroll funimation funi nf netflix amzn amazon prime primevideo hidive hidi
dsnp disney disneyplus hulu max hbo hbomax usbd jpbd jpnbd bluray vrv adn aniplex
sentai kodansha kadokawa official officialsubs abema bilibili bglobal iqiyi muse
anione youtube apple atvp appletv erairaws erai horriblesubs subsplease dvd r1 r2
itbd toho web
""")

EDIT = re.compile(r"\b(modified|modifed|edited|edits|heavily|retranslat\w*|based on|fansub treatment)\b", re.I)
OWN_SUBS = re.compile(r"\bown (subs|translation|script)\b", re.I)
CONTRIB_WORDS = word_set("""
ts kfx fx songs song signs op ed typesetting styling karaoke lyrics fixes fix qc
edits timing retiming credits chroma audio dub
""")
NUMERIC = re.compile(r"(?:e|ep|s|op|ed|v|part|cour)?\d+p?")
OFFICIAL_BASE_TITLE = re.compile(r"english \(us\)|crunchyroll|erai-raws|horriblesubs|subsplease|^cr\b|cc subtitle", re.I)
CREDIT_KEYS = (
    "original script", "original translation", "original editing", "original timing",
    "original typesetting", "original translation checking", "script updated by",
)
TEXT_CODECS = ("S_TEXT/ASS", "S_TEXT/SSA", "S_TEXT/UTF8", "S_ASS", "S_SSA")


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
    path = CACHE_DIR / name
    if not refresh and path.exists() and time.time() - path.stat().st_mtime < CACHE_HOURS * 3600:
        try:
            return json.loads(path.read_text())
        except json.JSONDecodeError:
            pass
    data = loader()
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(data))
    os.replace(temp, path)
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


def name_tokens(text):
    pieces = re.split(r"[\[\]()/,&+@_|:;]|\s+-\s+|\bw/|\bwith(?:out)?\b|\band\b", text or "", flags=re.I)
    tokens = []
    for piece in pieces:
        words = [w for w in piece.split() if not is_noise(w)]
        if words:
            tokens.append(" ".join(words))
    return tokens


def script_info(props):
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
    return tokens


def title_tokens(title, series_title):
    if not title or OFFICIAL_BASE_TITLE.search(title):
        return []
    bracket_tags = re.findall(r"\[([^\]]+)\]", title)
    untagged = re.sub(r"\[[^\]]*\]", " ", title)
    before_episode_number = re.split(r"\s+-\s+|\d", untagged)[0]
    tokens = [t for tag in bracket_tags for t in name_tokens(tag)] + name_tokens(before_episode_number)
    return [t for t in tokens if not is_show_name(t, series_title)]


def is_show_name(token, series_title):
    key, show = canon(token), canon(series_title)
    if not key or not show:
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
        return bool(ENGLISH_HINT.search(name)) or "english" in script_info(props).get("title", "").lower()
    return bool(re.search(r"\beng(lish)?\b", name, re.I))


def is_partial(props):
    """Only the track name counts: muxers often set the forced flag on the full
    dialogue track so that players show it with Japanese audio.
    """
    name = props.get("track_name") or ""
    return bool(PARTIAL_TRACK.search(name)) and not re.search(r"\b(full|dialog(ue)?)\b", name, re.I)


def host_path(path, mounts):
    matches = [(inside, outside) for inside, outside in mounts if path.startswith(inside.rstrip("/") + "/")]
    if not matches:
        return path
    inside, outside = max(matches, key=lambda pair: len(pair[0]))
    return outside + path[len(inside):]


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
            track_tokens = (name_tokens(name) + credit_tokens(info, official_base)
                            + title_tokens(info.get("title", ""), series_title))
            if track_tokens:
                track_level = 2 if official_base else 3
        level = max(level, track_level)
        tokens.update(track_tokens)
        detail.append({"name": name, "codec": props.get("codec_id"), "language": props.get("language"),
                       "events": events, "level": track_level, "groups": track_tokens})
    return level, tokens, heavy_ts, detail


class Unit(NamedTuple):
    text: str
    is_paren: bool


SOURCE, COMPARED, CONTRIBUTOR = "source", "compared", "contributor"


class Mention(NamedTuple):
    name: str
    role: str
    description: str | None


class Subs(NamedTuple):
    level: int | None
    groups: set
    text: str | None


def description_of(group, notes):
    group_and_others = rf"{re.escape(group)}(?:\s*(?:,|\band\b)\s*[^\s,]+)*"
    sentence = re.compile(rf"(?:^|[\s:,]){group_and_others}\s+(?:is|are)\s+(.+)$", re.I)
    for line in notes.splitlines():
        match = sentence.search(line)
        if match:
            return match.group(1).strip()
    return None


def split_video_subs(desc):
    depth = 0
    for i, char in enumerate(desc):
        depth += char == "("
        depth -= char == ")"
        if char == "+" and depth == 0:
            return desc[:i], desc[i + 1:]
    return desc, ""


def first_sentence(text):
    return re.split(r"\.\s+(?=[A-Z])", text)[0].strip()


def looks_like_group(word, previous, before_paren, vocab, known_groups_only):
    """In a video description ('DSNP 4K DV P8 WEB-DL'), only known release groups count."""
    if is_noise(word):
        return False
    if known_groups_only:
        return canon(word) in vocab
    return (canon(word) in vocab or bool(re.search(r"[A-Z0-9]", word)) or before_paren
            or canon(previous) in MODIFIER_WORDS)


def split_segments(text):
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
                units.append(Unit(" ".join(paren), is_paren=True))
                paren = []
        elif depth:
            paren.append(item)
        elif item in (",", ";", "&", "/") or item.lower() == "and":
            segments.append(units)
            units = []
        else:
            units.append(Unit(item, is_paren=False))
    if paren:
        units.append(Unit(" ".join(paren), is_paren=True))
    segments.append(units)
    return segments


def read_segment(units, vocab, known_groups_only):
    """'better than Judas' is compared, 'Sunraku TS' is a contributor, and
    'Arid subs (modified kBaraka)' gives the parenthetical to Arid.
    """
    mentions, loose_parens = [], []
    i = 0
    while i < len(units):
        if units[i].is_paren:
            loose_parens.append(units[i].text)
            i += 1
            continue
        end = i
        while end < len(units) and not units[end].is_paren and looks_like_group(
            units[end].text,
            units[end - 1].text if end and not units[end - 1].is_paren else "",
            end + 1 < len(units) and units[end + 1].is_paren,
            vocab,
            known_groups_only,
        ):
            end += 1
        if end == i:
            i += 1
            continue
        previous = {canon(u.text) for u in units[max(i - 2, 0):i] if not u.is_paren}
        following = units[end] if end < len(units) else None
        paren_at = end
        while paren_at < len(units) and not units[paren_at].is_paren and canon(units[paren_at].text) in SUBS_WORDS:
            paren_at += 1
        owns_paren = paren_at < len(units) and units[paren_at].is_paren
        if previous & COMPARE_WORDS:
            role = COMPARED
        elif following and not following.is_paren and canon(following.text) in CONTRIB_WORDS:
            role = CONTRIBUTOR
        else:
            role = SOURCE
        name = " ".join(u.text for u in units[i:end])
        mentions.append(Mention(name, role, units[paren_at].text if owns_paren else None))
        i = paren_at + 1 if owns_paren else end
    return mentions, loose_parens


def official_level(text):
    if not any(canon(w) in OFFICIAL for w in text.split()):
        return None
    return 2 if EDIT.search(text) else 1


def subs_in(text, entry, vocab, seen, follow=True, known_groups_only=False):
    """A group alone is level 3. A described group takes the level of its
    description: 'choom (Modified NF)' is 2, 'Cytox (Restyled CR)' is 1.
    An official source is 1, or 2 when the note says modified or edited.
    """
    groups, levels = set(), []
    if OWN_SUBS.search(text):
        levels.append(3)
    listed = {g.lower() for g in entry["groups"]}
    for units in split_segments(text):
        mentions, loose_parens = read_segment(units, vocab, known_groups_only)
        levels.append(official_level(" ".join(u.text for u in units if not u.is_paren)))
        levels += [official_level(paren) for paren in loose_parens]
        for mention in mentions:
            if mention.role != SOURCE:
                continue
            level = None
            if follow and mention.name.lower() in listed and mention.name.lower() not in seen:
                found = release_subs(mention.name, entry, vocab, seen)
                level, groups = found.level, groups | found.groups
            if mention.description is not None:
                described = subs_in(mention.description, entry, vocab, seen, follow=False)
                groups |= described.groups
                level = described.level if level is None else level
            groups.add(mention.name)
            levels.append(3 if level is None else level)
    levels = [level for level in levels if level is not None]
    return Subs(max(levels) if levels else None, groups, text)


def names_subs(text):
    words = re.findall(r"[^\s(),;&/+]+", text)
    return bool(OWN_SUBS.search(text)) or any(canon(w) in OFFICIAL or not is_noise(w) for w in words)


def base_release(video, entry, seen):
    for other in entry["groups"]:
        if other.lower() not in seen and re.match(rf"{re.escape(other)}(?!\w)", video, re.I):
            return other
    return None


def release_subs(group, entry, vocab, seen=frozenset()):
    """Notes read '<group> is <video>+<subs>'. When no subs are named
    ('Flugel is MTBB with dub'), the release takes the subs of its base release.
    """
    seen = set(seen) | {group.lower()}
    description = description_of(group, entry["notes"])
    if description is None:
        return Subs(None, {group}, None)
    video, subs = (first_sentence(part) for part in split_video_subs(description))
    if names_subs(subs):
        found = subs_in(subs, entry, vocab, seen)
        return found._replace(groups=found.groups | {group})
    base = base_release(video, entry, seen)
    if base is None:
        found = subs_in(video, entry, vocab, seen, known_groups_only=True)
        return found._replace(groups=found.groups | {group})
    inherited = release_subs(base, entry, vocab, seen)
    rest = subs_in(video, entry, vocab, seen | {base.lower()}, known_groups_only=True)
    level = rest.level if inherited.level is None else inherited.level
    text = f"{base} → {inherited.text}" if inherited.text else video
    return Subs(level, {group} | inherited.groups | rest.groups, text)


def seadex_side(al_ids, seadex, vocab):
    entries, tokens, levels = [], set(), []
    for al_id in al_ids:
        entry = seadex.get(al_id)
        if not entry:
            continue
        best = []
        for group in entry["best"]:
            found = release_subs(group, entry, vocab)
            best.append({"group": group, "level": found.level, "subs": found.text})
            tokens |= found.groups
            if found.level is not None:
                levels.append(found.level)
        entries.append({"anilist_id": al_id, "url": f"https://releases.moe/{al_id}/", "best": best})
    return entries, (max(levels) if levels else None), tokens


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
    mounts = [line.split("=", 1) for line in os.environ.get("SONARR_MOUNTS", "").splitlines() if "=" in line]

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
                            "samples": [host_path(p, mounts) for p in samples]})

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
