"""Live enrichment: DNS/MX and website checks

A placeholder for now, so one lead can travel the whole pipeline. It says
plainly that nothing was checked, so routing can never auto-qualify a lead
on its output. The real lookups replace it in the next step.
"""

import httpx

from app.schemas import EnrichmentResult, ExtractedLead


async def enrich(lead: ExtractedLead, client: httpx.AsyncClient) -> EnrichmentResult:
    return EnrichmentResult(enrichment_errors=["enrichment not implemented yet"])