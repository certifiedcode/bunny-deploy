# bunny-deploy

GitHub Action that uploads a repo (or its build output) to a **Bunny Storage**
zone and purges the CDN, so a Bunny pull zone can serve files straight from
storage instead of pulling from another host.

Only one secret is needed: the Bunny **account API key** (`BUNNY_API_KEY`).
The storage zone's password and storage host are looked up through the Bunny
API at run time and masked in the logs.

## Use

```yaml
# .github/workflows/deploy-bunny.yml
name: Deploy to Bunny
on:
  push: { branches: [main] }
  workflow_dispatch: {}
jobs:
  deploy:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with: { fetch-depth: 0 }
      - uses: certifiedcode/bunny-deploy@v1
        with:
          storage-zone: my-zone
          public-url: https://cdn.example.com
          # build: npm ci && npm run build
          # dir: dist
        env:
          BUNNY_API_KEY: ${{ secrets.BUNNY_API_KEY }}
```

| Input | Default | |
|---|---|---|
| `storage-zone` | required | Bunny Storage zone name |
| `public-url` | `""` | Pull zone URL, used to purge changed files |
| `build` | `""` | Command to run before uploading |
| `dir` | `.` | Folder to upload. `.` = the repo's git-tracked files |
| `full` | `auto` | `true` uploads everything; `auto` = everything on manual runs, changed files on pushes |
| `api-key` | `""` | Account API key, if not given as `BUNNY_API_KEY` |
| `verify-timeout` | `600` | Seconds to wait before purging until every region's CDN edges read the new files (see below). `0` purges straight away, as before v1.2.0 |

### Modes

- **Source mode** (`dir: .`): pushes upload/delete only the files changed in
  the push and purge those URLs. Manual runs upload every tracked file and
  purge nothing (safe for a first sync before switching a pull zone's origin).
  `.github/`, `.gitignore` and `.gitattributes` are never uploaded.
- **Build mode** (any other `dir`): uploads every file in the folder; on pushes
  it purges the pull zone whose hostname matches `public-url`. Files removed
  from the build stay in storage, so use versioned/hashed file names.

Manual runs never purge, so a first sync can't empty a pull zone's cache while
it still serves another origin.

### Check before purging

Bunny uploads land in the storage zone's main region and are copied to its
replication regions a little later. Until a region has the new copy it keeps
serving the old file, so a purge sent straight after the upload lets CDN edges
near that region fetch the old file again and cache it for as long as the
cache lifetime (a year on js.certifiedcode.io).

So on pushes, before purging, the action fetches every changed URL (up to 300)
with a one-off `?bunny-deploy-verify=…` query through the runner's own CDN edge
and through edges in about ten areas (found with GeoDNS lookups via
`dns.google`). Those edges read from every storage region. It waits until each
edge reads the uploaded bytes (or a 404 for a deleted file):

- a file still old somewhere after 2 minutes is uploaded again (on
  2 Dec 2026 that is what got the Singapore copy updated);
- if a file is still old somewhere after `verify-timeout` seconds, **nothing is
  purged** and the job fails, so every edge keeps serving the same previous
  version. Re-run the job to upload and check again;
- after the purge, the plain URLs are fetched once more, and the job fails if an
  edge still serves the previous version.

Edges that refuse the request (token authentication, country blocks), pull
zones that ignore query strings, and edges that don't answer are reported as
warnings and don't hold up the purge.

## Connect a repo

1. Create a Storage zone in Bunny and point the pull zone's origin at it
   (Pull zone → Origin → Storage Zone) once the first sync looks right.
2. Add `BUNNY_API_KEY` as an organisation secret (or repository secret).
3. Add the workflow above and run it once manually.
