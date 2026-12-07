"""Fetch homepage metrics via SerpApi (recommended) or a single Scholar profile request.

Direct HTML metric selectors/order are adapted from scholarly's AuthorParser._fill_indices
(Unlicense). See THIRD_PARTY_NOTICES.md for the pinned upstream source.
"""

import argparse
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import re
import sys
import time
from urllib.parse import parse_qs, urlparse

import requests
from bs4 import BeautifulSoup

LOG = logging.getLogger(__name__)
PROFILE_URL = "https://scholar.google.com/citations"
SERPAPI_URL = "https://serpapi.com/search.json"
REQUEST_HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; ScholarMetrics/1.0; +https://chang-xinhai.github.io/)"}
METRICS = ("citedby", "citedby5y", "hindex", "hindex5y", "i10index", "i10index5y")


class ScholarError(RuntimeError):
    """An unsuccessful fetch must never replace previously published metrics."""


def _validate_scholar_id(scholar_id):
    if not re.fullmatch(r'[A-Za-z0-9_-]+', scholar_id):
        raise ScholarError("GOOGLE_SCHOLAR_ID must be a profile ID, not a URL.")


def _parse_non_negative_int(value, label):
    if isinstance(value, bool) or value is None:
        raise ScholarError(f"Non-numeric Scholar metric ({label}); refusing to replace it with zero.")
    if isinstance(value, int):
        if value < 0:
            raise ScholarError(f"Negative Scholar metric ({label}); refusing to publish invalid data.")
        return value
    cleaned = str(value).strip().replace(',', '').replace('\u00a0', '').replace(' ', '')
    if not re.fullmatch(r'[0-9]+', cleaned):
        raise ScholarError(f"Non-numeric Scholar metric ({label}); refusing to replace it with zero.")
    return int(cleaned)


def _extract_serpapi_pair(table, key):
    for entry in table:
        if isinstance(entry, dict) and isinstance(entry.get(key), dict):
            bucket = entry[key]
            all_val = _parse_non_negative_int(bucket.get("all"), f"{key}.all")
            since_keys = [k for k in bucket.keys() if k.startswith("since_")]
            if not since_keys:
                raise ScholarError(f"Missing recent-window value for {key} in SerpApi response.")
            since_val = _parse_non_negative_int(bucket.get(since_keys[0]), f"{key}.{since_keys[0]}")
            return all_val, since_val
    raise ScholarError(f"Missing {key} row in SerpApi cited_by.table.")


def parse_serpapi_profile(payload, scholar_id):
    if not isinstance(payload, dict):
        raise ScholarError("SerpApi response is not a JSON object.")
    if payload.get("error"):
        raise ScholarError(f"SerpApi returned an error: {payload['error']}")
    author = payload.get("author")
    name = author.get("name", "").strip() if isinstance(author, dict) else ""
    if not name:
        raise ScholarError("SerpApi response is missing author.name.")
    cited_by = payload.get("cited_by")
    table = cited_by.get("table") if isinstance(cited_by, dict) else None
    if not isinstance(table, list) or len(table) < 3:
        raise ScholarError("SerpApi response is missing cited_by.table metrics.")
    citedby, citedby5y = _extract_serpapi_pair(table, "citations")
    hindex, hindex5y = _extract_serpapi_pair(table, "h_index")
    i10index, i10index5y = _extract_serpapi_pair(table, "i10_index")
    return {
        "scholar_id": scholar_id,
        "name": name,
        "citedby": citedby,
        "citedby5y": citedby5y,
        "hindex": hindex,
        "hindex5y": hindex5y,
        "i10index": i10index,
        "i10index5y": i10index5y,
        "source": "serpapi-google-scholar",
    }


