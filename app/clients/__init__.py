"""The only place outbound HTTP exists. Each client owns its rate limiter, retries, and credit accounting."""

from app.clients.europe_pmc import EuropePmcClient, EuropePmcPublication
from app.clients.openaire import OpenAireClient, OpenAirePublication
from app.clients.pubmed import PubMedArticle, PubMedClient
from app.clients.semantic_scholar import SemanticScholarClient, SemanticScholarPaper

__all__ = [
    "EuropePmcClient",
    "EuropePmcPublication",
    "PubMedClient",
    "PubMedArticle",
    "SemanticScholarClient",
    "SemanticScholarPaper",
    "OpenAireClient",
    "OpenAirePublication",
]
