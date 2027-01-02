import logging
import re
from urllib.parse import urlsplit

from blocking_tools import web_search_async
from web_lookup import _is_ssrf_host, _is_valid_http_url, sanitize_excerpt as _sanitize_text


logger = logging.getLogger(__name__)


async def perform_search(query: str, max_results: int = 2) -> str:
    # Очистка запроса с сохранением дозировок, соотношений вида 1:100000, дробей, процентов и дефисов
    clean_query = re.sub(r"(?<!\d):|:(?!\d)|[^\w\s./%+:°-]", " ", str(query or "")).strip()
    clean_query = re.sub(r"\s+", " ", clean_query)
    if not clean_query:
        return "Информации не найдено."

    try:
        results, error = await web_search_async(clean_query, max_results, timeout=45)
        short_query = " ".join(clean_query.split()[:4])
        if not results and short_query != clean_query:
            results, error = await web_search_async(short_query, max_results, timeout=45)
        if not results:
            try:
                import web_lookup
                sci_query = web_lookup.build_scientific_query(clean_query)
                if sci_query and sci_query not in (clean_query, short_query):
                    results, error = await web_search_async(sci_query, max_results, timeout=45)
            except Exception as sci_err:
                logger.debug("search_engine_safe scientific fallback failed: %s", sci_err)

        if error:
            logger.warning("search subprocess failed: %s", error)
        if not results:
            if error:
                return "Поиск временно недоступен (сбой внешнего сервиса)."
            return "Информации не найдено."

        try:
            import web_lookup
            ranked, report = web_lookup.rank_sources(results, max_sources=max_results)
            if ranked:
                results = ranked
            elif report.get("ads"):
                return web_lookup.NOTHING_USABLE
        except Exception as rank_err:
            logger.debug("search_engine_safe rank_sources skipped: %s", rank_err)

        formatted = []
        for r in results:
            if isinstance(r, dict):
                raw_txt = r.get("text") or r.get("content") or r.get("body") or ""
                txt = _sanitize_text(str(raw_txt).strip()) if isinstance(raw_txt, str) else ""
                raw_url = r.get("url") or r.get("href") or ""
                url = raw_url.strip() if isinstance(raw_url, str) else ""
                if url and not _is_valid_http_url(url):
                    continue
                host = (urlsplit(url).hostname or "").lower() if url else ""
                if url and _is_ssrf_host(host):
                    logger.warning("search_engine_safe SSRF dropped host=%s", host)
                    continue
                if txt and url:
                    formatted.append(f"🔹 {txt} \n(Источник: {url})")
                elif txt:
                    formatted.append(f"🔹 {txt}")
            elif isinstance(r, str) and r.strip():
                clean_r = _sanitize_text(r.strip())
                if clean_r:
                    formatted.append(clean_r)

        return "\n\n".join(formatted) if formatted else "Информации не найдено."
    except Exception as exc:
        logger.error("search subprocess wrapper failed: %s", exc)
        return "Ошибка поиска."

