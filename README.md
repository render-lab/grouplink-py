# grouplink

Render's links page. A Render Workflow reads the links from Notion, health-checks each link, and writes the result to Key Value. A web service reads the result from Key Value and serves one HTML page per profile.

## Project structure

- `grouplink/rebuild.py`: The `grouplink.rebuild` Workflow task
- `grouplink/webhook.py`: Web service that serves the pages and receives Notion's webhook
- `grouplink/page.py`: Renders the HTML page
- `grouplink/alerts.py`: Sends problems to Slack
- `grouplink/assets/`: Fonts, icons, and logos
- `scripts/`: Local preview scripts
- `tests/`: Unit, golden-page, and live tests
- `render.yaml`: Render Blueprint for the Workflow, the web service, and the Key Value instance

## How it works

1. Someone edits a row in Notion.
2. Notion sends a webhook to the web service. The web service waits for 60 seconds with no new edits, then starts one `grouplink.rebuild` run.
3. The run reads both Notion databases, health-checks each link, and writes a snapshot to Key Value under the `grouplink:site` key. It writes nothing if the published snapshot is from a later run.
4. The web service renders each page from the snapshot on request.

There is no schedule. The run logs the live URL and any dead links. If a run fails, the error shows in the run's logs in the Render Dashboard.

If `SLACK_WEBHOOK_URL` is set, Slack also gets these problems:

- Dead links and skipped rows, on each run that finds them. Rows with `Visible` unchecked are left out.
- The error of each run attempt that fails. Render tries a failed run up to 3 more times, so a later attempt can work.
- A message from the web service when it cannot start a run after its last retry.

