"""A person as the app shows them - Flask's ``user_management/services/profile.py``.

Minty's own team are hidden from customers (owner, 2026-12-21; ``minty_shared.staff``): a name on a
record goes through ``shown_name`` / ``shown_first_name`` with the viewer - the request's own user
row, or None for a page nobody signs in to (the share link) - and a customer reads "Minty Support",
never the person's name or email. The team read the real name. Nothing stored changes. The one
exception (owner, 2026-12-22): the entity's subscriber is shown to that entity like anyone else -
pass ``subscriber=entity_subscriber(entity_id)``, read once per request."""

from __future__ import annotations

from minty_db.models import Entity
from minty_shared.staff import ADDRESS_FIELDS, SUPPORT_LABEL, hides


def _normalized(value: str | None) -> str:
    return (value or "").strip()


#: Who a publish with no person reads as: the old site's publishes, whose person the cutover blanks
#: (it held the Xero token's owner, not who published; the user, 2026-12-16).
OLD_SITE_PUBLISHER = "Minty"


def display_name(user) -> str:
    """"First Last", or the email when the account carries no name."""
    name = f"{_normalized(user.first_name)} {_normalized(user.last_name)}".strip()
    return name or _normalized(user.email) or _normalized(user.username)


#: The user columns a name on a record is read from: the name, and the addresses that say whether
#: the person is one of Minty's team (load them in the same query: ``.only(*NAME_FIELDS)``).
NAME_FIELDS = ("id", "first_name", "last_name", *ADDRESS_FIELDS)


def entity_subscriber(entity_id):
    """The entity's subscriber id (``entities.subscriber_user_id``; None without one): the one team
    member never hidden from that entity (``minty_shared.staff.hides``)."""
    return Entity.objects.filter(id=entity_id).values_list("subscriber_user_id", flat=True).first()


def shown_name(viewer, user, *, subscriber=None) -> str:
    """``display_name`` as ``viewer`` may see it: "Minty Support" for one of the team seen by a
    customer (``viewer`` None = a customer), unless they are the entity's ``subscriber``."""
    return SUPPORT_LABEL if hides(viewer, user, subscriber=subscriber) else display_name(user)


def shown_first_name(viewer, user, *, subscriber=None) -> str | None:
    """The first name as ``viewer`` may see it (None when the row has none); "Minty Support" for
    one of the team seen by a customer, unless they are the entity's ``subscriber``."""
    if hides(viewer, user, subscriber=subscriber):
        return SUPPORT_LABEL
    return _normalized(user.first_name) or None


def initials(user) -> str:
    """The avatar's letters - the first of each name, upper-cased; "?" with neither."""
    letters = (_normalized(user.first_name)[:1] + _normalized(user.last_name)[:1]).upper()
    return letters or "?"


def person_payload(user) -> dict:
    return {
        "id": str(user.id),
        "first_name": _normalized(user.first_name),
        "last_name": _normalized(user.last_name),
        "name": display_name(user),
        "initials": initials(user),
        "email": _normalized(user.email),
    }
