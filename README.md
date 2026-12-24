# vinspl

Split a recording of one vinyl album side into tagged track files.

    python3 vinspl.py "Side B.wav" -a "Fleetwood Mac" -A "Rumours"

1. Looks up vinyl releases of the album on MusicBrainz (compares up to 5 pressings, cached in ~/.cache/vinspl).
2. Measures where the music starts and ends in the file and picks the side whose listed length fits best (or use `--side B`).
3. Scales the listed track lengths to the file and, near each expected boundary, cuts in the quietest stretch (gap between tracks), reporting a confidence per cut.
4. Writes one file per track (ALAC .m4a by default, with front cover art) with title, artist, album, album-wide track number, disc, year and MusicBrainz ids.

Needs Python 3.9+ and ffmpeg (`brew install ffmpeg`). No Python packages.

Useful flags: `--dry-run` (show cuts only), `--cue` (write a .cue sheet), `-f mp3|m4a|alac|wav`,
`--release <mbid>` (pin a pressing), `--tracklist tracks.json` (offline: `[{"side":"A","title":"...","length":"3:45"}]`),
`--gap start|end|middle`, `--name "{num} {title}"`. Several side files can be passed at once; later files stick to the pressing chosen for the first.

## Discogs

- `--discogs 249504` (or a discogs.com release URL) uses that Discogs release. No token needed.
- `--source discogs -a "Artist" -A "Album"` searches Discogs. Searching needs a free personal access token from https://www.discogs.com/settings/developers, saved in `~/.config/vinspl/discogs_token` or `$DISCOGS_TOKEN`.
- With the default `--source auto`, it tries MusicBrainz first, then Discogs if MusicBrainz has no usable vinyl tracklist and a token is set up.
- Many Discogs releases list no track lengths. Then sides are assigned in file order (use `--side` to override) and cuts come from the clearest gaps alone, so a quiet passage inside a track can be mistaken for a gap: check with `--dry-run`.
- Cover art comes from the release's primary Discogs image (needs the token), then the Cover Art Archive, then a `cover.jpg` next to the recording.

## License

MIT, see [LICENSE](LICENSE).
