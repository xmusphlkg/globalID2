"""Shandong CDC Bureau's public epidemic-information listing.

Shandong CDC migrated from its legacy jpaas-publish-server API to Hanweb JCMS
(/module/xxgk/search.jsp) under column SDJK2501 (col393078). Keep the published
site, agency area and epidemic-column identifiers fixed while paging.
"""

from .base import ProvinceSourceConfig

LISTING_URL = "http://jkj.shandong.gov.cn/module/xxgk/search.jsp"
LISTING_POST_DATA = (
    ("standardXxgk", "1"),
    ("infotypeId", "SDJK2501"),
    ("vc_title", ""),
    ("vc_number", ""),
    ("area", "11370000MB2533855A"),
    ("divid", "div393176"),
    ("jdid", "604"),
    ("currpage", "1"),
)


ADAPTER = ProvinceSourceConfig(
    "CN-SD", "Shandong, China", "山东省", "370000",
    LISTING_URL, "table_or_attachment",
    index_post_data=LISTING_POST_DATA,
    index_page_parameter="currpage",
    max_index_pages=3,
    report_title_contains=("山东省",),
)
