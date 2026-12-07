"""Run inside the temporary Kubernetes Job started by product-load.ps1."""

import sys
import time
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection, HTTPException


def send_requests(deadline: float, path: str) -> tuple[int, int]:
    succeeded = failed = 0
    while (remaining := deadline - time.monotonic()) > 0:
        connection = HTTPConnection("store-product", 8000, timeout=min(3, remaining))
        try:
            connection.request("GET", path, headers={"Connection": "close"})
            response = connection.getresponse()
            response.read()
            if response.status == 200:
                succeeded += 1
            else:
                failed += 1
                time.sleep(0.1)
        except (HTTPException, OSError):
            failed += 1
            time.sleep(0.1)
        finally:
            connection.close()
    return succeeded, failed


def main() -> int:
    workers, duration = map(int, sys.argv[1:3])
    path = f"/api/products/p1?load_test={sys.argv[3]}"
    print(f"Target: http://store-product:8000{path}", flush=True)
    print(f"Workers: {workers}, duration: {duration}s", flush=True)
    start = time.monotonic()
    with ThreadPoolExecutor(max_workers=workers) as pool:
        requests = [pool.submit(send_requests, start + duration, path) for _ in range(workers)]
        totals = [request.result() for request in requests]
    succeeded = sum(result[0] for result in totals)
    failed = sum(result[1] for result in totals)
    rate = succeeded / (time.monotonic() - start)
    print(f"HTTP 200: {succeeded}, failed: {failed}, HTTP 200/s: {rate:.1f}", flush=True)
    return 0 if succeeded else 1


if __name__ == "__main__":
    sys.exit(main())
