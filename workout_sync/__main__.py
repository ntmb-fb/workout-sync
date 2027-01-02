import logging
import os
from datetime import datetime
from zoneinfo import ZoneInfo

import uvicorn

from .app import create_app
from .config import Settings


def main() -> None:
    # force: a dependency already sets up logging when it is imported
    logging.basicConfig(level="INFO", format="%(asctime)s %(levelname)s %(name)s: %(message)s", force=True)
    settings = Settings.from_env()
    settings.check()
    for h in logging.getLogger().handlers:  # log times follow the time zone setting
        h.formatter.converter = lambda ts: datetime.fromtimestamp(ts, ZoneInfo(settings.timezone)).timetuple()
    uvicorn.run(create_app(settings, env=os.environ), host="0.0.0.0", port=int(os.environ.get("PORT", "8777")),
                log_level="warning")


if __name__ == "__main__":
    main()
