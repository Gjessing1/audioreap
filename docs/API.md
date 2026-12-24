# JSON API (`/api/v1`)

For other apps that want music found, downloaded and reviewed. Written for Jellysonic, which plays
the library; audioreap is the engine behind it and keeps its own web UI for the detailed work.

Base address: `https://audioreap.gjessing.io/api/v1`. Every answer is JSON. New fields may appear at
any time, so ignore the ones you don't know.

## Signing in

Send the Navidrome sign-in the app already has. No separate account or key exists.

```
Authorization: Subsonic u=<username>&t=<token>&s=<salt>
```

`t` is Subsonic's `md5(password + salt)`; URL-encode the values. audioreap asks Navidrome whether
the sign-in is good, remembers the answer for 10 minutes and stores nothing. Only usernames in
`AUDIOREAP_API_USERS` get in. Any origin may call, including the TV's `file://`.

| Status | Meaning | The app should |
|---|---|---|
| 401 | Navidrome refused the sign-in | ask for the password again |
| 403 | this account may not use audioreap, or a signed link expired | hide the feature, or reload the list |
| 404 | not found (also: not visible to this user) | |
| 409 | someone else got there first, or it isn't possible | refresh and show `detail` |
| 422 | the request is malformed | |
| 503 | Navidrome, MusicBrainz, YouTube or the queue can't be reached | keep what it has; try later |
| 503 with `Retry-After` | nobody asked for this artist or album before, and MusicBrainz is slow | show that it is loading and ask again after that many seconds |

Errors look like `{"detail": "text for a person"}` (for 422, `detail` can be a list).

A user who can't see the private library in Navidrome doesn't see it here either: those albums
read as missing, their downloads are left out of the queue, and asking for one answers 409.

**Links.** Fields ending in `_url` that start with `/` are relative to `https://audioreap.gjessing.io`.
They are signed, so an `<img>`, `<audio>` or native player can use them without the header.
A 404 means there is no picture. Links to staged files (`stream_url`, `cover_url` of a job) last one
to two days.

## Discovery

IDs are MusicBrainz IDs: an artist's for artists, a **release group's** for albums, a recording's for
tracks. Navidrome's `musicBrainzId` on an artist is the same ID.

| Request | Answer |
|---|---|
| `GET /me` | `{user}` — is the sign-in good, is audioreap up |
| `GET /search?q=` | `{artists, albums}` from all of MusicBrainz |
| `GET /artists/lookup?name=` | `{id, name}` — for artists that only have a name, such as Navidrome's similar artists; 404 if unknown |
| `GET /artists/{id}` | the artist and every release, oldest first; `complete` is false when more of them are still to be looked up |
| `GET /artists/{id}?early=true` | the same, but for an artist nobody asked for before it answers as soon as the official albums and EPs are known. Show them, then ask again without `early` for the rest |
| `GET /artists/{id}/related` | `{artists}` — members, side projects, collaborations, each with a `relation` |
| `GET /albums/{id}` | the track list, with `in_library` and any unfinished `job` per track |
| `GET /discover` | `{artists}` we don't have, connected to ours, each with `reasons`; slow the first time |
| `GET /genres/{genre}` | `{artists}` |

An artist in a list: `{id, name, in_library, image_url, …}`. An album on an artist page:

```json
{
  "id": "1b022e01-…", "title": "In Utero", "year": 1993, "type": "Album",
  "cover_url": "/api/v1/images/albums/1b022e01-…?sig=…",
  "library": null,
  "status": {"state": "downloading", "tracks_in_library": 0,
             "download": {"id": "…", "total": 12, "active": 5, "needs_review": 7, "done": 0, "failed": 0}}
}
```

- `type` is `Album`, `Single`, `EP`, `Live`, `Compilation`, `Remix`, … or `Other`.
- `library` is filled in for albums we have: `{title, year, musicbrainz_release_id}`, as written to
  the files. Navidrome's `musicBrainzId` on an album is that release ID, not the release group's.
- `status.state` is one of `missing`, `queued`, `downloading`, `needs_review`, `failed`, `in_library`.
  An album with only some tracks is `in_library`; compare `tracks_in_library` with the track list and
  offer the rest.

Discographies, relations and track lists are cached on the server and answered at once whatever
their age. Anything older than 60 days is refreshed behind the answer. Covers and pictures are kept.

## Downloads

