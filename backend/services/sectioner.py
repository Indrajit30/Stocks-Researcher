# backend/services/sectioner.py
from __future__ import annotations
import re
from typing import Dict, List, Tuple

# Flexible patterns for SEC filings
SECTION_PATTERNS: List[Tuple[str, re.Pattern]] = [
    ("item_1", re.compile(r"^\s*item\s+1[\.\:]\s*", re.IGNORECASE)),
    ("item_1a", re.compile(r"^\s*item\s+1a[\.\:]\s*", re.IGNORECASE)),
    ("item_2", re.compile(r"^\s*item\s+2[\.\:]\s*", re.IGNORECASE)),
    ("item_3", re.compile(r"^\s*item\s+3[\.\:]\s*", re.IGNORECASE)),
    ("item_4", re.compile(r"^\s*item\s+4[\.\:]\s*", re.IGNORECASE)),
    ("risk_factors", re.compile(r"^\s*risk\s+factors\s*$", re.IGNORECASE)),
    ("mda", re.compile(r"^\s*management[’']s\s+discussion\s+and\s+analysis", re.IGNORECASE)),
]

def split_into_sections(text: str) -> Dict[str, str]:
    """
    Best-effort sectioning by scanning lines and starting a new section
    when a heading-like line matches a known pattern.
    """
    lines = text.splitlines()
    section_order: List[str] = ["preamble"]
    buckets: Dict[str, List[str]] = {"preamble": []}

    current = "preamble"
    part = ''
    for line in lines:
        # treat "short" lines as possible headings
        is_heading_candidate = len(line) <= 120

        if is_heading_candidate:
            part_match = re.match(r'^part\s+(i{1,3}|iv)\b', line.strip(), re.IGNORECASE)
            if part_match:
                part = 'part_' + part_match.group(1).lower()
            item_match = re.match(r'^item\s+(\d+[a-z]?)(?:[.:\s]|$)', line.strip(), re.IGNORECASE)
            if item_match:
                number = item_match.group(1).lower()
                if 'risk factors' in line.lower() or number == '1a':
                    current = 'risk_factors'
                elif 'management' in line.lower() and 'discussion' in line.lower():
                    current = 'mda'
                else:
                    current = (part + '_' if part else '') + 'item_' + number
                if current not in buckets:
                    buckets[current] = []
                    section_order.append(current)
                buckets[current].append(line)
                continue
            for name, pat in SECTION_PATTERNS:
                if pat.search(line):
                    current = name
                    if current not in buckets:
                        buckets[current] = []
                        section_order.append(current)
                    # keep the heading line
                    buckets[current].append(line)
                    break
            else:
                buckets[current].append(line)
        else:
            buckets[current].append(line)

    return {k: "\n".join(buckets[k]).strip() for k in section_order if buckets.get(k)}
