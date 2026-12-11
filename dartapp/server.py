"""Compatibility facade for imports from the former monolithic server module."""

from .application import app, run
from .controllers import (
    accounts as _accounts,
    matches as _matches,
    pages as _pages,
    tournaments as _tournaments,
)
from .models import database as _database, tournament as _tournament
from .views import assets as _assets, page as _page

_MODULES = (_database, _tournament, _assets, _page, _accounts, _pages, _tournaments, _matches)

def __getattr__(name):
    for module in _MODULES:
        if hasattr(module, name):
            return getattr(module, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

def __dir__():
    return sorted(set(globals()).union(*(set(dir(module)) for module in _MODULES)))
