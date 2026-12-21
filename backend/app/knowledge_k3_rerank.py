"""Compatibility adapter for existing explicit K3 configurations."""
from .generation_policy import ARK_KIMI_MODELS
from .knowledge_llm_rerank import ListwiseReranker, PROMPT, VERSION


class K3Reranker(ListwiseReranker):
    def __init__(self, settings, provider=None):
        if settings.knowledge_rerank_model not in ARK_KIMI_MODELS:
            raise ValueError("K3 reranking requires an explicit Ark Kimi model")
        super().__init__(settings, provider)
