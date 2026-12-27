import sys
from concurrent.futures import ThreadPoolExecutor

from more_itertools import chunked

from apps.worker.processor import subscribe
from utils.utils import Colors

# Constants
BATCH_SIZE = 50

CATEGORIES = [
    "cs", "quant-ph", "cond-mat", "gr-qc", "physics", "stat", "q-fin",
    "q-bio", "econ", "astro-ph", "hep-ex", "hep-lat", "hep-ph",
    "hep-th", "nlin", "nucl-ex", "nucl-th", "math-ph", "eess", "math"
]


def process_batch(job_manager, entries_batch):
    """Ingest each entry, and return the ones that failed with their errors."""
    failures = []
    for entry in entries_batch:
        name = entry.get("title", entry.get("id", "unknown"))
        try:
            print(f"Ingesting {name}")
            job_manager.create_job_set(entry)
        except Exception as exc:
            failures.append((name, f"{type(exc).__name__}: {exc}"))
    return failures


def ingest(job_manager, categories=CATEGORIES):
    """Ingest today's feeds. One bad feed or paper does not stop the others."""
    failures = []
    futures = []
    with ThreadPoolExecutor() as executor:
        for pair in chunked(categories, 2):
            print(f"Category: {pair}")
            try:
                entries = subscribe(categories=pair)
            except Exception as exc:
                failures.append((f"feed {'+'.join(pair)}", f"{type(exc).__name__}: {exc}"))
                continue
            # Split entries into batches and process them in parallel
            for batch in chunked(entries, BATCH_SIZE):
                futures.append(executor.submit(process_batch, job_manager, batch))

    for future in futures:
        failures.extend(future.result())
    return failures


if __name__ == "__main__":
    from apps.worker.shared import job_manager

    failures = ingest(job_manager)
    for name, error in failures:
        print(f"{Colors.RED}Not ingested: {name}: {error}{Colors.WHITE}")
    if failures:
        # Fail the scheduled run, so that a missed paper is noticed.
        sys.exit(f"{len(failures)} papers or feeds were not ingested")
