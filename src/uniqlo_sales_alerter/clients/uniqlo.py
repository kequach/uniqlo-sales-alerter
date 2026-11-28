"""Async HTTP client for the Uniqlo Commerce API."""

from __future__ import annotations

import asyncio
import logging
import random
from typing import TYPE_CHECKING, Any

from curl_cffi import requests as curl_requests
from curl_cffi.requests.exceptions import HTTPError as CurlHTTPError
from curl_cffi.requests.exceptions import RequestException as CurlRequestException

from uniqlo_sales_alerter.models.products import UniqloApiResponse, UniqloProduct

if TYPE_CHECKING:
    from uniqlo_sales_alerter.config import AppConfig

logger = logging.getLogger(__name__)

PAGE_SIZE = 100
MAX_RETRIES = 3
TIMEOUT_SECONDS = 20
MAX_CONNECTIONS = 10

_RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})
_DEFAULT_RATE_LIMIT_WAIT = 5.0
_MAX_RATE_LIMIT_WAIT = 60.0
_HTTP_FAILURE_PARAMS = {"httpFailure": "true"}

#: Query parameters for each flag-based listing source in
#: :attr:`CountryCapabilities.listing_sources` (``sale_paths`` is handled
#: separately because it expands to one query per configured path ID).
_FLAG_SOURCE_PARAMS: dict[str, dict[str, str]] = {
    "v5_disc": {"flagCodes": "discount"},
    "v5_ltd": {"flagCodes": "limitedOffer"},
}


def _backoff_seconds(attempt: int, *, jitter: bool = True) -> float:
    """Exponential backoff: 2, 4, 8 … seconds, with optional random jitter."""
    base = float(2**attempt)
    if jitter:
        base *= 0.5 + random.random()  # noqa: S311
    return min(base, _MAX_RATE_LIMIT_WAIT)


def _retry_after(response: curl_requests.Response) -> float | None:
    """Parse the ``Retry-After`` header (seconds or HTTP-date) into seconds."""
    value = response.headers.get("retry-after")
    if value is None:
        return None
    try:
        return min(float(value), _MAX_RATE_LIMIT_WAIT)
    except ValueError:
        return None