def fetch_profile_serpapi(scholar_id, api_key, session=None):
    _validate_scholar_id(scholar_id)
    if not api_key or not api_key.strip():
        raise ScholarError("SERPAPI_API_KEY is empty.")
    client = session or requests.Session()
    params = {
        "engine": "google_scholar_author",
        "author_id": scholar_id,
        "hl": "en",
        "api_key": api_key.strip(),
    }
    for attempt in range(1, 3):
        LOG.info("Fetching Scholar profile %s via SerpApi (attempt %s/2)", scholar_id, attempt)
        started = time.monotonic()
        try:
            response = client.get(SERPAPI_URL, params=params, headers=REQUEST_HEADERS, timeout=(10, 25))
        except requests.RequestException as exc:
            # Never log exception details that could include api_key in URLs.
            LOG.warning("SerpApi request failed after %.1fs: %s", time.monotonic() - started,
                        type(exc).__name__)
            if attempt == 2:
                raise ScholarError("SerpApi network request failed twice; old data is unchanged.") from None
            time.sleep(5)
            continue
        LOG.info("SerpApi HTTP %s in %.1fs", response.status_code, time.monotonic() - started)
        if response.status_code in (401, 403):
            raise ScholarError(f"SerpApi authentication/access failed (HTTP {response.status_code}).")
        if response.status_code == 429:
            raise ScholarError("SerpApi rate limit or monthly quota reached (HTTP 429).")
        if response.status_code in (500, 502, 503, 504) and attempt == 1:
            time.sleep(5)
            continue
        if response.status_code != 200:
            raise ScholarError(f"Unexpected SerpApi HTTP {response.status_code}.")
        try:
            payload = response.json()
        except ValueError:
            raise ScholarError("SerpApi returned invalid JSON.") from None
        data = parse_serpapi_profile(payload, scholar_id)
        data['updated'] = datetime.now(timezone.utc).isoformat()
        return data
    raise ScholarError("No SerpApi Scholar data returned.")


def build_manual_profile(scholar_id, citedby, hindex, i10index=0, name="Xinhai Chang",
                         citedby5y=None, hindex5y=None, i10index5y=None):
    _validate_scholar_id(scholar_id)
    cleaned_name = (name or "").strip()
    if not cleaned_name:
        raise ScholarError("Author name cannot be empty in manual mode.")
    c_all = _parse_non_negative_int(citedby, "citedby")
    h_all = _parse_non_negative_int(hindex, "hindex")
    i10_all = _parse_non_negative_int(i10index, "i10index")
    c_5y = c_all if citedby5y is None else _parse_non_negative_int(citedby5y, "citedby5y")
    h_5y = h_all if hindex5y is None else _parse_non_negative_int(hindex5y, "hindex5y")
    i10_5y = i10_all if i10index5y is None else _parse_non_negative_int(i10index5y, "i10index5y")
    return {
        "scholar_id": scholar_id,
        "name": cleaned_name,
        "citedby": c_all,
        "citedby5y": c_5y,
        "hindex": h_all,
        "hindex5y": h_5y,
        "i10index": i10_all,
        "i10index5y": i10_5y,
        "source": "google-scholar-manual",
        "updated": datetime.now(timezone.utc).isoformat(),
    }


def parse_profile(html, scholar_id):
    soup = BeautifulSoup(html, "html.parser")
    if soup.select_one('#gs_captcha_ccl, #captcha-form, .g-recaptcha, #recaptcha'):
        raise ScholarError("Google Scholar returned a CAPTCHA; no data was written.")
    name = soup.select_one('#gsc_prf_in')
    table = soup.select_one('#gsc_rsb_st')
    if not name or not name.get_text(strip=True) or table is None:
        raise ScholarError("Response is not a Scholar profile with a statistics table.")
    cells = table.select('td.gsc_rsb_std')
    if len(cells) != 6:
        raise ScholarError("Incomplete statistics table; refusing to publish partial data.")
    values = [_parse_non_negative_int(cell.get_text(strip=True), "table") for cell in cells]
    # The profile exposes All / Since YEAR pairs, in this order.
    labels = [row.find('td').get_text(' ', strip=True).lower()
              for row in table.select('tr') if row.select('td.gsc_rsb_std')]
    if labels != ['citations', 'h-index', 'i10-index']:
        raise ScholarError("Unexpected statistics row order; Scholar markup may have changed.")
    return {"scholar_id": scholar_id, "name": name.get_text(strip=True),
            **dict(zip(METRICS, values)), "source": "google-scholar"}


