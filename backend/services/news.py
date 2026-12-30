import requests
from datetime import date, timedelta
from typing import Any, Dict, List
import os
import re
from datetime import datetime, timezone, time
from difflib import SequenceMatcher
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode
from backend.services.http_client import get


COMPANY_ALIASES = {
    'MSFT': ('Microsoft',), 'AAPL': ('Apple',), 'GOOG': ('Alphabet', 'Google'),
    'GOOGL': ('Alphabet', 'Google'), 'AMZN': ('Amazon',), 'TSLA': ('Tesla',),
    'NVDA': ('Nvidia',), 'META': ('Meta Platforms', 'Facebook'), 'NFLX': ('Netflix',),
    'CAT': ('Caterpillar',),
}
BUSINESS_TERMS = {'shares', 'stock', 'earnings', 'revenue', 'profit', 'quarter', 'dividend',
                  'investor', 'acquisition', 'regulation', 'cybersecurity', 'breach', 'antitrust',
                  'iphone', 'ipad', 'azure', 'aws', 'chip', 'chips', 'gpu', 'cloud', 'buyback', 'ceo'}


def resolve_aliases(ticker, company_name=''):
    from backend.services.cache import load_cache, versioned_key
    names = list(COMPANY_ALIASES.get(ticker.upper(), ()))
    if not company_name:
        cached = load_cache(versioned_key('profile_v2', {'ticker': ticker.upper()}), ttl_seconds=86400)
        company_name = (cached or {}).get('value', {}).get('name', '')
    if company_name and company_name.upper() != ticker.upper():
        names.append(company_name)
        short = re.sub(r'[, .]*(?:incorporated|corporation|inc|corp|ltd|plc)[., ]*$', '', company_name, flags=re.I).strip()
        if len(short) >= 4:
            names.append(short)
    return list(dict.fromkeys(names))


def is_relevant_to_ticker(article, ticker, company_name=''):
    ticker = ticker.upper()
    title = article.get('title') or ''
    text = title + ' ' + (article.get('text') or '')[:500]
    if any(term in title.upper() for term in ('SHOW HN:', 'ASK HN:', 'REFERRAL', 'PROMO CODE', 'OZBARGAIN')):
        return False
    if re.search(r'\$' + re.escape(ticker) + r'\b|\(' + re.escape(ticker) + r'\)', text):
        return True
    business = bool(set(re.findall(r'[a-z]+', text.casefold())) & BUSINESS_TERMS)
    # Short/common symbols (A, IT, CAT, ALL, ONE) require explicit ticker syntax
    # or a resolved company name rather than ordinary-language token matches.
    if len(ticker) >= 3 and ticker not in {'CAT', 'ALL', 'ONE', 'FOR', 'NOW'} and business and re.search(r'(?<![A-Za-z0-9])' + re.escape(ticker) + r'(?![A-Za-z0-9])', title):
        return True
    for name in resolve_aliases(ticker, company_name):
        if re.search(r'(?<!\w)' + re.escape(name) + r'(?!\w)', text, re.I):
            # Entity-only matching for common nouns needs a financial/product cue.
            if name.casefold() not in {'apple', 'amazon', 'alphabet', 'meta'} or business:
                return True
    return False


def canonical_news_url(url):
    try:
        parsed = urlsplit(url)
        if parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username or parsed.password:
            return None
        query = sorted((key, value) for key, value in parse_qsl(parsed.query) if not key.casefold().startswith('utm_') and key not in {'fbclid', 'gclid'})
        return urlunsplit((parsed.scheme.lower(), parsed.netloc.lower(), parsed.path.rstrip('/') or '/', urlencode(query), ''))
    except (ValueError, TypeError):
        return None


def filter_news(articles, ticker, *, days=7, limit=30, company_name='', now=None):
    if not 1 <= days <= 30 or not 1 <= limit <= 100:
        raise ValueError('Invalid news bounds')
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        raise ValueError('News time must be timezone aware')
    candidates = []
    for article in articles:
        try:
            title = (article.get('title') or '').strip()
            publisher = (article.get('site') or '').strip()
            published = datetime.fromisoformat(article['publishedDate'].replace('Z', '+00:00'))
            url = canonical_news_url(article.get('url'))
            if published.tzinfo is None or not now - timedelta(days=days) <= published <= now or not url or not title or not publisher:
                continue
            if not is_relevant_to_ticker(article, ticker, company_name):
                continue
            candidates.append({**article, 'title': title[:500], 'url': url, 'site': publisher[:200],
                               'publishedDate': published.astimezone(timezone.utc).isoformat(), 'relevance': 'entity_rule_match',
                               'content_type': 'reported_news'})
        except (KeyError, ValueError, TypeError, AttributeError):
            continue
    candidates.sort(key=lambda article: article['publishedDate'], reverse=True)
    out, urls, headlines = [], set(), []
    for article in candidates:
        headline = ' '.join(re.findall(r'\w+', article['title'].casefold()))
        if article['url'] in urls or any(SequenceMatcher(None, headline, old).ratio() >= 0.92 for old in headlines):
            continue
        urls.add(article['url']); headlines.append(headline); out.append(article)
        if len(out) == limit:
            break
    return out


