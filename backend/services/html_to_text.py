# backend/services/html_to_text.py
from __future__ import annotations

import re
from bs4 import BeautifulSoup

WHITESPACE_RE = re.compile(r"[ \t]+")
NEWLINES_RE = re.compile(r"\n{3,}")

def html_to_clean_text(html: str) -> str:
    """
    Convert SEC filing HTML to clean plain text.

    Notes:
    - Removes scripts/styles
    - Drops inline XBRL hidden blocks automatically (most are display:none)
    - Produces readable text with normalized whitespace
    """
    # Standard-library parser keeps the core install dependency-light and tolerates
    # malformed issuer markup. Visible table cells are emitted as aligned rows.
    soup = BeautifulSoup(html, "html.parser")

    # Remove junk nodes
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()

    # Remove elements that are explicitly hidden (common in Inline XBRL)
    for tag in list(soup.find_all(True)):
        if tag.attrs is None:
            continue
        style = re.sub(r'\s+', '', str(tag.get('style', '')).lower())
        if tag.name.lower() == 'ix:hidden' or tag.has_attr('hidden') or 'display:none' in style or 'visibility:hidden' in style:
            tag.decompose()

    for number, table in enumerate(list(soup.find_all('table')), 1):
        if table.parent is None:
            continue
        context = table.find_previous(['p', 'h1', 'h2', 'h3', 'h4'])
        context_text = context.get_text(' ', strip=True)[:240] if context else ''
        rows = []
        if context_text:
            rows.append('Table context: ' + context_text)
        if table.caption:
            rows.append('Caption: ' + table.caption.get_text(' ', strip=True))
        row_number = 0
        for row in table.find_all('tr'):
            if row.find_parent('table') is not table:
                continue
            cells = []
            for cell in row.find_all(['th', 'td'], recursive=False):
                text = re.sub(r'\s+', ' ', cell.get_text(' ', strip=True))
                spans = ', '.join(f'{key}={cell[key]}' for key in ('rowspan', 'colspan') if cell.get(key) not in (None, '1', 1))
                cells.append(text + (f' [{spans}]' if spans else ''))
            if cells:
                header = bool(row.find('th')) or row_number == 0 and any(re.search(r'\b(?:19|20)\d{2}\b', cell) for cell in cells)
                rows.append(('Table header: ' if header else '') + ' | '.join(cells))
                row_number += 1
        table.replace_with(soup.new_string(f'\n[TABLE {number}]\n' + '\n'.join(rows) + f'\n[/TABLE {number}]\n'))

    # Get text with line breaks
    text = soup.get_text("\n")

    # Normalize whitespace
    lines = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        line = WHITESPACE_RE.sub(" ", line)
        lines.append(line)

    cleaned = "\n".join(lines)
    cleaned = NEWLINES_RE.sub("\n\n", cleaned)
    return cleaned.strip()
