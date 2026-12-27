"""Downloads that time out, check the response and retry what is worth retrying."""

import time

import requests

from infra.redis import cache_pdf, get_cached_pdf

# Seconds to connect, and to wait for the next bytes.
TIMEOUT = (10, 60)
ATTEMPTS = 4
RETRY_STATUSES = {429, 500, 502, 503, 504}
MAX_WAIT_SECONDS = 60


def _wait_before_retry(attempt, response=None):
    """Wait as long as the server asks, or 2, 4, then 8 seconds."""
    asked = response.headers.get("Retry-After", "") if response is not None else ""
    wait = int(asked) if asked.isdecimal() else 2**attempt
    time.sleep(min(wait, MAX_WAIT_SECONDS))


def fetch(url):
    """Return a successful response, or raise requests.RequestException."""
    for attempt in range(1, ATTEMPTS + 1):
        last = attempt == ATTEMPTS
        try:
            response = requests.get(url, timeout=TIMEOUT)
        except (
            requests.ConnectionError,
            requests.Timeout,
            requests.exceptions.ChunkedEncodingError,
        ):
            if last:
                raise
            _wait_before_retry(attempt)
            continue
        if response.status_code in RETRY_STATUSES and not last:
            _wait_before_retry(attempt, response)
            continue
        response.raise_for_status()
        return response


def _is_pdf(content):
    # The PDF format allows some bytes before the header.
    return b"%PDF-" in content[:1024]


def get_pdf(paper_id, pdf_url):
    """Return a paper's PDF from the cache or its source. Only real PDFs are cached."""
    content = get_cached_pdf(paper_id)
    if content is not None and _is_pdf(content):
        return content
    content = fetch(pdf_url).content
    if not _is_pdf(content):
        raise ValueError(f"{pdf_url} did not return a PDF")
    cache_pdf(paper_id, content)
    return content
