"""Small, consistent logging setup for local and hosted environments."""

import logging


def configure_logging(level: str) -> None:
    """Configure standard output logging once at application startup."""
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
