# scripts

helper scripts for the stack. paths below are relative to the repo root, but
each script resolves the repo root itself, so it can be run from anywhere.

everything here is a read-only report except the three `tautulli-*.py` repair
scripts, which can write to tautulli's database — all three report and exit
unless `--apply` is passed.

## listing ports

to see which ports are in use across all services:

```
bash scripts/list-ports.sh
```

## season audit

read-only report of sonarr seasons that were downloaded episode-by-episode (mixed release groups, video formats, qualities, files imported outside the season's main batch) and are good candidates for replacing with a season pack via an interactive season search:

```
bash scripts/season-audit.sh
```

the wrapper resolves the ts-sonarr container ip and reads the sonarr api key from `${CONFIG_ROOT}/Sonarr/Config/config.xml`, so no configuration is needed. arguments pass through to the underlying python script:

```
bash scripts/season-audit.sh --min-score 10   # only the worst offenders
bash scripts/season-audit.sh --json           # full detail (groups, formats, batches, audio) as json
bash scripts/season-audit.sh --all            # include seasons that look like packs
```

the `MultiAud` column counts files with 2+ audio languages — useful for spotting anime seasons missing dual audio. seasons with missing episodes, specials, unmonitored seasons, and currently-airing seasons are excluded.

the `Strays` column counts files that arrived outside the season's largest import batch (imports more than 24h apart start a new batch). a season pack lands as one batch, so strays are what piecemeal downloading actually looks like — unlike the raw `Span`, which a single late re-import inflates forever.

`Fmts` counts distinct video *formats*, not sonarr's codec labels. sonarr reports `x265`/`h265` (and `x264`/`h264`/`AVC`) for the same format depending on the file's mkv codec tag and scene name rather than on how it was encoded, so the labels split identical encodes; the audit folds them to `hevc`/`avc` before counting.

## movie audit

read-only report of radarr movies whose file does not fit their quality profile. use it as a worklist: fix a movie in radarr, then run the audit again.

```
bash scripts/movie-audit.sh
bash scripts/movie-audit.sh --issue banned-group   # one issue only
bash scripts/movie-audit.sh --json                 # full detail, including all custom formats
```

the wrapper finds radarr the same way as the season audit, so no configuration is needed.

each movie gets one row, for its first issue in this order:

- **default profile** (`default-profile`): the movie is on a radarr built-in profile (Any, HD-1080p, ...). the detail gives the profilarr profile for the file.
- **wrong profile** (`wrong-profile`): the profile does not allow the file's quality, for example a 2160p file on 1080p Compact.
- **banned group** (`banned-group`): the release group is on a profilarr ban list (YTS, YIFY, FGT, ...).
- **excluded format** (`excluded-format`): the profile rejects a format of the file, for example HDR or lossless audio on 1080p Compact, or HEVC on 1080p Remux.
- **language** (`language`): the file trips "Not Original or English". if radarr has the language as Unknown, it is a false positive. set the language in radarr's manage files.
- **no release group** (`no-group`): radarr has no release group for the file, and the profile rejects that.
- **no tier match** (`no-tier`): the file has no rejected format, but no tier format of the profile matches it. radarr shows no warning for these files.

every issue from banned group down means that the file's custom-format score is below the profile's minimum (200,000 on every profilarr profile). radarr does not grab a release with that score, so it rejects the same release if it appears again.

the profile rules for a file are:

- a 1080p or 720p encode, or a 1080p web release, goes to 1080p Compact.
- a 1080p remux goes to 1080p Remux.
- a 2160p encode or web release goes to 2160p Efficient.
- a 2160p remux goes to 2160p Remux.
- below 720p, there is no rule. choose a profile manually.

the audit reads the resolution from the file's media info, not from the quality label, because some labels are wrong. a 1080p `Remux-1080p` file in HEVC gets the note "re-encoded, not a real remux": 1080p blu-rays are never HEVC, so the file was re-encoded after download.

to accept a movie as it is, add the radarr tag `audit-ok` to it. the audit skips tagged movies and shows how many it skipped.

## subs audit

read-only report that compares the english subtitles of each anime season in sonarr with the release that [seadex](https://releases.moe) recommends. use the upgrade rows as a worklist for manual downloads.

```
bash scripts/subs-audit.sh
bash scripts/subs-audit.sh --verdict upgrade   # one verdict only
bash scripts/subs-audit.sh --all               # every season, matches too
bash scripts/subs-audit.sh --json              # full detail, with every subtitle track
bash scripts/subs-audit.sh --refresh           # download the seadex data again
```

the wrapper finds sonarr the same way as the season audit. it also needs `mkvmerge`, from `sudo apt install mkvtoolnix`.

the audit uses three sources:

- sonarr gives the anime series (genre `Anime` or series type anime) and their files. specials are not included.
- `mkvmerge -J` reads the track headers of one file for each season and release group. it does not read the full file.
- seadex gives its recommended releases, and the [Fribb anime-lists](https://github.com/Fribb/anime-lists) map links tvdb seasons to seadex entries. the audit keeps both downloads for 24 hours in `~/.cache/subs-audit/`. it sends no titles from the library.

each side gets a subtitle level:

| level | your files | seadex's best release |
|---|---|---|
| 3 | a track names a fansub group, and the script does not start from an official file. | the note names a fansub group and no official source. |
| 2 | a track names a fansub group, but the script header shows a crunchyroll, erai-raws or horriblesubs base. | the note says "modified CR", "fansub based on CR" or "full fansub treatment". |
| 1 | the english dialogue subs name no group. | the subs are official. they can be restyled or have extra typesetting. |
| 0 | the file has no english dialogue track. signs and songs tracks, and sidecar `.srt` files from bazarr, do not count. | — |

only dialogue tracks set your level. a signs and songs track that names a group does not tell who made the dialogue subs. a track with no language tag counts as english only when its name has a word such as `english`, `full`, `dialogue` or `subtitles`, or its script title has `english`. a track with no language tag and no name does not count.

`+TS` after your level means that an english track has more than 1,500 lines in an episode. official tracks have about 250 to 450 lines, so a high count shows heavy typesetting.

each season gets one verdict:

- **upgrade** (`upgrade`): seadex's level is higher than yours. `Gap` is the difference, and the table sorts by it.
- **different fansub** (`different-fansub`): both sides have fansubs, from different groups. compare them manually.
- **check** (`check`): the seadex entry has no note that the audit can read. open the link.
- **have seadex subs** (`have-seadex-subs`): your track names, script credits or release group contain a group that seadex names for its best subs. a re-encode that carries the seadex subs gets this verdict too.
- **ok** (`ok`): seadex's best release has official subs, and yours are as good.
- **no seadex** (`no-seadex`): seadex has no entry for the season.

the default output shows upgrade, different fansub and check. `Link` opens the seadex entry, and its notes tell which subs each release uses.

the levels are estimates from track names, script headers and free-text notes. before you download an upgrade, read the seadex note. known limits:

- the audit reads one sample file for each release group in a season.
- a muxer tag on official subs, such as `[LUMi]`, gives a file level 2 or 3.
- a short seadex note, such as "+Kaizoku", gives level 3, also when that group edits official subs.

## watch history

tautulli's web ui lists individual plays but can't group them, so this rolls episode plays up per series:

```
python3 scripts/watch-history.py --user <name>
```

it reads `${CONFIG_ROOT}/Tautulli/Config/tautulli.db` directly, opened read-only so it is safe to run while the container is live. omit `--user` for all users.

```
python3 scripts/watch-history.py --users                        # list usernames in the history
python3 scripts/watch-history.py --user me --sort hours --top 20
python3 scripts/watch-history.py --user me --since 2026-01-01
python3 scripts/watch-history.py --user me --movies             # group movies instead of episodes
python3 scripts/watch-history.py --user me --json
```

`plays` counts every play event (a rewatched or resumed episode counts more than once); `eps` counts distinct episodes. `hours` is play time minus time paused.

tautulli stores the title as it was at play time, so a show renamed upstream, or removed and re-added to the library, would otherwise split across several rows. each rating key is resolved to its most recent title, and titles differing only in case are folded onto the newest spelling, so a renamed show reports under the title it goes by now.

## regrouping watch history after a server migration

fixes history rows that display the wrong show — the grouped history list shows one title while clicking the row opens a different one (e.g. Apocalypse Hotel S1E2 listed as Adventure Time S8E7).

the cause is that plex `rating_key`s are server-local. tautulli decides whether a play continues an earlier one by finding the previous play of the same rating key by the same user, with no time limit, so once history is imported from an old server the new server's keys collide with the imported ones and a play can be grouped onto unrelated content. tautulli's own "regroup play history" replays that same rating-key match and re-derives the same wrong grouping, so it can't repair it.

this regroups on `guid` (`plex://episode/...`) instead, which identifies content regardless of which server indexed it:

```
python3 scripts/tautulli-regroup-history.py                 # report what would change
python3 scripts/tautulli-regroup-history.py --verbose       # list every changed row
python3 scripts/tautulli-regroup-history.py --json
python3 scripts/tautulli-regroup-history.py --apply         # write the new reference_ids
```

it reports and exits unless `--apply` is given. with `--apply` it refuses to run while the tautulli container is up (pass `--force` to override) and takes a sqlite-level backup into `${CONFIG_ROOT}/Tautulli/Config/backups/` first. restart tautulli afterwards.

the report splits changes three ways: rows **grouped onto different content** (the visible bug), rows **newly grouped** onto the same content (a resume that the migration's key change had split into two entries), and rows **moved to a different group** of the same content.

this fixes the stored grouping but not the cause: tautulli itself still groups new plays by rating key, so while colliding keys remain in the database the bug can recur. `tautulli-remap-rating-keys.py` below removes the collisions themselves; run it after this one.

## remapping rating keys after a server migration

the root-cause companion to the regroup script. plex rating keys are server-local, so history imported from an old server holds keys that the current server hands out to unrelated content — every lookup tautulli does by rating key (click-throughs, play grouping, library filtering) can land on the wrong item, and new plays can collide with imported rows forever.

this rewrites the keys on imported rows (identified by a section_id that no longer exists on the current server) to refer to the current plex server, resolving each row in three tiers:

- **remap** — the row's guid exists in the current library: all keys and the section id are pointed at the current item. history becomes fully correct, click-throughs included.
- **fallback** — the guid is gone but the item is still findable: episodes by (show, season, episode) with the show anchored via a sibling episode's guid or exact title, accepted only when the episode title also matches; movies by exact title + year. the title check stops a re-matched show with different ordering from linking silently to the wrong content.
- **shift** — content no longer in the library: keys are moved up by 100,000,000 so they can never collide with a real key. titles and stats stay intact; the click-through stays dead, which it already was.

native rows are untouched except to heal ones whose item was deleted and re-added since the play. `local://` guids are never trusted as identity — plex numbers them per server, so an imported one matching a current item is coincidence, not the same content. rows of one imported item always share a verdict (matched by guid within their old section), so differing metadata snapshots can't send one play to the live item and its sibling to the dead range. limits: only movie and show libraries are fetched, so imported music/photo history can only shift; live-tv rows are left alone entirely.

```
python3 scripts/tautulli-remap-rating-keys.py               # report what would change
python3 scripts/tautulli-remap-rating-keys.py --verbose     # list every row
python3 scripts/tautulli-remap-rating-keys.py --json
python3 scripts/tautulli-remap-rating-keys.py --apply       # write the new keys
```

same safety rails as the regroup script: dry run by default, refuses to `--apply` while the container runs (`--force` overrides), sqlite-level backup into `backups/` first, and re-running after an apply is a no-op. needs the plex server reachable (address and token are read from tautulli's `config.ini`). stale keys also remain in `recently_added`, which tautulli only consults to dedupe notifications for newly added items — harmless, so it is left alone. it does not change the stored image paths, so run `tautulli-fix-image-paths.py` after it.

## fix poster paths after a key remap

tautulli saves the image paths of each play (`thumb`, `parent_thumb`, `grandparent_thumb`, `art`) as `/library/metadata/<rating key>/...`, and its image proxy reads the rating key from the path, not from the row. the remap script changes the key columns but not these paths. after a remap, old plays show the poster of the item that now has the old key — for example, a star wars image on severance.

this script changes the key in each path to the current key of the row. it reads only the database and does not contact plex:

```
python3 scripts/tautulli-fix-image-paths.py               # report what would change
python3 scripts/tautulli-fix-image-paths.py --verbose     # list every changed path
python3 scripts/tautulli-fix-image-paths.py --json
python3 scripts/tautulli-fix-image-paths.py --apply       # write the new paths
```

run it after the remap script. it has the same safety rails as the other two scripts. rows that already agree with their keys do not change, so a re-run is a no-op. content that is gone from the library keeps its shifted key, so tautulli shows its placeholder poster for it.