Dry runs send nothing, unless the configuration does not load. A run that a newer run replaced also sends nothing. To get the URL, create a Slack app and add an [incoming webhook](https://api.slack.com/messaging/webhooks) for your channel.

## Architecture

```
 ┌───────────┐                              ┌──────────────────────┐
 │  Browser  │                              │        Notion        │
 └─────┬─────┘                              │ links and profiles   │
       │ GET /<slug>                        │ databases            │
       │                                    └──┬────────────────▲──┘
       ▼                     webhook on edit   │                │ read both
 ┌───────────────────────┐◄────────────────────┘                │ databases
 │ Web service           │                                      │
 │ grouplink-webhook-py  │   start one run after   ┌────────────┴─────────────┐
 │                       ├────────────────────────►│ Workflow                 │
 │ webhook.py: routes    │   60 s with no edits    │ grouplink.rebuild task   │
 │ page.py: renders HTML │                         │                          │
 └──────────┬────────────┘                         │ 1. read Notion           │
            │                                      │ 2. health-check links    │
            │ read snapshot                        │ 3. write snapshot        │
            │                                      └────────────┬─────────────┘
            ▼                                                   │ write snapshot
 ┌──────────────────────────────────────────────────────────────▼─────────────┐
 │ Key Value: grouplink-cache                                                 │
 │ key grouplink:site (JSON snapshot, no TTL)                                 │
 └────────────────────────────────────────────────────────────────────────────┘
```

## Notion databases

The links database has the following properties:

| Property   | Type     | Purpose                                                    |
| ---------- | -------- | ---------------------------------------------------------- |
| `Title`    | title    | Card text                                                  |
| `URL`      | url      | Where the card points                                      |
| `Visible`  | checkbox | Unchecked rows are not shown. The column is required.      |
| `Everyone` | checkbox | Shows the link on every profile's page                     |
| `Profiles` | relation | The profiles whose pages show the link                     |
| `Icon`     | select   | A file name from `grouplink/assets/link-icons/`. `one`, `two`, and `three` draw a numbered box. Empty means `arrow`. |
| `Order`    | number   | Card position, lowest first. Required.                     |
| `Section`  | select   | The tab the link shows in. Empty means the Misc tab.       |

The profiles database has the following properties:

| Property  | Type  | Purpose                                 |
| --------- | ----- | --------------------------------------- |
| `Name`    | title | The heading on the profile's page       |
| `Slug`    | text  | The URL path. `shifra` serves at `/shifra`. |
| `Tagline` | text  | The page description in the metadata. The page also shows it under the name, except on the default page. |

The profile named by `SITE_DEFAULT_SLUG` is also served at `/`. The slugs `assets`, `healthz`, `links`, `tasks`, and `webhooks` are reserved.

### Sections

A page with links in two or more sections shows a row of tabs above the links. The tabs are in the order of the `Section` options. To move a tab, drag its option in the property settings. Inside each tab, the links are in `Order`, and links with no `Order` go last. On a page where some links have a section, the links with no section show in a tab called Misc. Misc is the last tab, unless `Section` has a `Misc` option. A page with fewer than two tabs shows no tabs and shows all its links in `Order`. If the links database has no `Section` select property, every page shows no tabs.

A click on a tab shows its links without loading the page again.

Each tab has its own URL. The last path segment is the `Section` text in lowercase, with spaces and underscores changed to `-` and other characters removed. `AI Agents` becomes `ai-agents`, so `/shifra/ai-agents` opens that tab. `/shifra` opens the first tab, so `/shifra/<first tab>` redirects to `/shifra`. A path with uppercase letters redirects to the same path in lowercase. A section the page does not have returns a 404 page. Two values with the same segment, such as `Startups` and `startups`, are one tab.

The web service serves every page path with and without the `/links` prefix, because render.com removes the prefix and a direct visit to the onrender.com URL does not.

## Local development

You need Python 3.12 or later, [uv](https://docs.astral.sh/uv/), the [Render CLI](https://render.com/docs/cli), and Docker or a local Redis.

1. Run `uv sync`.
2. Copy `.env.example` to `.env` and fill in the Notion and Redis values.
3. Run `render workflows dev -- uv run render-workflows grouplink.main:app`.
4. In another terminal, start a dry run:

```bash
render workflows start grouplink.rebuild --local --input='[{"dryRun":true}]'
```

### Previewing the page

1. Start Redis with `docker run -p 6379:6379 redis`.
2. Write a snapshot from Notion with `uv run python -m scripts.preview`. To use the seed links instead of Notion, run `uv run python -m scripts.placeholder`.
3. Start the web service:

```bash
REDIS_URL=redis://localhost:6379 WORKFLOW_SLUG=local uv run python -m grouplink.webhook
```

4. Open `http://localhost:3000`.

The preview scripts refuse to write to a Redis that is not on your machine.

## Deployment

[![Deploy to Render](https://render.com/images/deploy-to-render-button.svg)](https://render.com/deploy?repo=https://github.com/render-lab/grouplink-py)

The Blueprint creates the `grouplink-py` Workflow, the `grouplink-webhook-py` web service, and the `grouplink-cache` Key Value instance.

1. Create a Notion connection at [notion.so/profile/integrations](https://www.notion.so/profile/integrations) with only the **Read content** capability. Copy its token, then connect it to both databases from each database's **⋯ > Connections** menu. Creating an internal connection needs workspace owner rights. If you are not an owner, see [Public Notion connection](#public-notion-connection).
2. Create a Render API key. See [Render API key](#render-api-key).
3. Deploy the Blueprint. Render asks for the values that [Configuration](#configuration) marks as "You set this". Leave `SITE_URL` and `NOTION_WEBHOOK_SECRET` blank. Leave `SLACK_WEBHOOK_URL` blank if you do not want alerts.
4. Set `SITE_URL` on the Workflow to the web service's URL.
5. Create the Notion webhook subscription. See [Notion webhook](#notion-webhook).
6. Edit a row in Notion. The page returns 503 until the first run writes the snapshot.

Render asks for these values only when it creates a service. To add or change one later, set it on the service in the Dashboard.

### Render API key

The web service uses `RENDER_API_KEY` only to start runs of the Workflow. Create a [scoped API key](https://render.com/docs/api-keys) for the workspace that holds the Workflow, click **Clear all**, and set **Run workflow tasks** to **Run**.

A classic key, made before Render added scoped keys, has every permission of your member role in every workspace you belong to. Replace it with a scoped key.

### Notion webhook

Notion sends a verification token to the web service, which logs it. The token stays in the logs until they expire. A person who has it can start rebuilds but cannot change the page. Limit who can read the logs before you do these steps.

1. On the connection's **Webhooks** tab, create a subscription with the URL `https://<webhook-host>/webhooks/notion`.
2. Subscribe to `page.created`, `page.deleted`, `page.undeleted`, `page.properties_updated`, `page.content_updated`, `data_source.content_updated`, and `data_source.schema_updated`.
3. Notion sends a verification token to the web service. Find `notion verification_token: ntn_...` in the web service's logs.
4. Click **Verify** on the Webhooks tab and paste the token.
5. Set the same token as `NOTION_WEBHOOK_SECRET` on the web service and redeploy. Until you do this, the web service rejects all Notion events with 401 and starts no rebuilds.

### Public Notion connection

1. Create the connection with the type **Public** and the redirect URI `https://<webhook-host>/oauth`. The web service has no route at that path, so the code stays in the address bar.
2. Open the **Authorization URL** from the **Configuration** tab, pick both databases, and approve.
3. Copy the `code` parameter from the address bar. It expires after ten minutes.
4. Exchange the code for a token:

```bash
curl -X POST https://api.notion.com/v1/oauth/token \
  -u "$CLIENT_ID:$CLIENT_SECRET" \
  -H "Content-Type: application/json" \
  -d "{\"grant_type\": \"authorization_code\", \"code\": \"$CODE\", \"redirect_uri\": \"https://<webhook-host>/oauth\"}"
```

Use the `access_token` from the response as `NOTION_TOKEN`.

### Starting a run manually

```bash
curl -X POST https://<webhook-host>/tasks/grouplink.rebuild \
  -H "Authorization: Bearer $DISPATCH_TOKEN" \
  -H "Content-Type: application/json" \
  -d '[{"dryRun":true}]'
```

## Configuration

The Source column shows who sets each variable. The Blueprint does not set the optional variables.

The Workflow reads the following variables:

| Variable                      | Default | Source       | Purpose                                         |
| ----------------------------- | ------- | ------------ | ----------------------------------------------- |
| `NOTION_TOKEN`                | —       | You set this | Notion connection token. Secret.                |
| `NOTION_LINKS_DATABASE_ID`    | —       | You set this | The links database                              |
| `NOTION_PROFILES_DATABASE_ID` | —       | You set this | The profiles database                           |
| `REDIS_URL`                   | —       | Blueprint    | Internal connection string of `grouplink-cache` |
| `SITE_URL`                    | —       | You set this | URL of the web service, shown in the run log    |
| `SITE_DEFAULT_SLUG`           | —       | You set this | Slug of the profile served at `/`               |
| `SLACK_WEBHOOK_URL`           | —       | You set this | Slack incoming webhook for alerts. Secret.      |
| `DRY_RUN`                     | `false` | Optional     | Set to `true` to skip the snapshot write        |
| `LINKS_LIMIT`                 | `1000`  | Optional     | Most rows to use from each Notion database      |

The web service reads the following variables:

| Variable                | Default             | Source       | Purpose                                                |
| ----------------------- | ------------------- | ------------ | ------------------------------------------------------ |
| `REDIS_URL`             | —                   | Blueprint    | Internal connection string of `grouplink-cache`        |
| `WORKFLOW_SLUG`         | —                   | Blueprint    | Slug of the Workflow                                   |
| `DISPATCH_TOKEN`        | —                   | Blueprint    | Bearer token for `POST /tasks/:task`. Secret.          |
| `REBUILD_TASK`          | `grouplink.rebuild` | Blueprint    | Task the webhook starts                                |
| `DEBOUNCE_MS`           | `60000`             | Blueprint    | Wait time after an edit before a run starts            |
| `RENDER_API_KEY`        | —                   | You set this | Starts Workflow runs. Secret.                          |
| `NOTION_WEBHOOK_SECRET` | —                   | You set this | Verification token of the Notion subscription. Secret. |
| `SLACK_WEBHOOK_URL`     | —                   | You set this | The same value as on the Workflow. Secret.             |

## Checks

Run the following commands before you deploy:

1. `uv run ruff check .`
2. `uv run ruff format --check .`
3. `uv run mypy`
4. `uv run pytest`

`RUN_LIVE=1 uv run pytest tests/test_rebuild_live.py --enable-socket` runs a dry run against real Notion, real sites, and a real Key Value instance.

After a change to `page.py`, regenerate the golden pages in `tests/golden/` and review the diff.

## License

MIT. See [LICENSE](LICENSE).
