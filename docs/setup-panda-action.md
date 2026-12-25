# setup-panda action

The `PanDAWMS/panda-compose` repository is itself a reusable
[composite GitHub Action](https://docs.github.com/en/actions/creating-actions/creating-a-composite-action).
Referencing it with `uses: PanDAWMS/panda-compose@main` (or a pinned tag) starts the full
PanDA stack and waits for it to become healthy — in a single step.

## Usage

```yaml
- name: Setup PanDA
  uses: PanDAWMS/panda-compose@main
```

Or pin to a specific release:

```yaml
- name: Setup PanDA
  uses: PanDAWMS/panda-compose@v1
```

## Inputs

| Input | Default | Description |
|---|---|---|
| `repository` | `PanDAWMS/panda-compose` | `owner/repo` of panda-compose to check out, e.g. a fork. |
| `ref` | `main` | Git ref (branch, tag, SHA) of panda-compose to check out. Useful when you need a specific version of the stack config. |
| `path` | `__panda_compose__` | Workspace-relative checkout directory. Use `panda-compose` when an extra compose file refers to sibling checkouts (`../my-repo`). |
| `timeout` | `300` | Seconds to wait for the PanDA server to become healthy. |
| `project-name` | `panda-compose` | Docker Compose project name. Determines container name prefixes (e.g. `panda-compose-panda-jedi-1`). Change only if the default conflicts with other services on the runner. |
| `env-overrides` | `""` | Newline-separated `KEY=VALUE` pairs appended to `.env` before the stack starts. Use this to override environment-based settings such as default passwords, `PANDA_QUEUES` or `PANDA_WORKER_IMAGE`; published host ports remain fixed by the compose file. Values may contain quotes (e.g. JSON). |
| `compose-files` | `""` | Additional compose files (workspace-relative or absolute, newline- or space-separated) merged after panda-compose's `docker-compose.yml`. The panda-compose checkout stays the project directory, so relative paths in these files resolve against it. |
| `infra-services` | `""` | Additional services (typically from `compose-files`) started together with `postgres` and `activemq` and required to be stably healthy before PanDA server and Rucio start. |
| `rucio-scopes` | `user.alice mock` | Scopes created for the `MOCK-POSIX` RSE. JEDI registers task outputs under `user.<nickname>`, so add e.g. `user.root` for tasks submitted as `root`. |
| `rucio-rses` | `""` | Additional RSEs, one per line as `RSE_NAME: scope1 scope2`. |
| `rucio-client-config` | `true` | Write a host-side `rucio.cfg` pointing at `http://localhost:25081` and export `RUCIO_CONFIG`. |

## Startup order

1. `postgres`, `activemq` and any `infra-services`; wait until each is stably healthy
   (two consecutive healthy reads, which skips over the Postgres first-run restart).
2. `panda-server` and `rucio` (plus their dependencies); wait for the PanDA server.
3. Bootstrap Rucio: the `MOCK-POSIX` RSE with `rucio-scopes`, then each `rucio-rses` entry.
4. Everything else (`harvester`, `idds`, services from `compose-files`), so
   RSEs and scopes exist before any client that stages data starts.

## Outputs

| Output | Value | Description |
|---|---|---|
| `panda-url` | `http://localhost:25080/server/panda` | HTTP URL of the PanDA REST API |
| `panda-url-ssl` | `http://localhost:25080/server/panda` | SSL URL (same as HTTP in the dev stack) |
| `rucio-url` | `http://localhost:25081` | HTTP URL of the Rucio server |
| `compose-dir` | absolute path | panda-compose checkout |

## Environment variables set

The action writes the following into `$GITHUB_ENV` so all subsequent steps see them automatically:

| Variable | Value |
|---|---|
| `PANDA_URL` | `http://localhost:25080/server/panda` |
| `PANDA_URL_SSL` | `http://localhost:25080/server/panda` |
| `PANDACACHE_URL` | `http://localhost:25080/server/panda` |
| `X509_USER_PROXY` | `/dev/null` (suppresses grid-proxy warnings) |
| `PANDA_COMPOSE_PROJECT` | the `project-name` input value |
| `PANDA_COMPOSE_DIR` | absolute path of the panda-compose checkout |
| `COMPOSE_PROJECT_NAME` | the `project-name` input value |
| `COMPOSE_FILE` | panda-compose's `docker-compose.yml` plus any `compose-files` |
| `RUCIO_CONFIG` | host-side `rucio.cfg` (unless `rucio-client-config: false`) |

Because `COMPOSE_FILE` and `COMPOSE_PROJECT_NAME` are exported, later steps can
run plain `docker compose ps`, `docker compose logs harvester`, etc.

## Logs and teardown

Composite actions have no automatic `post:` step. Use the `logs` and `down`
sub-actions with `if: always()`:

```yaml
- name: Dump PanDA logs
  if: always()
  uses: PanDAWMS/panda-compose/logs@main

- name: Tear down PanDA stack
  if: always()
  uses: PanDAWMS/panda-compose/down@main
```

`logs` prints `docker compose ps` and service logs (`tail` input, default 500),
plus harvester plugin logs, its work table and harvester worker container logs
(disable with `harvester-diagnostics: false`). `down` runs
`docker compose down -v --remove-orphans`.

## Complete example

```yaml
jobs:
  test:
    runs-on: ubuntu-latest
    timeout-minutes: 30

    steps:
      - uses: actions/checkout@v4

      - name: Setup PanDA
        uses: PanDAWMS/panda-compose@main

      - name: Set up Python
        uses: actions/setup-python@v5
        with:
          python-version: '3.11'

      - name: Install panda-client
        run: pip install panda-client

      - name: Submit and wait for job
        run: |
          JOB_ID=$(python3 $PANDA_COMPOSE_DIR/scripts/pandajob-submit \
            --site PANDA_COMPOSE_LOCAL \
            --transformation /bin/echo \
            --params "hello from ${{ github.repository }}")
          echo "Job ID: $JOB_ID"

          DEADLINE=$((SECONDS + 600))
          while [[ $SECONDS -lt $DEADLINE ]]; do
            STATUS=$(python3 $PANDA_COMPOSE_DIR/scripts/pandajob-status "$JOB_ID" \
              | python3 -c "import sys,json; print(json.load(sys.stdin)['jobStatus'])")
            echo "$(date -u '+%H:%M:%S') $STATUS"
            [[ "$STATUS" == "finished" ]] && break
            [[ "$STATUS" == "failed" || "$STATUS" == "cancelled" ]] && exit 1
            sleep 15
          done
          [[ "$STATUS" == "finished" ]] || { echo "Timed out"; exit 1; }

      - name: Dump PanDA logs
        if: always()
        uses: PanDAWMS/panda-compose/logs@main

      - name: Tear down PanDA stack
        if: always()
        uses: PanDAWMS/panda-compose/down@main
```

## Running alongside your own services

Merge your own compose file into the stack, have its infrastructure come up in
the first stage, and provision the RSEs and scopes your services need before
they start:

```yaml
- uses: actions/checkout@v4
  with:
    path: my-project

- name: Setup PanDA
  uses: PanDAWMS/panda-compose@main
  with:
    path: panda-compose              # so ../my-project resolves in my-project's compose file
    compose-files: my-project/docker-compose.yml
    infra-services: db my-activemq
    rucio-scopes: user.alice user.root mock
    rucio-rses: |
      DAQ_DISK_3: group.daq
    env-overrides: |
      PANDA_QUEUES=PANDA_COMPOSE_LOCAL E1_BNL
      PANDA_WORKER_IMAGE=my-worker:ci
```

Your services join the same compose project and default network as
panda-compose's, so they reach `panda-server` and `rucio` by service name.
Variables your compose file substitutes can be set with `env:` on the action
step.

## Overriding configuration

Use `env-overrides` to change passwords or other settings without modifying `.env.example`:

```yaml
- name: Setup PanDA
  uses: PanDAWMS/panda-compose@main
  with:
    env-overrides: |
      PANDA_DB_PASSWORD=my_custom_secret
      RUCIO_DB_PASSWORD=my_rucio_secret
```

## Pinning to a specific version

For reproducible CI, pin to a release tag or commit SHA:

```yaml
- uses: PanDAWMS/panda-compose@v1          # semver tag (recommended)
- uses: PanDAWMS/panda-compose@abc1234     # commit SHA (most precise)
```

## Timing

The action blocks until both the PanDA server and JEDI are healthy:

| Phase | Typical duration |
|---|---|
| Stack startup + server healthy | 1–5 min |
| JEDI healthy | +30 s |
| Job `finished` after submission | 2–8 min |
| **Recommended `timeout-minutes`** | **≥ 25** |
