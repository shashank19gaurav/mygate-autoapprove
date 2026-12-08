"""Auto-approve policy — decide whether a pending MyGate entry may be
auto-approved, based on a provider allowlist.

WHY THIS EXISTS
---------------
The bridge's approve engine (`_process_trigger` -> `_approve`) is provider-blind:
historically it approved EVERY fresh pending entry. The user's requirement is
narrower and safety-critical:

  "Auto-approve pre-approve / approve entries ONLY for my known delivery
   partners (Swiggy, Zepto, Urban Company, ...). NOT for arbitrary visitors or
   other providers."

So this module is the single gate that the approve loop must consult per entry.
Unknown visitors, un-listed providers, and unclassifiable entries fall through
to NOTIFY-ONLY (never auto-approved).

The allowlist lives in `data/autoapprove.json` (runtime-editable, no redeploy):

    {"mode": "permissive"|"strict", "enabled": true,
     "partners": ["swiggy", "zepto", "urban company", ...]}

- enabled=false           -> auto-approve disabled entirely (notify-only).
- partner in allowlist    -> auto-approve OK.
- provider present but not in allowlist (e.g. Amazon) -> DENY (notify-only).
- provider absent / unknown visitor -> DENY (notify-only). `mode` does NOT widen
  this; "permissive" only affects how loosely we name-match, never whether an
  unknown entry is approved.

Matching is normalization-tolerant: case-folded, punctuation/space-stripped, and
aware that "Swiggy Instamart"/"Instamart" == swiggy-family, and Urban Company's
many spellings (urbanclap/urban clap/urbancompany) collapse to one.
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any

from bridge import mygate_api as mg

# Canonical families: any alias on the left maps to the family key on the right.
# Lets the allowlist contain just "swiggy" and still match an "Instamart" push.
_FAMILY_ALIASES: dict[str, str] = {
    "swiggy": "swiggy", "instamart": "swiggy", "swiggyinstamart": "swiggy",
    "swiggygenie": "swiggy", "bistro": "swiggy",
    "urbancompany": "urbancompany", "urbanclap": "urbancompany",
    "zepto": "zepto",
    "blinkit": "blinkit", "grofers": "blinkit",
    "zomato": "zomato", "hyperpure": "zomato",
    "bigbasket": "bigbasket", "bbnow": "bigbasket", "bigbasketnow": "bigbasket",
    "amazon": "amazon", "amazonnow": "amazon", "amazonfresh": "amazon",
    "flipkart": "flipkart", "flipkartminutes": "flipkart",
    "dunzo": "dunzo",
    "licious": "licious", "lenskart": "lenskart", "dominos": "dominos",
    "dominospizza": "dominos", "firstclub": "firstclub", "ozi": "ozi",
}


def _norm(s: str | None) -> str:
    """Lowercase, strip everything but a-z0-9 -> stable match key."""
    if not s:
        return ""
    return re.sub(r"[^a-z0-9]", "", s.lower())


def _family(name: str | None) -> str:
    """Map a raw provider name to its canonical family, else its normalized form."""
    n = _norm(name)
    if not n:
        return ""
    if n in _FAMILY_ALIASES:
        return _FAMILY_ALIASES[n]
    # substring fallback: "swiggyinstamartorders" -> swiggy
    for alias, fam in _FAMILY_ALIASES.items():
        if alias in n:
            return fam
    return n


class Policy:
    """Loads + caches the allowlist; re-reads the file when it changes on disk."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._mtime: float = -1.0
        self._enabled: bool = False
        self._mode: str = "permissive"
        self._families: set[str] = set()
        self._raw_partners: list[str] = []
        self.reload(force=True)

    def reload(self, *, force: bool = False) -> None:
        try:
            st = self.path.stat()
        except FileNotFoundError:
            # Fail CLOSED on a deleted policy file, including at runtime. A
            # cached allowlist must not keep approving after the operator
            # removes the config that authorized it.
            self._enabled = False
            self._families = set()
            self._raw_partners = []
            self._mtime = -1.0
            return
        if not force and st.st_mtime == self._mtime:
            return
        self._mtime = st.st_mtime
        try:
            cfg = json.loads(self.path.read_text())
        except Exception:
            # Fail CLOSED: a corrupt policy file must not approve anything.
            self._enabled = False
            self._families = set()
            self._raw_partners = []
            self._mtime = -1.0
            return
        self._enabled = bool(cfg.get("enabled", False))
        self._mode = str(cfg.get("mode", "permissive"))
        self._raw_partners = list(cfg.get("partners", []))
        self._families = {_family(p) for p in self._raw_partners if _norm(p)}

    def provider_of(self, entry: "mg.PendingEntry") -> str | None:
        """Best-effort provider name for the entry (reuses mygate_api logic)."""
        return mg.entry_provider(entry.raw)

    def decide(self, entry: "mg.PendingEntry") -> tuple[bool, str, dict[str, Any]]:
        """Return (approve_ok, reason, ctx).

        approve_ok=True  -> entry may be auto-approved.
        approve_ok=False -> notify-only; `reason` explains why.
        ctx carries provider/family/kind for the audit trail.
        """
        self.reload()  # cheap stat()-guarded hot-reload
        provider = self.provider_of(entry)
        fam = _family(provider)
        kind = entry.kind
        ctx = {"provider": provider, "family": fam, "kind": kind,
               "allow_families": sorted(self._families)}
        if not self._enabled:
            return False, "policy_disabled", ctx
        if not provider:
            return False, "no_provider", ctx          # unknown visitor -> notify only
        if fam in self._families:
            return True, "partner_allowlisted", ctx
        return False, "provider_not_allowlisted", ctx  # e.g. Amazon when not listed


_POLICY_SINGLETON: Policy | None = None


def get_policy(path: Path) -> Policy:
    global _POLICY_SINGLETON
    if _POLICY_SINGLETON is None or _POLICY_SINGLETON.path != path:
        _POLICY_SINGLETON = Policy(path)
    return _POLICY_SINGLETON
