"""Application entry point. Import order matters: it registers middleware and routes."""

import app.core.config  # noqa: F401
import app.utils.text  # noqa: F401
import app.utils.url_safety  # noqa: F401
import app.services.files  # noqa: F401
import app.core.application  # noqa: F401
import app.core.security  # noqa: F401
import app.api.pages  # noqa: F401
import app.services.mcp.client  # noqa: F401
import app.services.mcp.builtin  # noqa: F401
import app.services.mcp.agent  # noqa: F401
import app.services.skills  # noqa: F401
import app.api.skills  # noqa: F401
import app.api.connectors  # noqa: F401
import app.api.memory  # noqa: F401
import app.api.privacy  # noqa: F401
import app.api.location  # noqa: F401
import app.services.intent  # noqa: F401
import app.services.tools.search  # noqa: F401
import app.services.tools.live_data  # noqa: F401
import app.services.tools.context  # noqa: F401
import app.api.search  # noqa: F401
import app.api.account  # noqa: F401
import app.providers.openrouter  # noqa: F401
import app.providers.google  # noqa: F401
import app.providers.direct  # noqa: F401
import app.providers.fable  # noqa: F401
import app.providers.bansos  # noqa: F401
import app.providers.openai_nvidia  # noqa: F401
import app.services.engine  # noqa: F401
import app.api.titles  # noqa: F401
import app.api.chat  # noqa: F401
import app.services.task_runner  # noqa: F401
import app.api.tasks  # noqa: F401
from app.core.application import app  # noqa: E402

__all__ = ["app"]
