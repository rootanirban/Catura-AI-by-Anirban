# Architecture

```
main.py              compatibility entry: uvicorn main:app
app/
  main.py            imports every module in dependency order
  core/              config, FastAPI app, auth, database, quotas
  utils/             URL safety (SSRF), text sanitising
  api/               HTTP routes: chat, pages, memory, skills, connectors, ...
  providers/         one module per model provider family
  services/          intent, files, skills, engine, mcp/, tools/, search/, answering/
web/pages/           HTML pages
web/public/          manifest, service worker, robots, sitemap
static/              js/, css/, icons/
scripts/             update_version.py, add_sri.py
tests/
```

Request flow: api/chat -> services/intent -> services/tools -> providers -> SSE to static/js/logic.js.

Rules: import order in app/main.py decides middleware and route order; new modules only import
from modules listed above them there.

Run locally: `pip install -r requirements.txt`, set the variables from .env.example in your
shell, then `uvicorn main:app --reload`.
