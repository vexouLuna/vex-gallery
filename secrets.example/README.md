# secrets

Copy this directory to `secrets/` (gitignored) and replace each placeholder. One file per secret, named
like its variable in lowercase; compose mounts them at `/run/secrets/<name>`.

| File | What |
|---|---|
| `gallery_database_url` | Postgres URL for the service and the migrate step. Its password is `gallery_db_password` |
| `gallery_db_password` | The `db` service's password. Read by Postgres only when it first creates the database |
| `gallery_auth_client_secret` | The same secret as this client's entry in vex-auth's `auth_clients`. It also signs the upload passes, so changing it ends them |

Mode 0400. The container reads them as its own user: `gallery_db_password` must be readable by uid 70
(postgres in `postgres:17-alpine`), the rest by uid 10001 (`gallery` in the image).
