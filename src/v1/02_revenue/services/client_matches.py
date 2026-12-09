"""
Customers that may be the same business as one about to be created (a lead being converted):
the same GSTIN, PAN or contact email, or a name that is the same once the legal suffixes
("Pvt Ltd", "LLP") are dropped. Suggestions only; nothing is refused for them.
"""

import re
import uuid
from typing import Optional

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from models.client import Client, ClientContact
from schemas.client import ClientMatch

LEGAL_WORDS = {"pvt", "private", "ltd", "limited", "llp", "inc", "co", "company", "corp", "corporation", "the", "and"}
MAX_MATCHES = 10
# Names shorter than this once cleaned ("AB") match too much to suggest anything.
MIN_NAME_LENGTH = 3


def name_key(name: str) -> str:
    words = re.findall(r"[a-z0-9]+", name.lower())
    return " ".join(w for w in words if w not in LEGAL_WORDS)


async def find_matches(
    session: AsyncSession,
    org_id: uuid.UUID,
    gstin: Optional[str] = None,
    pan: Optional[str] = None,
    email: Optional[str] = None,
    name: Optional[str] = None,
) -> list[ClientMatch]:
    reasons: dict[uuid.UUID, list[str]] = {}
    clients: dict[uuid.UUID, Client] = {}

    def found(client: Client, reason: str) -> None:
        clients[client.id] = client
        if reason not in reasons.setdefault(client.id, []):
            reasons[client.id].append(reason)

    in_org = select(Client).where(Client.organization_id == org_id)
    gstin, pan, email = (gstin or "").strip().upper(), (pan or "").strip().upper(), (email or "").strip().lower()
    if gstin:
        for client in (await session.execute(in_org.where(func.upper(Client.gstin) == gstin))).scalars():
            found(client, "gstin")
    # A GSTIN carries the PAN in characters 3-12.
    pans = {p for p in (pan, gstin[2:12] if len(gstin) == 15 else "") if p}
    if pans:
        for client in (await session.execute(in_org.where(func.upper(Client.pan).in_(pans)))).scalars():
            found(client, "pan")
    if email:
        rows = await session.execute(
            in_org.join(ClientContact, ClientContact.client_id == Client.id).where(func.lower(ClientContact.email) == email)
        )
        for client in rows.scalars():
            found(client, "email")
    key = name_key(name or "")
    if len(key) >= MIN_NAME_LENGTH:
        words = key.split()
        rows = await session.execute(in_org.where(or_(*(func.lower(Client.name).contains(w) for w in words[:3]))))
        for client in rows.scalars():
            other = name_key(client.name)
            if other and (other == key or (len(other) >= MIN_NAME_LENGTH and (other in key or key in other))):
                found(client, "name")

    # Strongest evidence first: a tax id beats an email beats a name.
    strength = {"gstin": 0, "pan": 1, "email": 2, "name": 3}
    ordered = sorted(clients.values(), key=lambda c: (min(strength[r] for r in reasons[c.id]), c.name.lower()))
    return [
        ClientMatch(id=c.id, code=c.code, name=c.name, status=c.status, gstin=c.gstin, reasons=reasons[c.id])
        for c in ordered[:MAX_MATCHES]
    ]


class ClientMatcher:
    """In-memory batch duplicate matcher reusing exact ClientMatch rules for CSV imports."""

    def __init__(self, clients: list[Client], contact_emails: list[tuple[uuid.UUID, str]]) -> None:
        self.by_id: dict[uuid.UUID, Client] = {c.id: c for c in clients}
        self.by_gstin: dict[str, list[Client]] = {}
        self.by_pan: dict[str, list[Client]] = {}
        self.by_name_key: list[tuple[Client, str]] = []
        for c in clients:
            if c.gstin:
                self.by_gstin.setdefault(c.gstin.strip().upper(), []).append(c)
            if c.pan:
                self.by_pan.setdefault(c.pan.strip().upper(), []).append(c)
            key = name_key(c.name)
            if len(key) >= MIN_NAME_LENGTH:
                self.by_name_key.append((c, key))
        self.by_email: dict[str, list[Client]] = {}
        for cid, email in contact_emails:
            c = self.by_id.get(cid)
            if c and email:
                self.by_email.setdefault(email.strip().lower(), []).append(c)

    @classmethod
    async def load(cls, session: AsyncSession, org_id: uuid.UUID) -> "ClientMatcher":
        clients = list((await session.execute(select(Client).where(Client.organization_id == org_id))).scalars())
        if not clients:
            return cls([], [])
        contacts = list(
            (
                await session.execute(
                    select(ClientContact.client_id, ClientContact.email)
                    .join(Client, Client.id == ClientContact.client_id)
                    .where(Client.organization_id == org_id, ClientContact.email.is_not(None))
                )
            ).all()
        )
        return cls(clients, [(cid, em) for cid, em in contacts if em])

    def match(
        self,
        *,
        gstin: Optional[str] = None,
        pan: Optional[str] = None,
        email: Optional[str] = None,
        name: Optional[str] = None,
    ) -> list[ClientMatch]:
        if not self.by_id:
            return []
        reasons: dict[uuid.UUID, list[str]] = {}
        matched: dict[uuid.UUID, Client] = {}

        def found(client: Client, reason: str) -> None:
            matched[client.id] = client
            if reason not in reasons.setdefault(client.id, []):
                reasons[client.id].append(reason)

        g = (gstin or "").strip().upper()
        p = (pan or "").strip().upper()
        e = (email or "").strip().lower()
        if g:
            for c in self.by_gstin.get(g, ()):
                found(c, "gstin")
        for candidate_pan in {x for x in (p, g[2:12] if len(g) == 15 else "") if x}:
            for c in self.by_pan.get(candidate_pan, ()):
                found(c, "pan")
        if e:
            for c in self.by_email.get(e, ()):
                found(c, "email")
        k = name_key(name or "")
        if len(k) >= MIN_NAME_LENGTH:
            for c, other in self.by_name_key:
                if other == k or (k in other or other in k):
                    found(c, "name")

        if not matched:
            return []
        strength = {"gstin": 0, "pan": 1, "email": 2, "name": 3}
        ordered = sorted(matched.values(), key=lambda c: (min(strength[r] for r in reasons[c.id]), c.name.lower()))
        return [
            ClientMatch(id=c.id, code=c.code, name=c.name, status=c.status, gstin=c.gstin, reasons=reasons[c.id])
            for c in ordered[:MAX_MATCHES]
        ]
