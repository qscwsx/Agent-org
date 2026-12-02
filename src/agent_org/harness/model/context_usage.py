'''依据最后一次请求用量和模型配置计算上下文占用。'''
import os
from datetime import datetime, timezone

from ..configuration import CONTEXT_NEAR_LIMIT_RATIO
from agent_org.harness.model_providers.builtin_catalog import builtin_models

# 与设置页共用目录，未知模型仍保持未知。
LIMITS = {row.id: (row.context_window, row.metadata.get('source'), 'official_api_docs')
          for provider in ('deepseek', 'zhipu') for row in builtin_models(provider)}


class ContextWindowFull(RuntimeError):
    pass


def usage_snapshot(model, usage, *, context_window=None):
    raw = usage.model_dump() if hasattr(usage, 'model_dump') else usage
    if not isinstance(raw, dict):
        return None
    prompt, completion = raw.get('prompt_tokens'), raw.get('completion_tokens')
    if any(type(n) is not int or n < 0 for n in (prompt, completion)):
        return None
    limit, source, basis = LIMITS.get(model.lower(), (None, None, 'unknown'))
    if context_window is not None:
        limit, source, basis = context_window, None, 'provider_config'
    override = os.getenv('PA_CONTEXT_WINDOW')
    if override:
        limit = int(override)
        if limit <= 0:
            raise ValueError('PA_CONTEXT_WINDOW must be positive')
        source, basis = None, 'operator_config'
    total = prompt + completion
    return {'model': model, 'prompt_tokens': prompt, 'completion_tokens': completion,
            'total_tokens': total, 'context_window': limit, 'limit_source': source,
            'limit_basis': basis, 'ratio': total / limit if limit else None,
            'status': 'full' if limit and total >= limit else 'near_limit' if limit and total >= limit * CONTEXT_NEAR_LIMIT_RATIO else 'ok' if limit else 'unknown',
            'measurement': 'last_request', 'updated_at': datetime.now(timezone.utc).isoformat()}