def fetch_profile(scholar_id, session=None):
    _validate_scholar_id(scholar_id)
    client = session or requests.Session()
    for attempt in range(1, 3):
        LOG.info("Fetching Scholar profile %s (attempt %s/2)", scholar_id, attempt)
        started = time.monotonic()
        try:
            response = client.get(PROFILE_URL, params={"user": scholar_id, "hl": "en"},
                                  headers=REQUEST_HEADERS, timeout=(10, 20))
        except requests.RequestException as exc:
            # Do not log exception URLs: custom proxy credentials may be present.
            LOG.warning("Request failed after %.1fs: %s", time.monotonic() - started,
                        type(exc).__name__)
            if attempt == 2:
                raise ScholarError("Scholar network request failed twice; old data is unchanged.") from None
            time.sleep(5)
            continue
        LOG.info("Scholar HTTP %s in %.1fs", response.status_code, time.monotonic() - started)
        if response.status_code in (403, 429):
            raise ScholarError(f"Scholar blocked/rate-limited this connection (HTTP {response.status_code}); no retry or CAPTCHA solving attempted.")
        if response.status_code in (500, 502, 503, 504) and attempt == 1:
            time.sleep(5)
            continue
        if response.status_code != 200:
            raise ScholarError(f"Unexpected Scholar HTTP {response.status_code}.")
        final_url = urlparse(response.url)
        if final_url.hostname != 'scholar.google.com' or parse_qs(final_url.query).get('user') != [scholar_id]:
            raise ScholarError("Scholar redirected away from the requested profile.")
        data = parse_profile(response.content, scholar_id)
        data['updated'] = datetime.now(timezone.utc).isoformat()
        return data
    raise ScholarError("No Scholar data returned.")


def write_results(data, output_dir):
    output_dir.mkdir(parents=True, exist_ok=True)
    outputs = {
        'gs_data.json': data,
        'gs_data_shieldsio.json': {"schemaVersion": 1, "label": "citations", "message": str(data['citedby'])},
    }
    for filename, payload in outputs.items():
        destination = output_dir / filename
        temporary = destination.with_suffix('.json.tmp')
        temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        temporary.replace(destination)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output-dir', type=Path, default=Path(__file__).parent / 'results')
    parser.add_argument('--manual', action='store_true',
                        help='Write manually supplied Scholar metrics instead of querying remotely')
    parser.add_argument('--citedby', help='Total citations (manual mode)')
    parser.add_argument('--hindex', help='Total h-index (manual mode)')
    parser.add_argument('--i10index', default='0', help='Total i10-index (manual mode)')
    parser.add_argument('--citedby5y', help='Recent 5-year citations (manual mode, defaults to citedby)')
    parser.add_argument('--hindex5y', help='Recent 5-year h-index (manual mode, defaults to hindex)')
    parser.add_argument('--i10index5y', help='Recent 5-year i10-index (manual mode, defaults to i10index)')
    parser.add_argument('--name', default='Xinhai Chang', help='Author display name (manual mode)')
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s', stream=sys.stdout)
    try:
        scholar_id = os.environ.get('GOOGLE_SCHOLAR_ID', '').strip()
        if not scholar_id:
            raise ScholarError('GOOGLE_SCHOLAR_ID is not configured.')
        if args.manual:
            if args.citedby is None or args.hindex is None:
                raise ScholarError('Manual mode requires --citedby and --hindex.')
            data = build_manual_profile(
                scholar_id,
                citedby=args.citedby,
                hindex=args.hindex,
                i10index=args.i10index,
                name=args.name,
                citedby5y=args.citedby5y,
                hindex5y=args.hindex5y,
                i10index5y=args.i10index5y,
            )
        else:
            serpapi_key = os.environ.get('SERPAPI_API_KEY', '').strip()
            if serpapi_key:
                data = fetch_profile_serpapi(scholar_id, serpapi_key)
            else:
                LOG.info('SERPAPI_API_KEY is not set; falling back to direct Scholar profile fetch.')
                data = fetch_profile(scholar_id)
        write_results(data, args.output_dir)
    except (ScholarError, OSError) as exc:
        LOG.error('%s', exc)
        return 1
    LOG.info('Updated %s (%s): citations=%s, h-index=%s, timestamp=%s',
             data['name'], data['source'], data['citedby'], data['hindex'], data['updated'])
    return 0


if __name__ == '__main__':
    sys.exit(main())
