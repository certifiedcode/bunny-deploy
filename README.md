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
  workflow_dispatch:
    inputs:
      purge:
        description: 'Purge only: "all" = whole pull zone, or paths (each with every query string; "dir/" = folder)'
        default: ""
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
          purge: ${{ inputs.purge }}  # empty on pushes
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
| `exclude` | `""` | Paths never uploaded (spaces, commas or new lines between them). `dir/` = everything in that folder, anything else is a glob on the whole path, e.g. `*.md` |
| `purge` | `""` | Manual runs only: purge instead of syncing. `all` = the whole pull zone; otherwise paths under `public-url`, each purged with all its query strings (`dir/` or `x*` = prefix). Pushes ignore it |
| `api-key` | `""` | Account API key, if not given as `BUNNY_API_KEY` |

### Modes

- **Source mode** (`dir: .`): pushes upload/delete only the files changed in
  the push and purge those URLs, which clears their query-string variants
  too (see below). More than 300 changed files purge the whole pull zone
  instead. Manual runs upload every tracked file and
  purge nothing (safe for a first sync before switching a pull zone's origin).
  `.github/`, `.gitignore` and `.gitattributes` are never uploaded.
- **Build mode** (any other `dir`): uploads every file in the folder; on pushes
  it purges the pull zone whose hostname matches `public-url`, and the job
  fails if no pull zone has that hostname (since v1.3.1; it used to warn and
  pass). Files removed from the build stay in storage, so use versioned/hashed
  file names.

`exclude` only stops uploads. A file deleted from git is still deleted from
storage and purged, even if it matches, so moving files out of the published
tree (for example into `.github/`) removes the copies uploaded before.

Manual runs never purge, so a first sync can't empty a pull zone's cache while
it still serves another origin, unless you set `purge` (below).

### Query strings

Bunny pull zones cache `app.js`, `app.js?instanceId=A` and `app.js?instanceId=B`
as separate entries (each has its own `cdn-cachedat`), and embeds nearly always
load a query string. Purging the bare URL still clears every variant: on
23 Dec 2026, `cdn-purge-canary.js`, `?x=1` and `?instanceId=…` were cached on
13 edge servers in 12 regions (39 HITs), one push purged only the bare URL,
and all 39 were refetched with the new file. So pushes purge exact URLs (Bunny allows a burst
of 120, then 5 a second). Prefix purges (`folder/*`) are slower to issue
(burst 20, then one every 2 s); 429s are retried.

### Purge without deploying

Run the workflow manually with `purge` set (Actions → the workflow → Run
workflow, or `gh workflow run deploy-bunny.yml -f purge="cursors/app.js guard/"`):

- `all`: the whole pull zone behind `public-url`;
- paths (spaces, commas or new lines between them), or full URLs under
  `public-url`: `cursors/app.js` clears that file with all its query strings
  (`cursors/app.js?instanceId=…`); a path ending in `/` or `*` is a prefix
  purge, so `cursors/` clears the folder. If Bunny refuses a prefix purge
  (Perma-Cache zones), the whole pull zone is purged instead. Query strings,
  `..` and other hosts are refused.

Nothing is built, uploaded or deleted on such a run, and no pull-zone setting
is changed.

## Connect a repo

1. Create a Storage zone in Bunny and point the pull zone's origin at it
   (Pull zone → Origin → Storage Zone) once the first sync looks right.
2. Add `BUNNY_API_KEY` as an organisation secret (or repository secret).
3. Add the workflow above and run it once manually.