class UniqloClient:
    """Fetches product data from the Uniqlo Commerce API.

    Uses a single shared :class:`curl_cffi.requests.AsyncSession` so that
    TCP connections are pooled and reused across listing, L2, and stock
    requests.

    Deliberately uses ``curl_cffi`` instead of ``httpx``: Uniqlo's Akamai Bot
    Manager fingerprints the TLS/JA3 handshake and 403s ``httpx`` requests
    outright, regardless of headers. Plain libcurl's default TLS fingerprint
    (matching the system ``curl`` binary, and *not* browser-impersonated)
    passes reliably.

    All requests go through :meth:`_request` which handles retries for
    transient errors (5xx) and rate limits (429) with ``Retry-After``
    support and jittered exponential backoff.
    """

    def __init__(self, config: AppConfig) -> None:
        self._config = config
        self._base_url = config.base_url
        self._headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Accept": "application/json",
            "x-fr-clientid": config.client_id,
        }
        self._client: curl_requests.AsyncSession | None = None

    async def _ensure_client(self) -> curl_requests.AsyncSession:
        if self._client is None:
            self._client = curl_requests.AsyncSession(
                headers=self._headers,
                timeout=TIMEOUT_SECONDS,
                max_clients=MAX_CONNECTIONS,
            )
        return self._client

    async def aclose(self) -> None:
        """Close the underlying HTTP client (call at shutdown)."""
        if self._client is not None:
            await self._client.close()
            self._client = None

    # ------------------------------------------------------------------
    # Retry-aware request helper
    # ------------------------------------------------------------------

    async def _request(
        self,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        label: str = "",
    ) -> curl_requests.Response:
        """GET *url* with automatic retry on 429 / 5xx.

        Respects the ``Retry-After`` header when present; otherwise falls
        back to jittered exponential backoff.  Raises after all retries
        are exhausted.
        """
        client = await self._ensure_client()
        last_exc: Exception | None = None

        for attempt in range(1, MAX_RETRIES + 1):
            try:
                resp = await client.get(url, params=params)

                if resp.status_code not in _RETRYABLE_STATUS_CODES:
                    resp.raise_for_status()
                    return resp

                # Retryable HTTP status ----------------------------------
                wait: float
                if resp.status_code == 429:
                    wait = (
                        _retry_after(resp)
                        or _DEFAULT_RATE_LIMIT_WAIT
                    )
                    msg = (
                        f"  [Rate limit] 429 on {label or url} — "
                        f"attempt {attempt}/{MAX_RETRIES}, "
                        f"retrying in {wait:.0f}s"
                    )
                    print(msg)
                    logger.warning("%s", msg.strip())
                else:
                    wait = _backoff_seconds(attempt)
                    logger.warning(
                        "HTTP %d on %s — attempt %d/%d, "
                        "retrying in %.1fs",
                        resp.status_code,
                        label or url,
                        attempt,
                        MAX_RETRIES,
                        wait,
                    )

                last_exc = CurlHTTPError(
                    f"HTTP Error {resp.status_code}", 0, resp,
                )

            except CurlHTTPError:
                # Non-retryable status (e.g. 404) — propagate immediately
                # rather than treating it as a transient connection error.
                raise
            except CurlRequestException as exc:
                wait = _backoff_seconds(attempt)
                logger.warning(
                    "Request error on %s — attempt %d/%d, "
                    "retrying in %.1fs: %s",
                    label or url, attempt, MAX_RETRIES, wait, exc,
                )
                last_exc = exc

            if attempt < MAX_RETRIES:
                await asyncio.sleep(wait)

        if (
            isinstance(last_exc, CurlHTTPError)
            and last_exc.response is not None
            and last_exc.response.status_code == 429
        ):
            print(
                f"  [Rate limit] Gave up on {label or url} "
                f"after {MAX_RETRIES} attempts — still throttled.",
            )
        logger.error(
            "All %d retries exhausted for %s", MAX_RETRIES, label or url,
        )
        raise last_exc  # type: ignore[misc]

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def fetch_sale_products(self) -> list[UniqloProduct]:
        """Fetch products flagged as on sale.

        Only queries the listing sources that return data for the configured
        country (see :attr:`CountryCapabilities.listing_sources`).  Results
        from all sources are merged and deduplicated by product ID.
        """
        queries: dict[str, dict[str, str]] = {}
        for source in self._config.capabilities.listing_sources:
            if source == "sale_paths":
                for path_id in self._config.uniqlo.sale_paths:
                    queries[f"path:{path_id}"] = {"path": path_id}
            else:
                queries[source] = _FLAG_SOURCE_PARAMS[source]

        results = await asyncio.gather(
            *(self._fetch_all(extra_params=params) for params in queries.values()),
        )

        seen: set[str] = set()
        merged: list[UniqloProduct] = []
        counts: dict[str, int] = {}
        for label, batch in zip(queries, results):
            count = 0
            for product in batch:
                if product.product_id not in seen:
                    seen.add(product.product_id)
                    merged.append(product)
                    count += 1
            counts[label] = count

        parts = " + ".join(f"{count} {source}" for source, count in counts.items())
        logger.info(
            "Fetched %s = %d unique sale candidates", parts, len(merged),
        )
        return merged

    async def fetch_all_products(self) -> list[UniqloProduct]:
        """Fetch every product from the catalogue, handling pagination."""
        return await self._fetch_all()

    async def fetch_products_by_ids(
        self, product_ids: list[str],
    ) -> list[UniqloProduct]:
        """Fetch specific products by ID, regardless of sale status."""
        if not product_ids:
            return []
        return await self._fetch_all(
            extra_params={"productIds": ",".join(product_ids)},
        )

    async def fetch_product_l2s(
        self, product_id: str, price_group: str,
    ) -> list[dict]:
        """Fetch L2 variants (color × size) for a single product."""
        url = (
            f"{self._base_url}/{product_id}"
            f"/price-groups/{price_group}"
        )
        try:
            resp = await self._request(
                url,
                params=_HTTP_FAILURE_PARAMS,
                label=f"L2s({product_id})",
            )
            data = resp.json()
            return data.get("result", {}).get("l2s", [])
        except Exception:
            logger.exception("Failed to fetch L2s for %s", product_id)
            return []

    async def fetch_variant_stock(
        self, product_id: str, price_group: str,
    ) -> dict[str, dict]:
        """Fetch per-variant stock for a product.

        Returns a mapping of ``l2Id`` → stock info dict with at least
        ``statusCode`` (``IN_STOCK``, ``LOW_STOCK``, or ``STOCK_OUT``).
        """
        url = (
            f"{self._base_url}/{product_id}"
            f"/price-groups/{price_group}/stock"
        )
        try:
            resp = await self._request(
                url,
                params=_HTTP_FAILURE_PARAMS,
                label=f"stock({product_id})",
            )
            data = resp.json()
            return data.get("result", {})
        except Exception:
            logger.exception(
                "Failed to fetch stock for %s (pg=%s)",
                product_id, price_group,
            )
            return {}

    # ------------------------------------------------------------------
    # Pagination
    # ------------------------------------------------------------------

    async def _fetch_all(
        self, extra_params: dict[str, str] | None = None,
    ) -> list[UniqloProduct]:
        """Fetch every page of the products listing for *extra_params*."""
        all_products: list[UniqloProduct] = []
        offset = 0

        while True:
            page = await self._fetch_page(offset, extra_params)
            if page is None:
                break

            all_products.extend(page.result.items)
            total = page.result.pagination.total
            offset += PAGE_SIZE
            logger.debug("Fetched %d / %d products", len(all_products), total)

            if offset >= total:
                break

        return all_products

    async def _fetch_page(
        self,
        offset: int,
        extra_params: dict[str, str] | None = None,
    ) -> UniqloApiResponse | None:
        params: dict[str, Any] = {
            "offset": offset,
            "limit": PAGE_SIZE,
            **_HTTP_FAILURE_PARAMS,
        }
        if extra_params:
            params.update(extra_params)

        try:
            resp = await self._request(
                self._base_url,
                params=params,
                label=f"page(offset={offset})",
            )
            data = resp.json()

            if data.get("status") != "ok":
                logger.error("API returned non-ok status: %s", data)
                return None

            return UniqloApiResponse.model_validate(data)

        except Exception:
            logger.exception(
                "Failed to fetch page at offset %d", offset,
            )
            return None
