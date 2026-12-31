#!/usr/bin/env python3
"""Import an explicitly licensed, small public FinanceBench evaluation subset.

Reads a user-supplied/public local JSONL, never downloads source PDFs or sends data
to an evaluator. This dataset's noncommercial restriction applies independently
of the application's code license. Not loaded by default CI/product paths.
"""
import argparse
import hashlib
import json
from pathlib import Path

IDS = ('financebench_id_03029', 'financebench_id_04672', 'financebench_id_00499')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('input', type=Path)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--ids', nargs='+', default=list(IDS))
    parser.add_argument('--acknowledge-noncommercial', action='store_true')
    args = parser.parse_args()
    if not args.acknowledge_noncommercial:
        parser.error('Review CC BY-NC 4.0 and explicitly acknowledge noncommercial use before importing.')
    source = args.input.read_bytes()
    rows = {row['financebench_id']: row for row in (json.loads(line) for line in source.splitlines())}
    selected = []
    for identifier in args.ids:
        row = rows[identifier]
        selected.append({key: row[key] for key in ('financebench_id', 'company', 'doc_name', 'question', 'answer', 'evidence')})
    result = {'version': 'financebench-public-local-subset-v1', 'license': 'CC-BY-NC-4.0',
        'license_url': 'https://creativecommons.org/licenses/by-nc/4.0/',
        'source': 'https://github.com/patronus-ai/financebench',
        'license_declaration': 'https://huggingface.co/datasets/PatronusAI/financebench/blob/main/README.md',
        'attribution': 'FinanceBench: A New Benchmark for Financial Question Answering. Islam et al. (2023), arXiv:2311.11944.',
        'source_sha256': hashlib.sha256(source).hexdigest(),
        'modifications': 'Selected records/fields only; original questions, answers and evidence retained. No source PDFs redistributed.',
        'split': 'held_out_external_no_tuning', 'cases': selected}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2) + '\n')
    print(json.dumps({'cases': len(selected), 'source_sha256': result['source_sha256'], 'license': result['license']}))


if __name__ == '__main__': main()
