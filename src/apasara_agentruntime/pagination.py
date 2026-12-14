# -*- coding: utf-8 -*-
"""Pagination helpers for platform native list endpoints."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, Generic, Iterator, List, Optional, Tuple, TypeVar

T = TypeVar("T")


@dataclass(frozen=True)
class Page(Generic[T]):
    """One page of results plus the cursor for the next one."""

    items: List[T] = field(default_factory=list)
    next_token: Optional[str] = None

    def __iter__(self) -> Iterator[T]:
        return iter(self.items)

    def __len__(self) -> int:
        return len(self.items)

    def __bool__(self) -> bool:
        return bool(self.items)


def iter_pages(
    fetch: Callable[[Optional[str]], Page[T]],
    *,
    first_token: Optional[str] = None,
    max_pages: Optional[int] = None,
) -> Iterator[T]:
    """Yield every item, following ``next_token`` until exhausted."""
    token = first_token
    pages = 0
    while True:
        page = fetch(token)
        for item in page.items:
            yield item
        pages += 1
        if not page.next_token:
            return
        if max_pages is not None and pages >= max_pages:
            return
        token = page.next_token


def split_list_params(
    limit: Optional[int] = None,
    next_token: Optional[str] = None,
    **filters: object,
) -> Tuple[dict, dict]:
    """Split pagination cursors from resource filters for a query string."""
    params: dict = {}
    if limit is not None:
        if limit <= 0:
            raise ValueError("limit must be greater than 0")
        params["limit"] = limit
    if next_token:
        params["next_token"] = next_token
    for key, value in filters.items():
        if value is None:
            continue
        params[key] = value
    return params, {}


#: Keys a list payload may use for its item array.
ITEM_KEYS = ("items", "data", "results")


def page_from_payload(
    payload: Any,
    parse_item: Callable[[Any], T],
    *,
    item_keys: Tuple[str, ...] = ITEM_KEYS,
    resource_key: Optional[str] = None,
) -> Page[T]:
    """Build a :class:`Page` from a platform list response.

    Accepts ``{"items": [...], "next_token": "..."}`` as well as a resource
    named array (``{"workload_identities": [...]}``) and a bare array.
    """
    if payload is None:
        return Page()
    if isinstance(payload, list):
        return Page(items=[parse_item(item) for item in payload])
    if not isinstance(payload, dict):
        raise TypeError(f"unexpected list payload type: {type(payload).__name__}")

    raw_items: Optional[List[Any]] = None
    if resource_key and isinstance(payload.get(resource_key), list):
        raw_items = payload[resource_key]
    if raw_items is None:
        for key in item_keys:
            value = payload.get(key)
            if isinstance(value, list):
                raw_items = value
                break
    if raw_items is None:
        for value in payload.values():
            if isinstance(value, list):
                raw_items = value
                break
    if raw_items is None:
        raw_items = []

    next_token = payload.get("next_token") or payload.get("nextToken")
    return Page(
        items=[parse_item(item) for item in raw_items],
        next_token=str(next_token) if next_token else None,
    )


__all__ = ["ITEM_KEYS", "Page", "iter_pages", "page_from_payload", "split_list_params"]
