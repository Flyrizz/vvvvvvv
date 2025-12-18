# Entry point for Railway
import asyncio
import os
import logging

import bot  # noqa: F401

if __name__ == "__main__":
    if os.name == "nt":
        try:
            asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
        except Exception as e:
            logging.warning("Failed to set WindowsSelectorEventLoopPolicy: %s", e)
    asyncio.run(bot.main())
