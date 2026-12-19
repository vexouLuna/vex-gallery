# vex-gallery

<!-- conventions:begin: synced from vexouLuna/conventions; edit it there, then run `conventions sync` -->
[![CI](https://github.com/vexouLuna/vex-gallery/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/vexouLuna/vex-gallery/actions/workflows/ci.yml?query=branch%3Amain)
[![version](https://img.shields.io/github/v/tag/vexouLuna/vex-gallery?sort=semver&label=version)](https://github.com/vexouLuna/vex-gallery/tags)
[![conventions v4.3.0](https://img.shields.io/badge/conventions-v4.3.0-blue)](https://github.com/vexouLuna/conventions/tree/v4.3.0)
<!-- conventions:end -->

The service behind a small photo album of cats: it takes the owner's uploads, knows which cats are in which
photo, sorts and filters them, and gives shared links their previews. The site in front of it is separate.

FastAPI over Postgres, with the pictures as files in one directory. Signing in, likes and comments belong to
[vex-auth](https://github.com/vexouLuna/vex-auth); this service only asks it who is uploading and how many likes
and comments each photo has.

## How it works

- **Uploads** are saved as two JPEGs, about 1600 and 480 px. The original is not kept, and neither is any metadata:
  a phone's photo says where it was taken. Colours are converted to sRGB and sideways photos turned first. JPEG, PNG and
  WebP, up to 40 MB and 110 megapixels.
- **The day** a photo is shown under is the one given, else the day the file says it was taken, else today. The owner
  can set any past day.
- **A cat's born date** can be a full date, a month or only a year (`2023-10-19`, `2023-10`, `2023`). The age follows:
  "3 years, 2 months", or "about 3 years" from a year alone.
- **Who may upload:** the Twitch users in `GALLERY_OWNER_IDS`. The site asks vex-auth for a one-time code
  (`POST /v2/codes {client_id}`), and trades it at `POST /api/v2/session` for a pass that lasts an hour. The pass is
  signed, not stored, so signing out does not end it early.
- **Counts** are read from vex-auth at most every 15 seconds. While it is down the album still works: photos have null
  `likes` and `comments`, or the last ones known, and the two sorts that need them answer 503 if there are none.
- **Link previews:** `/p/{id}` and `/cats/{slug}` answer with the site's own `index.html`, read from
  `GALLERY_SHELL_URL` at most once a minute, with that page's tags put in. An unknown one is the same page with a 404.

## Routes

JSON follows [`.conventions/API.md`](.conventions/API.md); `/docs` has every field.

| Route | What |
|---|---|
| `GET /api/v2/photos` | The album. `sort=newest\|oldest\|liked\|commented\|shuffle`; `cat=<slug>`, repeated for photos with all of them; `ids=1,2,3` for only those (the ones someone liked, from vex-auth's `/v2/likes/{site}`); `limit`, `cursor` |
| `GET /api/v2/photos/{id}` | One photo, with `newer_id` and `older_id` |
| `GET /api/v2/cats`, `/api/v2/cats/{slug}` | The cats, with age, portrait and number of photos |
| `POST /api/v2/session` | `{code}` → `{token, expires_at}`, for an owner |
| `POST /api/v2/photos` | Owner. A form with `file`, `text`, `taken_on`, and `cats` (an id, repeated). One photo a request |
| `PATCH`, `DELETE /api/v2/photos/{id}` | Owner. Deleting also clears its likes and comments |
| `POST /api/v2/cats`, `PATCH`, `DELETE /api/v2/cats/{slug}` | Owner. Deleting a cat keeps its photos |
| `GET /photos/{file}` | The pictures |
| `GET /p/{id}`, `/cats/{slug}` | The site's page with its link preview |
| `GET /healthz`, `/readyz` | The process answers; the database does too |

The proxy in front sends `/api`, `/photos`, `/p` and `/cats/` here and everything else to the site. It has to allow
request bodies of 41 MB.

## Running it

```bash
cp .env.example .env && cp -r secrets.example secrets   # then fill both in
docker compose up -d
```

**Back up** the `photos` volume together with the database: no other copy of the pictures exists.

## Developing

```bash
docker run -d --name gallery-pg -e POSTGRES_PASSWORD=postgres -p 127.0.0.1:55432:5432 postgres:17-alpine
uv sync --extra dev
uv run pytest && uv run mypy && uv run ruff check .
```

The tests use that Postgres, or `TEST_DATABASE_URL`, in a database of their own.
