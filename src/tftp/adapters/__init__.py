"""Source adapters, keyed by source_type."""

from __future__ import annotations

from tftp.adapters import gdelt, government, legistar, muckrock, q4, rss, webpage, x
from tftp.adapters.base import Collector
from tftp.dispatch import Adapter

ADAPTERS: dict[str, Adapter] = {
    "rss": rss.rss_adapter,
    "webpage": webpage.webpage_adapter,
    "q4_press_api": q4.q4_press_adapter,
    "federal_register_api": government.federal_register_adapter,
    "sec_edgar": government.sec_edgar_adapter,
    "usaspending_api": government.usaspending_adapter,
    "sam_gov_api": government.sam_gov_adapter,
    "x_account": x.timeline_adapter,
    "x_search": x.search_adapter,
    "gdelt_api": gdelt.gdelt_adapter,
    "legistar_api": legistar.legistar_adapter,
    "muckrock_api": muckrock.muckrock_adapter,
}

# The fetch-and-parse step of each adapter, without persistence (`tftp sources test`).
COLLECTORS: dict[str, Collector] = {
    "rss": rss._collect,
    "webpage": webpage._collect,
    "q4_press_api": q4._collect,
    "federal_register_api": government._collect_federal_register,
    "sec_edgar": government._collect_edgar,
    "usaspending_api": government._collect_usaspending,
    "sam_gov_api": government._collect_sam,
    "gdelt_api": gdelt._collect,
    "legistar_api": legistar._collect,
    "muckrock_api": muckrock._collect,
}