def get_stock_news(ticker: str, days: int = 7, limit: int = 30, as_of=None) -> List[Dict[str, Any]]:
    """
    Fetch stock news using NewsAPI with relevance filtering.
    
    Get your free API key from: https://newsapi.org/register
    Free tier: 100 requests/day, 1 request/second
    """
    # Get API key from environment variable
    NEWS_API_KEY = os.getenv("NEWS_API_KEY")
    
    if not NEWS_API_KEY:
        raise ValueError('NEWS_API_KEY not set')
    
    to_dt = as_of or date.today()
    if not isinstance(to_dt, date) or to_dt > date.today():
        raise ValueError('Invalid news as-of date')
    from_dt = to_dt - timedelta(days=days)
    
    # Map common tickers to company names for better filtering
    company_map = {
        "MSFT": "Microsoft",
        "AAPL": "Apple",
        "GOOGL": "Google",
        "GOOG": "Alphabet",
        "AMZN": "Amazon",
        "TSLA": "Tesla",
        "NVDA": "Nvidia",
        "META": "Meta",
        "NFLX": "Netflix",
        # Add more as needed
    }
    
    company_name = company_map.get(ticker.upper(), "")
    
    # Construct search query
    # Using quotes and OR operators for better precision
    if company_name:
        search_query = f'("{company_name}" OR ${ticker.upper()} OR ({ticker.upper()}))'
    else:
        search_query = f'(${ticker.upper()} OR ({ticker.upper()}))'
    
    url = "https://newsapi.org/v2/everything"
    params = {
        "q": search_query,
        "from": from_dt.isoformat(),
        "to": to_dt.isoformat(),
        "language": "en",
        "sortBy": "publishedAt",
        "pageSize": 100,  # Get more to filter from
        "apiKey": NEWS_API_KEY,
    }
    
    try:
        response = get(url, params=params, timeout=10)
        response.raise_for_status()
        data = response.json()
        
        if data.get("status") != "ok":
            raise ValueError('News provider returned an error')
        
        articles = data.get("articles", [])
        
        # Filter and normalize articles
        out: List[Dict[str, Any]] = []
        for article in articles:
            normalized_article = {
                "ticker": ticker.upper(),
                "publishedDate": article.get("publishedAt"),
                "title": article.get("title"),
                "text": article.get("description"),
                "site": article.get("source", {}).get("name"),
                "url": article.get("url"),
                "image": article.get("urlToImage"),
                "symbol": ticker.upper(),
            }
            
            out.append(normalized_article)
            
        
        cutoff = min(datetime.now(timezone.utc), datetime.combine(to_dt, time.max, timezone.utc))
        return filter_news(out, ticker, days=days, limit=limit, now=cutoff)
    
    except requests.exceptions.RequestException as e:
        raise RuntimeError('News provider unavailable') from None


# Alternative: Use Finnhub (also free, no credit card required)
def get_stock_news_finnhub(ticker: str, days: int = 7, limit: int = 30) -> List[Dict[str, Any]]:
    """
    Fetch stock news using Finnhub API.
    
    Get your free API key from: https://finnhub.io/register
    Free tier: 60 API calls/minute
    """
    FINNHUB_API_KEY = os.getenv("FINNHUB_API_KEY")
    
    if not FINNHUB_API_KEY:
        print("Warning: FINNHUB_API_KEY not set")
        return []
    
    to_dt = date.today()
    from_dt = to_dt - timedelta(days=days)
    
    url = "https://finnhub.io/api/v1/company-news"
    params = {
        "symbol": ticker.upper(),
        "from": from_dt.isoformat(),
        "to": to_dt.isoformat(),
        "token": FINNHUB_API_KEY,
    }
    
    try:
        response = get(url, params=params, timeout=10)
        response.raise_for_status()
        data = response.json()
        
        if not isinstance(data, list):
            return []
        
        out: List[Dict[str, Any]] = []
        for article in data[:100]:
            # Convert Unix timestamp to ISO format
            pub_date = None
            if article.get("datetime"):
                from datetime import datetime
                pub_date = datetime.fromtimestamp(article["datetime"], tz=timezone.utc).isoformat()
            
            out.append({
                "ticker": ticker.upper(),
                "publishedDate": pub_date,
                "title": article.get("headline"),
                "text": article.get("summary"),
                "site": article.get("source"),
                "url": article.get("url"),
                "image": article.get("image"),
                "symbol": ticker.upper(),
            })
        
        return filter_news(out, ticker, days=days, limit=limit)
    
    except requests.exceptions.RequestException as e:
        raise RuntimeError('News provider unavailable') from None


# Fallback: Combine multiple sources
def get_stock_news_combined(ticker: str, days: int = 7, limit: int = 30) -> List[Dict[str, Any]]:
    """
    Try multiple news sources and combine results.
    """
    all_articles = []
    
    # Try Finnhub first (more reliable for stock-specific news)
    finnhub_articles = get_stock_news_finnhub(ticker, days, limit)
    all_articles.extend(finnhub_articles)
    
    # If we don't have enough, try NewsAPI
    if len(all_articles) < limit:
        remaining = limit - len(all_articles)
        newsapi_articles = get_stock_news(ticker, days, remaining)
        all_articles.extend(newsapi_articles)
    
    # Remove duplicates based on URL
    seen_urls = set()
    unique_articles = []
    for article in all_articles:
        url = article.get("url")
        if url and url not in seen_urls:
            seen_urls.add(url)
            unique_articles.append(article)
    
    # Sort by date
    unique_articles.sort(key=lambda x: x.get("publishedDate") or "", reverse=True)
    
    return filter_news(unique_articles, ticker, days=days, limit=limit)
