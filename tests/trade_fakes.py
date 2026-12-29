"""Shared fixtures for deck-trade tests: an in-repo Redis stand-in with WATCH/MULTI
semantics, a small legal card catalog, and deck/instance builders."""
import copy
import json

from redis.exceptions import WatchError

import src.server.domain.decks.registry as registry
import src.server.domain.draft.deck_validator as dv
import src.server.domain.inventory.instances as instances
from src.server.domain.draft.deck_validator import CardCatalog, CardInfo


READS = {"get", "mget", "smembers", "sinter", "keys", "scan_iter", "exists"}


class FakePipe:
    """Mirrors redis-py: reads run immediately (as after WATCH), writes queue
    until execute(). execute() raises WatchError if a watched key changed."""

    def __init__(self, r):
        self.r = r
        self.ops = []
        self.watched = {}

    def watch(self, *keys):
        for k in keys:
            self.watched.setdefault(k, self.r.versions.get(k, 0))
        if self.r.on_watch:
            hook, self.r.on_watch = self.r.on_watch, None
            hook(self.r)

    def __getattr__(self, name):
        target = getattr(self.r, name)
        if name in READS:
            return target

        def queued(*a, **kw):
            self.ops.append((name, a, kw))
            return self
        return queued

    def multi(self):
        return self

    def execute(self):
        if self.r.on_execute:
            hook, self.r.on_execute = self.r.on_execute, None
            hook(self.r)
        for k, v in self.watched.items():
            if self.r.versions.get(k, 0) != v:
                self.reset()
                raise WatchError(f"watched key changed: {k}")
        self.r.executions += 1
        out = [getattr(self.r, n)(*a, **kw) for n, a, kw in self.ops]
        self.reset()
        return out

    def reset(self):
        self.ops, self.watched = [], {}


class FakeRedis:
    def __init__(self):
        self.store, self.sets, self.versions = {}, {}, {}
        self.executions = 0
        self.on_watch = None
        self.on_execute = None

    def _bump(self, k):
        self.versions[k] = self.versions.get(k, 0) + 1

    def get(self, k):
        return self.store.get(k)

    def mget(self, keys):
        return [self.store.get(k) for k in keys]

    def set(self, k, v):
        self.store[k] = v
        self._bump(k)
        return True

    def sadd(self, k, m):
        self.sets.setdefault(k, set()).add(m)
        self._bump(k)

    def srem(self, k, m):
        self.sets.get(k, set()).discard(m)
        self._bump(k)

    def smembers(self, k):
        return set(self.sets.get(k, set()))

    def sinter(self, *ks):
        sets = [self.sets.get(k, set()) for k in ks]
        out = set(sets[0]) if sets else set()
        for x in sets[1:]:
            out &= x
        return out

    def keys(self, pattern):
        pre = pattern.rstrip("*")
        return [k for k in self.store if k.startswith(pre)]

    def scan_iter(self, match):
        return iter(self.keys(match))

    def pipeline(self):
        return FakePipe(self)


def snapshot(r):
    return copy.deepcopy(r.store), {k: set(v) for k, v in r.sets.items()}


# -- card data ----------------------------------------------------------------------

def _card(name, ci="", types=("Artifact",), supers=(), legend=False):
    return CardInfo(
        name=name, color_identity=dv.parse_color_identity(ci), types=tuple(types),
        supertypes=tuple(supers), subtypes=(), keywords=(), oracle_text="",
        commander_legality="legal",
    )


COMMANDER = "Mono Red Guy"
FILLER = [f"Filler {i:02d}" for i in range(99)]
CATALOG = CardCatalog(
    [_card(COMMANDER, "R", ("Creature",), ("Legendary",)), _card("Sol Ring"), _card("Arcane Signet"),
     _card("Lightning Bolt", "R", ("Instant",)), _card("Blue Thing", "U", ("Creature",))]
    + [_card(n) for n in FILLER]
)


def legal_cards(extra=(), drop=()):
    """A 100-card Archidekt-style mainboard: the commander is listed in `cards`."""
    base = [COMMANDER] + list(FILLER)
    names = [n for n in base if n not in set(drop)] + list(extra)
    return [{"name": n, "quantity": 1} for n in names]


def make_deck(r, deck_id, name, cards, status="testing", commanders=(COMMANDER,), **extra):
    deck = {"id": deck_id, "registry_id": f"archidekt:{deck_id}", "source": "archidekt",
            "source_id": str(deck_id), "name": name, "status": status,
            "commanders": list(commanders), "cards": cards, "color": "R"}
    deck.update(extra)
    decks = json.loads(r.get("decks") or "[]")
    decks.append(deck)
    r.set("decks", json.dumps(decks))
    return deck


def bind_deck(r, deck):
    """One in_deck instance per decklist copy, the way the app binds copies."""
    ids = []
    for c in deck["cards"]:
        for _ in range(int(c.get("quantity") or 1)):
            rec = instances.create_instance(r, c["name"], ownership_status="in_deck",
                                            deck_id=registry.registry_id_of(deck), deck_name=deck["name"])
            ids.append(rec["id"])
    return ids


def own(r, name, status="in_collection"):
    return instances.create_instance(r, name, ownership_status=status).get("id")


def deck_names(r, rid):
    deck = registry.find_deck(r, rid)
    return sorted(c["name"] for c in deck["cards"])


def copies_in(r, rid, name):
    return [i for i in instances.list_deck_instances(r, [rid], ownership_status="in_deck")
            if i["card_name"] == name]


def all_instance_ids(r):
    return sorted(k.split(":", 1)[1] for k in r.store if k.startswith("instance:"))
