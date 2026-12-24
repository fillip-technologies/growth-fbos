"""
The shared HTTP clients of the providers, and how a company's own keys are put on them.

The clients hold no key. A key is read for each request from the caller's company (services/prospect_keys.py),
put on a new, throwaway ApolloClient or connector, and dropped with it: nothing here remembers a key, so a
changed or removed key takes effect at once and no company's key can reach another.
"""

from dataclasses import dataclass
import uuid

import httpx

from config import settings
from services import prospect_keys
from services.apollo_client import ApolloClient
from services.company_sources import (
    COLORADO,
    COMPANIES_HOUSE,
    OPENCORPORATES,
    ColoradoConnector,
    CompaniesHouseConnector,
    CompanyConnectors,
    OpenCorporatesConnector,
)


@dataclass
class ProviderHttp:
    apollo: httpx.AsyncClient
    opencorporates: httpx.AsyncClient
    companies_house: httpx.AsyncClient
    colorado: httpx.AsyncClient
    newreg: httpx.AsyncClient

    def apollo_client(self, key: str) -> ApolloClient:
        return ApolloClient(self.apollo, key)

    def companies_house_connector(self, key: str) -> CompaniesHouseConnector:
        return CompaniesHouseConnector(self.companies_house, key)

    def connectors(self, keys: dict[str, str]) -> CompanyConnectors:
        """Connectors carrying the company's own keys (a missing key makes that connector not configured)."""
        return CompanyConnectors({
            OPENCORPORATES: OpenCorporatesConnector(self.opencorporates, keys.get(prospect_keys.OPENCORPORATES, "")),
            COMPANIES_HOUSE: CompaniesHouseConnector(self.companies_house, keys.get(prospect_keys.COMPANIES_HOUSE, "")),
            COLORADO: ColoradoConnector(self.colorado, settings.colorado_app_token),
        })


async def connectors_for(session_factory, provider_http: ProviderHttp, org_id: uuid.UUID) -> CompanyConnectors:
    """The company's connectors, from its keys as they are now; the session is closed before any provider is asked."""
    async with session_factory() as session:
        keys = await prospect_keys.get_keys(session, org_id)
    return provider_http.connectors(keys)
