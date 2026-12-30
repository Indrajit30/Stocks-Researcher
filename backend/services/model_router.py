"""Capability-checked roles. No automatic upgrades based on model confidence."""
import json
import os
from pathlib import Path

from backend.services.config import ROOT, pricing_table, settings


def capabilities():
    path = Path(os.getenv('MODEL_CAPABILITIES_FILE', str(ROOT / 'backend/model_capabilities.json')))
    return json.loads(path.read_text())


def select_model(task, *, escalation_reason=None, evidence_improved=False):
    role = 'FAST' if task in ('plan', 'judge', 'extract') else 'BALANCED'
    if (escalation_reason in ('schema_failure', 'verification_failure', 'contradiction')
            and evidence_improved and settings.model_strong):
        role = 'STRONG'
    model = {'FAST': settings.model_fast, 'BALANCED': settings.model_balanced, 'STRONG': settings.model_strong}[role]
    profile = capabilities()['models'].get(model)
    if not profile or not profile.get('structured_outputs') or model not in pricing_table()['models']:
        raise ValueError('Configure verified model capabilities and pricing before research calls')
    if profile['token_parameter'] not in ('max_tokens', 'max_completion_tokens'):
        raise ValueError('Unsupported model token parameter')
    return role, model, profile
