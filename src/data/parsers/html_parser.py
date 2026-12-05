"""
GlobalID V2 HTML Table Parser

Parses HTML pages containing infectious disease data tables. Supports both
English (Diseases / Cases / Deaths) and Chinese (疾病名称 / 病例数 / 死亡数) formats.

Design principles:
  - parse(html_content)  accepts HTML strings only (single responsibility).
  - fetch_and_parse(url) is the explicit method that owns network I/O.
"""
from typing import Dict, Optional
import base64
import json
import re
from urllib.parse import urlsplit

import pandas as pd
import requests
from bs4 import BeautifulSoup

from src.core import get_logger
from src.core.missing_values import normalize_rate_columns
from .base import BaseParser, ParseResult

logger = get_logger(__name__)

_FETCH_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": (
        "text/html,application/xhtml+xml,application/xml;"
        "q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8"
    ),
    "Accept-Language": "en-US,en;q=0.9,zh-CN;q=0.8,zh;q=0.7",
    "DNT": "1",
    "Connection": "keep-alive",
    "Upgrade-Insecure-Requests": "1",
}


class HTMLTableParser(BaseParser):
    """
    HTML table parser for infectious disease reports.

    Parses 3-column tables (Disease / Cases / Deaths) from China CDC and
    government websites. Supports both English and Chinese source formats.

    ``parse()`` accepts HTML strings only.
    Use ``fetch_and_parse(url)`` when you need to download and parse in one call.
    """

    def __init__(self):
        super().__init__()
        # Session is created lazily in fetch_and_parse only
        self._session: Optional[requests.Session] = None

    @property
    def _http_session(self) -> requests.Session:
        """Lazy-init HTTP session for fetch_and_parse."""
        if self._session is None:
            self._session = requests.Session()
            self._session.headers.update(_FETCH_HEADERS)
        return self._session

    # ──────────────────────────────────────────────────────────────────────────
    # Public API
    # ──────────────────────────────────────────────────────────────────────────

    def parse(self, content: str, **kwargs) -> ParseResult:
        """
        Parse an HTML string and extract table data.

        Args:
            content: Pre-fetched HTML string (URLs are not accepted here).
            **kwargs:
                - url:        Record the data source URL.
                - title:      Page title.
                - date:       Report date.
                - year_month: Year-month string (e.g. "2025 January").
                - source:     Data source name.
                - language:   Language (``'en'`` or ``'zh'``).

        Returns:
            :class:`ParseResult`
        """
        url = kwargs.get("url", "")
        title = kwargs.get("title", "")
        language = kwargs.get("language", "en")

        html_content = content
        try:
            
            # 解析HTML
            soup = BeautifulSoup(html_content, "html.parser")
            if self.is_security_verification(html_content):
                raise ValueError("Upstream blocked: Security Verification challenge page")
            
            # 提取表格
            government_report = language == "zh" and kwargs.get("source") == "Gov Data"
            if government_report:
                tables = self.government_monthly_tables(soup, kwargs.get("date"))
            else:
                tables = self._embedded_cdc_tables(soup, url=url, language=language) or soup.find_all("table")
            if not tables:
                return ParseResult(
                    source_url=url,
                    source_title=title,
                    success=False,
                    error_message="No table found in HTML",
                    metadata=kwargs,
                )
            
            # Layout/template tables can precede the actual surveillance table.
            df = pd.DataFrame()
            for table in tables:
                candidate = self._extract_table_data(table, allow_implicit_body=government_report)
                if not candidate.empty:
                    df = candidate
                    break
            self.logger.debug(f"Extracted DataFrame shape: {df.shape}")
            
            if df.empty:
                return ParseResult(
                    source_url=url,
                    source_title=title,
                    success=False,
                    error_message="Table is empty",
                    metadata=kwargs,
                )
            
            # 清洗数据
            if language == "zh":
                cleaned_df = self._clean_chinese_data(df, kwargs)
            else:
                cleaned_df = self._clean_english_data(df, kwargs)
            
            # 验证数据
            if not self.validate(cleaned_df):
                return ParseResult(
                    source_url=url,
                    source_title=title,
                    data=cleaned_df,
                    success=False,
                    error_message="Data validation failed",
                    metadata=kwargs,
                )
            
            return ParseResult(
                source_url=url,
                source_title=title,
                data=cleaned_df,
                raw_content=html_content,
                success=True,
                metadata=kwargs,
            )
        except Exception as e:
            self.logger.error(f"[HTMLTableParser] Parse failed | error={e}")
            return ParseResult(
                source_url=url,
                source_title=title,
                success=False,
                error_message=str(e),
                metadata=kwargs,
            )

    @staticmethod
    def government_monthly_tables(soup, date):
        if not date or not soup.title:
            return []
        title = re.sub(r"\s+", "", soup.title.get_text(strip=True))
        if not re.search(rf"(?<!\d){date.year}年0?{date.month}月全国(?:法定)?传染病疫情概况", title):
            return []
        tables = []
        for table in soup.find_all("table"):
            rows = table.find_all("tr")
            if len(rows) < 2:
                continue
            columns = [re.sub(r"\s+", "", cell.get_text(strip=True))
                       for cell in rows[0].find_all(["td", "th"], recursive=False)]
            if (len(columns) == 3 and columns[0] == "病名" and columns[1] == "发病数"
                    and re.fullmatch(r"死亡数[0-9*＊¹²³]*", columns[2])):
                tables.append(table)
        return tables if len(tables) == 1 else []

    @staticmethod
    def is_security_verification(content: str) -> bool:
        soup = BeautifulSoup(content, "html.parser")
        title = soup.title.get_text(" ", strip=True).casefold() if soup.title else ""
        return title in {"security verification", "checking your browser - recaptcha"} or bool(
            soup.select_one("#captcha-container, #tianai-captcha-slider")
        )

    @staticmethod
    def _embedded_cdc_tables(soup, *, url: str, language: str):
        """Decode publisher-provided data without evaluating JavaScript or HTTP."""
        if urlsplit(url).hostname != "weekly.chinacdc.cn":
            return []
        assignment = re.compile(r"\b(?:var\s+)?article_meta_data\s*=\s*(['\"])(.*?)\1", re.S)
        for script in soup.find_all("script"):
            match = assignment.search(script.string or script.get_text())
            if match is None:
                continue
            encoded = match.group(2)
            if len(encoded) > 8_000_000:
                raise ValueError("CDC embedded article metadata exceeds size limit")
            try:
                payload = json.loads(base64.b64decode(encoded, validate=True).decode("utf-8"))
            except (ValueError, UnicodeError) as exc:
                raise ValueError("Invalid CDC embedded article metadata") from exc
            if not isinstance(payload, dict) or not isinstance(payload.get("tableList"), list):
                raise ValueError("CDC embedded article metadata lacks tableList")
            tables = []
            preferred = ("contentCn", "contentEn") if language == "zh" else ("contentEn", "contentCn")
            for item in payload["tableList"]:
                if not isinstance(item, dict):
                    raise ValueError("Invalid CDC embedded table entry")
                content = next((item.get(key) for key in preferred if item.get(key)), "")
                if not isinstance(content, str):
                    raise ValueError("Invalid CDC embedded table content")
                for table in BeautifulSoup(content, "html.parser").find_all("table"):
                    heading = " ".join(row.get_text(" ", strip=True) for row in table.find_all("tr")[:2]).casefold()
                    if not all(word in heading for word in ("disease", "cases", "deaths")):
                        continue
                    tables.append(table)
            if not tables:
                raise ValueError("CDC embedded metadata has no disease/cases/deaths table")
            return tables
        return []

    @staticmethod
    def _without_header(df: pd.DataFrame) -> pd.DataFrame:
        """Headers may live in thead; never discard the first disease row."""
        if not df.empty and str(df.iloc[0, 0]).strip().casefold() in {
            "disease", "diseases", "病种", "疾病", "疾病名称", "病名",
        }:
            return df.iloc[1:].copy()
        return df.copy()
    
    def _extract_table_data(self, table, *, allow_implicit_body=False) -> pd.DataFrame:
        """
        Extract row data from a BeautifulSoup table element.

        Args:
            table: BeautifulSoup ``<table>`` element.

        Returns:
            DataFrame with columns ``["Diseases", "Cases", "Deaths"]``.
        """
        data = []
        
        # 只提取表体数据，忽略表头和表尾
        tbody = table.find("tbody")
        if tbody or allow_implicit_body:
            rows = (tbody or table).find_all("tr")
            for tr in rows:
                if not tbody and tr.find_parent(["thead", "tfoot"]):
                    continue
                cells = tr.find_all("td")
                if cells:
                    row = []
                    for td in cells:
                        # Remove superscript tags (usually footnote markers)
                        for sup in td.find_all("sup"):
                            sup.decompose()
                        text = td.get_text(strip=True)
                        row.append(text)
                    # Keep only 3-column rows (skip footnote rows)
                    if len(row) == 3:
                        data.append(row)
        
        if not data:
            return pd.DataFrame()
        
        # 创建DataFrame
        df = pd.DataFrame(data)
        self.logger.debug(f"Created DataFrame shape: {df.shape}")
        
        # Ensure exactly 3 columns; truncate if more
        if len(df.columns) > 3:
            self.logger.debug(f"Truncating to 3 columns from {len(df.columns)}")
            df = df.iloc[:, :3]
        elif len(df.columns) < 3:
            self.logger.warning(f"Insufficient columns: {len(df.columns)}")
            return pd.DataFrame()
        
        # 设置列名
        df.columns = ["Diseases", "Cases", "Deaths"]
        self.logger.debug(f"Final DataFrame shape: {df.shape}")
        
        return df
    
    def _clean_english_data(self, df: pd.DataFrame, metadata: Dict) -> pd.DataFrame:
        """
        Clean an English-format table DataFrame.

        Args:
            df:       Raw DataFrame from ``_extract_table_data``.
            metadata: Crawl metadata (date, url, source, …).

        Returns:
            Cleaned DataFrame with standardised columns.
        """
        self.logger.debug(f"_clean_english_data input DataFrame shape: {df.shape}")
        
        # 复制数据，避免修改原始数据
        data = self._without_header(df)
        self.logger.debug(f"After skipping header: {data.shape}")
        
        # 设置列名
        if len(data.columns) >= 3:
            data.columns = ["Diseases", "Cases", "Deaths"]
        else:
            self.logger.warning(f"Insufficient columns: {len(data.columns)}")
            return pd.DataFrame()
        
        # Keep the publisher's exact label for source-series identity and
        # provenance before producing the legacy cleaned display value.
        data["RawDiseaseLabel"] = data["Diseases"].astype(str).str.strip()

        # 清洗疾病名称（移除特殊字符）
        data["Diseases"] = data["Diseases"].str.replace(r"[^\w\s]", "", regex=True)
        data["Diseases"] = data["Diseases"].str.strip()
        
        # 添加额外的列
        date_value = metadata.get("date")
        
        try:
            # 处理DOI字段，如果是列表则转换为字符串
            doi_value = metadata.get("doi", "missing")
            if isinstance(doi_value, list):
                doi_value = "; ".join(doi_value)
            data["DOI"] = doi_value
            data["URL"] = metadata.get("url", "")
            data["Date"] = date_value
            data["YearMonthDay"] = date_value.strftime("%Y/%m/%d") if date_value else ""
            data["YearMonth"] = metadata.get("year_month", "")
            data["Source"] = metadata.get("source", "")
            data["Province"] = "China"
            data["ProvinceCN"] = "全国"
            data["ADCode"] = "100000"
            data["Incidence"] = None
            data["Mortality"] = None
            data["DiseasesCN"] = ""  # populated via mapping in a later step
        except Exception as e:
            self.logger.error(f"Error adding columns: {e}")
            raise
        
        # 重新排序列
        column_order = [
            "Date", "YearMonthDay", "YearMonth",
            "Diseases", "DiseasesCN", "RawDiseaseLabel",
            "Cases", "Deaths",
            "Incidence", "Mortality",
            "ProvinceCN", "Province", "ADCode",
            "DOI", "URL", "Source"
        ]
        
        # 确保所有列都存在
        for col in column_order:
            if col not in data.columns:
                data[col] = ""
        
        self.logger.debug(f"Final columns: {list(data.columns)}")
        
        return normalize_rate_columns(data[column_order], copy=False)
    
    def _clean_chinese_data(self, df: pd.DataFrame, metadata: Dict) -> pd.DataFrame:
        """
        Clean a Chinese-format table DataFrame.

        Args:
            df:       Raw DataFrame from ``_extract_table_data``.
            metadata: Crawl metadata (date, url, source, …).

        Returns:
            Cleaned DataFrame with standardised columns.
        """
        data = self._without_header(df)
        
        # 设置列名
        if len(data.columns) >= 3:
            data.columns = ["DiseasesCN", "Cases", "Deaths"]
        else:
            self.logger.warning(f"Insufficient columns: {len(data.columns)}")
            return pd.DataFrame()
        
        # Keep the nationwide A/B/C total. Its newer wording also contains
        # 合计, which the source uses separately for partial subtotals.
        native_totals = {"甲乙丙类总计", "甲乙丙类传染病总计", "甲乙丙类传染病合计"}
        labels = data["DiseasesCN"].str.strip()
        data = data[~labels.str.contains("合计", na=False) | labels.isin(native_totals)].copy()

        # Preserve punctuation and qualifiers exactly as published.  The
        # compatibility columns below may still be cleaned for legacy mapping.
        data["RawDiseaseLabel"] = data["DiseasesCN"].astype(str).str.strip()

        # Keep only CJK characters, ASCII alphanumerics, and spaces
        # Unicode CJK range: \u4e00-\u9fff
        data["DiseasesCN"] = data["DiseasesCN"].apply(
            lambda x: ''.join(c for c in str(x) if c.isalnum() or c.isspace() or '\u4e00' <= c <= '\u9fff')
        )
        data["DiseasesCN"] = data["DiseasesCN"].str.strip()
        data.loc[data["DiseasesCN"].isin(native_totals), "DiseasesCN"] = "合计"
        
        # 添加额外的列
        data["DOI"] = metadata.get("doi", "missing")
        data["URL"] = metadata.get("url", "")
        data["Date"] = metadata.get("date")
        data["YearMonthDay"] = metadata.get("date").strftime("%Y/%m/%d") if metadata.get("date") else ""
        data["YearMonth"] = metadata.get("year_month", "")
        data["Source"] = metadata.get("source", "")
        data["Province"] = "China"
        data["ProvinceCN"] = "全国"
        data["ADCode"] = "100000"
        data["Incidence"] = None
        data["Mortality"] = None
        
        # "Diseases" column is populated via mapping in a later step
        data["Diseases"] = ""
        
        # 重新排序列
        column_order = [
            "Date", "YearMonthDay", "YearMonth",
            "Diseases", "DiseasesCN", "RawDiseaseLabel",
            "Cases", "Deaths",
            "Incidence", "Mortality",
            "ProvinceCN", "Province", "ADCode",
            "DOI", "URL", "Source"
        ]
        
        # 确保所有列都存在
        for col in column_order:
            if col not in data.columns:
                data[col] = ""
        
        return normalize_rate_columns(data[column_order], copy=False)
    
    def _is_column_meaningful(self, series: pd.Series) -> bool:
        """
        Check whether a column has at least one meaningful non-empty value.

        Args:
            series: pandas Series to inspect.

        Returns:
            True if at least one value is non-null and non-trivial.
        """
        # 检查是否所有值都是空或只包含空白字符
        non_empty = series.dropna()
        if len(non_empty) == 0:
            return False
        
        # 检查是否所有非空值都是相同的无意义内容
        unique_values = non_empty.unique()
        meaningless_patterns = ["", " ", "-", "—", "N/A", "n/a", "NA", "null", "NULL"]
        
        for val in unique_values:
            if str(val).strip() not in meaningless_patterns:
                return True
        
        return False
    
    def validate(self, data: pd.DataFrame) -> bool:
        """
        Validate a parsed DataFrame.

        Args:
            data: Parsed DataFrame to validate.

        Returns:
            True if the data passes all quality checks.
        """
        if data.empty:
            self.logger.warning("[HTMLTableParser] Validation failed: empty DataFrame")
            return False
        
        # 检查必需的列
        required_columns = ["Diseases", "DiseasesCN", "Cases", "Deaths"]
        for col in required_columns:
            if col not in data.columns:
                self.logger.warning(f"[HTMLTableParser] Missing required column: {col}")
                return False

        # At least one disease name column must have data
        if data["Diseases"].notna().sum() == 0 and data["DiseasesCN"].notna().sum() == 0:
            self.logger.warning("[HTMLTableParser] Both disease name columns are empty")
            return False
        
        # 检查Cases和Deaths列的类型（应该是数字或可转换为数字）
        for col in ["Cases", "Deaths"]:
            if col in data.columns:
                try:
                    pd.to_numeric(data[col], errors="coerce")
                except Exception as e:
                    self.logger.warning(f"[HTMLTableParser] Column {col} cannot be converted to numeric: {e}")
                    return False
        
        return True
    
    def fetch_and_parse(self, url: str, **kwargs) -> ParseResult:
        """
        Fetch HTML from a URL and parse it.

        This method explicitly owns the network I/O, replacing the old
        pattern of passing a URL as the ``content`` argument to ``parse()``.

        Args:
            url:      Page URL to fetch.
            **kwargs: Same optional arguments as ``parse()``.

        Returns:
            :class:`ParseResult`
        """
        kwargs.setdefault("url", url)
        try:
            self.logger.debug(f"Fetching from URL: {url}")
            response = self._http_session.get(url, timeout=30)
            response.raise_for_status()
            return self.parse(response.text, **kwargs)
        except requests.RequestException as exc:
            return ParseResult(
                source_url=url,
                source_title=kwargs.get("title", ""),
                success=False,
                error_message=f"HTTP request failed: {exc}",
                metadata=kwargs,
            )

    def parse_from_url(self, url: str, **kwargs) -> ParseResult:
        """Backward-compatible alias for :meth:`fetch_and_parse`."""
        return self.fetch_and_parse(url, **kwargs)
