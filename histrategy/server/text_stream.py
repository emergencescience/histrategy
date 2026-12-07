"""Coalesce display text without changing SSE control frames or saved content."""

from collections.abc import Iterable, Iterator
from time import monotonic


def buffered_events(
    chunks: Iterable[str | dict], size: int = 50, interval: float = 1.0,
) -> Iterator[str | dict]:
    """Emit roughly fifty Unicode characters and always flush the final tail.

    Slow sources can flush a smaller batch when their next chunk arrives after
    the interval. This does not start another model call or background producer.
    """
    if size <= 0 or interval < 0:
        raise ValueError("Text buffer size must be positive and interval nonnegative")
    pending = ""
    last_flush = monotonic()
    source = iter(chunks)
    try:
        for chunk in source:
            if isinstance(chunk, dict):
                if pending:
                    batch, pending = pending, ""
                    yield batch
                last_flush = monotonic()
                yield chunk
                continue
            if not chunk:
                continue
            pending += chunk
            while len(pending) >= size:
                batch, pending = pending[:size], pending[size:]
                last_flush = monotonic()
                yield batch
            if pending and monotonic() - last_flush >= interval:
                batch, pending = pending, ""
                last_flush = monotonic()
                yield batch
    except Exception:
        if pending:
            yield pending
        raise
    else:
        if pending:
            yield pending
    finally:
        close = getattr(source, "close", None)
        if close is not None:
            close()


def buffered_text(chunks: Iterable[str], size: int = 50, interval: float = 1.0) -> Iterator[str]:
    """Coalesce text-only sources using the same cancellation and tail handling."""
    yield from buffered_events(chunks, size, interval)
