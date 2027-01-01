"""The one Workflows app every task registers on.

TypeScript registers every task into one shared registry as a side effect of
importing the pack, so `src/main.ts` importing `./rebuild.js` is the whole job.
Python has no shared registry. Each pack exports its own `app`, and this module
combines them. Miss a pack here and `ctx.run` on one of its tasks fails to resolve
at runtime rather than at import.
"""

from __future__ import annotations

from render import Workflows
from render_lab_tasks_notion.tasks import app as notion_app

from grouplink.check_link import app as check_link_app
from grouplink.notion_schema import app as schema_app
from grouplink.publish import app as publish_app

app = Workflows.from_workflows(notion_app, check_link_app, schema_app, publish_app)