| Request | What it does |
|---|---|
| `POST /albums/{id}/download` | queue the tracks we lack |
| `POST /albums/{id}/tracks/{recording_id}/download` | queue one track; takes a few seconds |
| `GET /albums/status?ids=a,b,c` | `{albums: {id: status}}` for albums that were ever asked for; poll this |
| `GET /sources?q=&offset=` | `{sources: [{url, title, artist, duration, thumbnail_url, in_library}]}` from YouTube |
| `POST /sources/download` | body `{url, title?, artist?, duration?, thumbnail_url?}`: a result from `/sources`, or a pasted YouTube, SoundCloud or Bandcamp link |

An album download answers `{created, status}`; a single song answers `{created, job: {id, state}}`.
Pressing twice, or on two devices, queues an album once: the second answer has `created: false` and
the current status. A failed album can be asked for again.

## Songs to replace

A song that is the wrong version (live instead of studio, clean instead of explicit) can be marked. Nothing is
downloaded: somebody picks another source in audioreap's Jobs page, under Jellysonic, and the mark goes away by
itself once the new file is in the library.

| Request | What it does |
|---|---|
| `GET /replacements` | `{replacements}`: everything marked and not replaced yet, by any user |
| `POST /replacements` | body `{id, title, artist, album?, duration?, reason, note?}`, as Navidrome describes the song and with its `id`; answers `{created, replacement}`. Marking a song again changes the reason and the note |
| `DELETE /replacements/{id}` | take the mark away (the mark's own `id`, not the song's); 204 |

`reason` is one of `studio`, `live`, `explicit`, `clean`, `quality`, `wrong`, `other`.

```json
{"id": "…", "song_id": "…", "title": "Lithium", "artist": "Nirvana", "album": "Nevermind", "reason": "studio",
 "note": null, "requested_by": "anna", "state": "marked", "created_at": "2026-12-24T15:00:00Z"}
```

`state` is `marked`, `downloading` or `needs_review`. A replacement that fails or is rejected makes it `marked` again.

## Queue and review

Nothing reaches the library before someone approves it. In audioreap's own Jobs page, what was asked for through
this API has a queue of its own, Jellysonic.

`GET /jobs?view=review|active|failed|completed&limit=100` answers `{counts, jobs, albums}`. `counts`
has `review`, `active` and `failed`. `albums` names the albums that the jobs' `album_job_id` points
to; in the active view it also lists albums whose tracks haven't been created yet.

```json
{
  "id": "…", "view": "review", "state": "needs_review", "progress": null,
  "title": "Heart-Shaped Box", "artist": "Nirvana", "album": "In Utero", "album_job_id": "…",
  "error": null, "created_at": "2026-12-22T20:00:00Z", "updated_at": "2026-12-22T20:01:00Z",
  "actions": ["approve", "reject"],
  "review": {
    "confidence": "verified", "reason": "Ready to approve — audio fingerprint confirmed the match",
    "source": {"url": "https://…", "title": "…", "channel": "…", "duration": "4:41", "hints": []},
    "stream_url": "/api/v1/jobs/…/stream?exp=…&sig=…", "cover_url": "/api/v1/jobs/…/cover?exp=…&sig=…"
  }
}
```

`confidence` is `verified`, `probable` or `flagged`; show `reason` for the last two. Offer exactly the
`actions` listed:

| Request | What it does |
|---|---|
| `POST /jobs/{id}/approve` | tag the file and move it into the library; can take several seconds |
| `POST /jobs/approve` | body `{ids}`; answers 202 `{accepted}` at once and works on. Poll the queue: a job that fails stays in review with `error` set |
| `POST /jobs/{id}/reject` | move the file to Trash |
| `POST /jobs/{id}/restore` | undo a rejection |
| `POST /jobs/{id}/retry` | download again from the same source |
| `POST /jobs/{id}/cancel` | stop a download |
| `DELETE /jobs/{id}` | `dismiss`: forget a finished job; the music stays |
| `GET /jobs/{id}` | one job |

Correcting tags, picking another source, matching to another recording, choosing the private library
and importing playlists are done in audioreap itself (`/jobs`, `/playlists`).

## Deploying it

Two settings outside this repository open the API to other apps. Without them it stays closed:

- `AUDIOREAP_API_USERS=name,name` in the environment: the Navidrome users who may use it. When empty,
  only the account audioreap itself uses.
- `/api/v1/*` must bypass the single sign-on in front of audioreap, because an app can't follow a
  login redirect. Every route checks the caller's Navidrome sign-in itself.
