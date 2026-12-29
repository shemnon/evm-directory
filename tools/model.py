#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Shared data model over `chains/*/chain.yaml`.

Both `generate.py` (the top-level Markdown tables) and `site.py` (the static site
in `website/`) read the dataset through this module. Nothing here renders; it only
loads, orders, canonicalises and cross-indexes, so the two renderers cannot drift
apart on questions like "is `0x0100` the same address as `0x0000...0100`".
"""
import functools, os, pathlib, sys, yaml

ROOT = pathlib.Path(__file__).resolve().parent.parent
CHAINS = ROOT / "chains"
# Non-EVM chains, tracked for the post-quantum axes only (SCHEMA.md, "Ledgers"). They
# live apart so that nothing iterating `load()` — every EVM grid — can pick them up.
LEDGERS = ROOT / "ledgers"
OPERATORS = ROOT / "operators.yaml"


def operator_affiliations():
    """Every affiliation disclosed in operators.yaml, current and former."""
    if not OPERATORS.exists():
        return []
    data = yaml.safe_load(OPERATORS.read_text()) or {}
    return (data.get("operator") or {}).get("affiliations") or []


def current_affiliations(s):
    """The operator's CURRENT affiliations that name row `s` — the only ones a chain
    page states. Former affiliations are disclosed in CONTRIBUTING.md alone."""
    return [a for a in operator_affiliations()
            if a.get("current") is True and s in (a.get("chains") or [])]

# Display order: distance from Ethereum's orbit, by category — not by fork lineage.
# Mainnet first, then Arbitrum, then the OP Stack row with the networks built on it,
# then the remaining Ethereum L2s, then the chains that only share the EVM. Inside
# every band rows are alphabetical by display name, and a framework row keeps its
# networks immediately below it, so a column's neighbours are the rows it should be
# read against.
#
# Two things here are curated, because neither is a field in the dataset: which band a
# chain sits in (whether a chain is an Ethereum L2 is an editorial call, not a YAML
# key), and which framework row owns it (`lineage.upstream` says who a row forked, and
# a fork of op-geth is not the same claim as a network built on the OP Stack). The
# order itself is computed from those two, so adding a chain is a one-line edit and
# never a hand-resorted list.
MAINNET, ARBITRUM, OP_STACK, L2, L1 = range(5)

# Band, for the rows that lead one. Family members inherit their head's band.
BAND = {"ethereum": MAINNET,
        "arbitrum": ARBITRUM,
        "op-stack": OP_STACK,
        "linea": L2, "polygon-zkevm": L2, "rollkit": L2, "scroll": L2, "taiko": L2,
        "zk-stack": L2}

# slug -> the framework row it belongs under. zkSync Era declares no upstream — it IS
# the reference ZK Stack network rather than a fork of one — so the link is stated here.
FAMILY = {"base": "op-stack", "blast": "op-stack", "celo": "op-stack",
          "mantle": "op-stack", "megaeth": "op-stack", "opbnb": "op-stack",
          "optimism": "op-stack", "rise": "op-stack", "worldchain": "op-stack",
          "zksync-era": "zk-stack",
          "artela": "cosmos-evm", "cronos": "cosmos-evm", "injective": "cosmos-evm",
          "core": "bnb"}

# The one network a framework is read through, pinned directly under its framework row
# ahead of the alphabetical rest. OP Mainnet is what "OP Stack" means to a reader.
FLAGSHIP = {"op-stack": "optimism"}

# A column-width name for every row. This mapping is also the row universe: a chain
# directory missing from it is a chain missing from `ORDER`, which used to mean five
# rows quietly appended past the end of every band.
SHORT = {"arbitrum": "Arbitrum", "arc": "Arc", "artela": "Artela",
         "autonomys": "Auto EVM", "avalanche-c": "Avax C",
         "avalanche-subnet": "Avax subnet", "base": "Base", "berachain": "Bera",
         "blast": "Blast", "bnb": "BNB", "celo": "Celo", "conflux": "Conflux",
         "core": "Core", "cosmos-evm": "Cosmos EVM", "cronos": "Cronos",
         "ethereum": "Ethereum", "flare": "Flare", "gnosis": "Gnosis",
         "hedera": "Hedera", "hyperliquid": "Hyperliquid", "injective": "Injective",
         "iota-evm": "IOTA EVM", "kaia": "Kaia", "linea": "Linea", "mantle": "Mantle",
         "megaeth": "MegaETH", "monad": "Monad", "moonbeam": "Moonbeam",
         "op-stack": "OP Stack", "opbnb": "opBNB", "optimism": "OP Mainnet",
         "plasma": "Plasma", "polygon": "Polygon", "polygon-zkevm": "zkEVM",
         "rise": "RISE", "rollkit": "Rollkit", "rootstock": "Rootstock",
         "scroll": "Scroll", "sei": "Sei", "sonic": "Sonic", "taiko": "Taiko",
         "taraxa": "Taraxa", "tempo": "Tempo", "tron": "Tron",
         "worldchain": "World", "zk-stack": "ZK Stack", "zksync-era": "zkSync"}


def _rank(s):
    """Sort key: band, then family, then the family's own head-flagship-rest order."""
    head = FAMILY.get(s, s)
    inner = 0 if s == head else 1 if s == FLAGSHIP.get(head) else 2
    return (BAND.get(head, L1), SHORT.get(head, head).lower(),
            inner, SHORT.get(s, s).lower())


ORDER = sorted(SHORT, key=_rank)


MARK = {"added": "➕", "removed": "➖", "modified": "⚠️",
        "inherited": "=", "pending": "◌", "tombstoned": "⊘"}

# Address-keyed sections, in the order a chain page presents them.
ADDR_SECTIONS = ["precompiles", "tx_types", "system_contracts"]


def load():
    """slug -> parsed chain.yaml, for every chain directory that has one."""
    out = {}
    for d in sorted(CHAINS.iterdir()):
        f = d / "chain.yaml"
        if f.exists():
            out[d.name] = yaml.safe_load(f.read_text())
    return out


def load_ledgers():
    """slug -> parsed ledger.yaml, for every ledger directory that has one."""
    out = {}
    if LEDGERS.exists():
        for d in sorted(LEDGERS.iterdir()):
            f = d / "ledger.yaml"
            if f.exists():
                out[d.name] = yaml.safe_load(f.read_text())
    return out


def load_all():
    """EVM rows and ledgers in one map, for the post-quantum functions and the landscape
    page only. Slugs are unique across both directories (verify.py enforces it)."""
    return {**load(), **load_ledgers()}


def is_ledger(c):   return (c.get("chain") or {}).get("kind") == "ledger"


@functools.lru_cache(maxsize=None)
def is_ledger_slug(s):
    """Whether a slug names a ledger row, for renderers that hold only a slug."""
    return (LEDGERS / s / "ledger.yaml").exists()


# Ledgers grouped under the chain whose code they forked, for display only. A family
# member states every answer itself: Dogecoin has no SegWit and so no Taproot, and
# Bitcoin Cash replaced its signature scheme, so nothing a parent says carries over.
LEDGER_FAMILY = {"litecoin": "bitcoin", "bitcoin-cash": "bitcoin", "dogecoin": "bitcoin"}


def ledger_order(ledgers):
    """Alphabetical by display name, family members directly under their head."""
    nm = lambda s: str((ledgers[s].get("chain") or {}).get("name", s)).lower()
    def rank(s):
        head = LEDGER_FAMILY.get(s, s) if LEDGER_FAMILY.get(s) in ledgers else s
        return (nm(head), 0 if s == head else 1, nm(s))
    return sorted(ledgers, key=rank)


def gotchas(c):
    """A row's gotchas as a list. SCHEMA.md allows free text, so one string is split on
    blank lines; iterating it directly would render one bullet per character."""
    g = c.get("gotchas") or []
    return [p.strip() for p in g.split("\n") if p.strip()] if isinstance(g, str) else g

def sources(slug):
    """The input files a single chain's facts come from."""
    if (LEDGERS / slug / "ledger.yaml").exists():
        return [LEDGERS / slug / "ledger.yaml", LEDGERS / slug / "SUMMARY.md"]
    return [CHAINS / slug / "chain.yaml", CHAINS / slug / "SUMMARY.md"]


def row_path(slug):
    """The yaml file holding a row, EVM or ledger."""
    return sources(slug)[0]


# --- row accessors ---------------------------------------------------------

def name(c):        return c["chain"]["name"]
def slug(c):        return c["chain"]["slug"]
def short(s):       return SHORT.get(s) or _ledger_short(s)


@functools.lru_cache(maxsize=None)
def _ledger_short(s):
    """A ledger's column name: its `chain.short`, else its name. EVM rows are curated in
    SHORT, which is also their row universe; ledgers are not in it, so that a ledger can
    never land in `ORDER` and from there in an EVM grid."""
    f = LEDGERS / s / "ledger.yaml"
    if not f.exists():
        return s
    ch = yaml.safe_load(f.read_text()).get("chain") or {}
    return ch.get("short") or ch.get("name") or s
def documented(c):  return c["chain"].get("evidence") == "documented"
def is_stack(c):    return c["chain"].get("role") == "stack"
def is_chain(c):    return c["chain"].get("role") not in ("stack", "template")


def dead(c):        return c["chain"].get("dead") or None


def mothballed(c):
    """The row's evidence base stopped being readable while the chain kept running.

    NOT a liveness attribute — `liveness()` still answers `live` for a mothballed
    row, correctly, because the network is producing blocks. This is a statement
    about fact provenance, so by the same rule that keeps `src:` out of the
    aggregate surfaces it renders on the chain page only (SCHEMA.md,
    `mothballed:`). Putting it in the Liveness column would say the chain stopped."""
    return c["chain"].get("mothballed") or None


def liveness(c):
    """One word for whether this row describes a running network.

    Liveness is an attribute of the CHAIN — like `role` or `baseline_fork` — not
    provenance of a fact, so unlike `src:` it is allowed in the aggregate surfaces.
    A reader scanning MATRIX.md for a chain to integrate with must not have to open
    the chain page to find out that it shut down last quarter.

    `stack` and `template` rows are not networks and get no answer at all."""
    if not is_chain(c): return None
    ch, d = c["chain"], c["chain"].get("dead")
    if ch.get("live"): return "live"
    if d:
        # A dead row still says HOW it died. Collapsing the two into one word
        # would hide the difference the field exists to carry: a shutdown had an
        # operator and usually a way to get assets out, an abandoned chain has
        # neither and nobody left to ask.
        return f"dead: {d.get('how', 'unrecorded')}"
    return ch.get("live_state") or "not live"


LIVENESS_BLURB = ("`live` runs · `prelaunch` has never produced a mainnet block · "
                  "`halted` stopped · `unreachable` answers nowhere · "
                  "`dead: shutdown` was switched off deliberately and announced · "
                  "`dead: abandoned` went dark with no announcement (SCHEMA.md)")


def client(c, field, dflt="—"):
    """Documented rows carry no client — there is no public one to pin."""
    return (c.get("client") or {}).get(field, dflt)


def order(chains):
    """Display order, restricted to the rows given. A slug nobody classified still
    renders — at the end, where its absence from `SHORT` is visible."""
    return [s for s in ORDER if s in chains] + [s for s in chains if s not in ORDER]


def canon(a):
    """One address, one row. Rows write the same address in different widths —
    `0x0100` and `0x0000...0100` are both P256VERIFY — and keying on the raw string
    split them into two rows, so Sei's absence never lined up with the address it was
    absent from. Normalise to minimal even-length hex, which preserves the existing
    short form for precompiles and the full 40-digit form for predeploys."""
    try: h = f"{int(a, 16):x}"
    except Exception: return a
    return "0x" + h.rjust(2, "0").rjust(len(h) + len(h) % 2, "0")


def sortkey(a):
    try: return (0, int(a, 16))
    except Exception: return (1, 0)


# --- mainnet base-set synthesis ----------------------------------------------
# Two address-keyed sections have a mainnet "base set" that most chains carry
# unchanged and would, under the delta convention, record nothing about — leaving a
# blank cell that only *assumes* mainnet behaviour and reads as a difference next to
# a chain that did record it:
#
#   precompiles.base_map  — 0x01-0x11 plus P256VERIFY at 0x0100
#   tx_types.envelope     — the EIP-2718 envelope 0x00-0x04 (Legacy, 2930, 1559,
#                           4844, 7702)
#
# The model expands the condensed block into per-address entries so every renderer
# shows a verified `=` / `➖`. An explicit per-address entry always wins; see
# SCHEMA.md ("The base precompile map", "The transaction envelope").

# section -> (block key, address range as ints, optional (tail_addr, tail_field))
_BASE_SET = {
    "precompiles": ("base_map", range(0x01, 0x12), (0x100, "p256verify")),
    "tx_types":    ("envelope", range(0x00, 0x05), None),
}
_BASE_NAMES_CACHE = {}

def base_names(section="precompiles"):
    """{int addr -> name} for a section's base set, read once from the baseline row
    so the name table is never duplicated."""
    if section not in _BASE_NAMES_CACHE:
        _, rng, tail = _BASE_SET[section]
        wanted = set(rng) | ({tail[0]} if tail else set())
        d = (load().get("ethereum", {}).get(section) or {})
        m = {}
        for k, v in d.items():
            if isinstance(v, dict) and str(k).startswith("0x"):
                try: n = int(str(k), 16)
                except ValueError: continue
                if n in wanted:
                    m[n] = v.get("name", "")
        _BASE_NAMES_CACHE[section] = m
    return _BASE_NAMES_CACHE[section]


def _parse_present(spec):
    """"0x01-0x0a, 0x0c" / "0x01-0x11" / ["0x01", ...] -> set of ints."""
    if spec in (None, ""): return set()
    parts = spec if isinstance(spec, list) else str(spec).split(",")
    out = set()
    for p in parts:
        p = str(p).strip()
        if not p: continue
        if "-" in p[2:]:                       # a range, not a leading 0x
            lo, hi = p.split("-", 1)
            out |= set(range(int(lo, 16), int(hi, 16) + 1))
        else:
            out.add(int(p, 16))
    return out


def synth_base(c, section="precompiles"):
    """address -> synthetic entry for one chain's mainnet base set in this section,
    from its `base_map` / `envelope` block. Empty when the chain declares none."""
    if section not in _BASE_SET:
        return {}
    key, rng, tail = _BASE_SET[section]
    bm = (c.get(section) or {}).get(key)
    if not isinstance(bm, dict):
        return {}
    names = base_names(section)
    present = _parse_present(bm.get("present"))
    disp = bm.get("status", "inherited")
    src, src_live = bm.get("src"), bm.get("src_live")
    def entry(n, st):
        e = {"name": names.get(n, ""), "status": st, "_synth": True}
        if src: e["src"] = src
        if src_live: e["src_live"] = src_live
        return e
    out = {canon(hex(n)): entry(n, disp if n in present else "removed") for n in rng}
    if tail:
        addr, field = tail
        val = bm.get(field, False)
        st = {True: disp, False: "removed", "pending": "pending"}.get(val, "removed")
        out[canon(hex(addr))] = entry(addr, st)
    return out


def _addr_layer(c, section):
    """A row's own explicit address entries for a section, canonicalised."""
    return {canon(k): v for k, v in (c.get(section) or {}).items()
            if str(k).startswith("0x")}


def _resolve_addr(chains, s, section):
    """One chain's merged address->(entry, origin) map for a section.

    Layering, low to high:
      1. stack ancestor's synthesized base map
      2. this chain's synthesized base map — but a plain `inherited` synth is only a
         fallback (setdefault), while a `removed`/`pending` synth is a deliberate
         narrowing of `present` and takes precedence over an inherited explicit entry
      3. stack ancestor's explicit entries — except where step 2 already recorded a
         deliberate narrowing
      4. this chain's own explicit entries — always win
    """
    c = chains[s]
    synthy = section in _BASE_SET
    up = c["lineage"].get("upstream")
    stacked = up in chains and is_stack(chains[up])
    out = {}
    if stacked and synthy:
        for k, v in synth_base(chains[up], section).items():
            out[k] = (v, up)
    if synthy:
        for k, v in synth_base(c, section).items():
            if v.get("status") == "inherited":
                out.setdefault(k, (v, s))
            else:
                out[k] = (v, s)                       # deliberate narrowing
    if stacked:
        for k, v in _addr_layer(chains[up], section).items():
            cur = out.get(k)
            narrowed = (cur and cur[1] == s and isinstance(cur[0], dict)
                        and cur[0].get("_synth")
                        and cur[0].get("status") != "inherited")
            if not narrowed:
                out[k] = (v, up)
    for k, v in _addr_layer(c, section).items():
        out[k] = (v, s)
    return out


def addr_rows(chains, section):
    """Collect address->{slug: entry} across chains, resolving stack inheritance
    and, for precompiles and tx_types, synthesizing each chain's mainnet base set
    (base_map / envelope)."""
    table, origin = {}, {}
    for s in order(chains):
        for k, (v, who) in _resolve_addr(chains, s, section).items():
            table.setdefault(k, {})[s] = v
            origin[(k, s)] = who
    return table, origin


def effective(chains, s, section):
    """One chain's complete effective set for an address-keyed section:
    address -> (entry, origin_slug). Inherited stack entries and, for precompiles,
    the synthesized base map are included."""
    return _resolve_addr(chains, s, section)


def entry_name(entries):
    """A display name for an address, taken from whichever row bothered to give one."""
    return next((e.get("name", "") for e in entries if isinstance(e, dict) and e.get("name")), "")


# --- cross-cutting indexes -------------------------------------------------

def silent(chains):
    """Every `severity: high` finding in the dataset, as flat records.

    These are the divergences that produce wrong results with no revert and no
    error, and they are scattered across seven different sections — collecting
    them is the whole point of the index."""
    out = []
    def add(s, where, label, e):
        if isinstance(e, dict) and e.get("severity") == "high":
            out.append({"slug": s, "chain": name(chains[s]), "where": where,
                        "label": label, "note": " ".join((e.get("note") or "").split()),
                        "entry": e})
    for s in order(chains):
        c = chains[s]
        for sec in ("precompiles", "system_contracts", "tx_types"):
            # address keys only. `mutable_bytecode` and `dynamic_range` live in the
            # same mapping and are added below by name; iterating everything counted
            # BSC's bytecode rewrite twice, in the site AND in PRECOMPILES.md.
            for k, e in (c.get(sec) or {}).items():
                if isinstance(e, dict) and str(k).startswith("0x"):
                    add(s, sec, f"`{k}`{' ' + e['name'] if e.get('name') else ''}", e)
        for k, e in (c.get("eips") or {}).items():
            if isinstance(e, dict):
                add(s, "eips", f"EIP-{k}" if isinstance(k, int) else str(k), e)
        add(s, "precompiles", "dynamic_range",
            (c.get("precompiles") or {}).get("dynamic_range"))
        for kind in ("added", "removed", "modified"):
            for e in (c.get("header_fields") or {}).get(kind) or []:
                add(s, "header_fields", f"header `{(e or {}).get('name','?')}`", e)
            for e in (c.get("opcodes") or {}).get(kind) or []:
                add(s, "opcodes", f"`{(e or {}).get('op','?')}` {(e or {}).get('name','')}", e)
        for n, v in ((c.get("tx_authorization") or {}).get("schemes") or {}).items():
            add(s, "tx_authorization", n, v)
        sc = c.get("system_contracts") or {}
        if isinstance(sc, dict):
            add(s, "system_contracts", "mutable bytecode", sc.get("mutable_bytecode"))
        add(s, "fee_model", "fee model", c.get("fee_model"))
    return out


def evidence_tally(chains, s):
    """How a row's facts are footed: counts of src / src_doc / src_live.

    SCHEMA.md makes provenance part of each fact; this is what keeps the mix
    visible instead of letting a row drift quietly toward doc-only evidence."""
    tally = {"src": 0, "src_doc": 0, "src_live": 0}
    def walk(v):
        if isinstance(v, dict):
            for k, x in v.items():
                if k in tally and isinstance(x, str): tally[k] += 1
                else: walk(x)
        elif isinstance(v, list):
            for x in v: walk(x)
    walk(chains[s])
    return tally


def schemes(chains):
    """scheme name -> [(slug, entry, origin)], for the cryptography axis.

    Uses the inheritance-resolved set, so a stack descendant is credited with the
    schemes it actually accepts rather than only the ones it re-declares."""
    out = {}
    for s in order(chains):
        _, sch, org = tx_auth(chains, s)
        for n, v in sch.items():
            out.setdefault(n, []).append((s, v, org.get(n)))
    return out


def unpaired(chains):
    """`authorizes: protocol` with `precompile: none` — the chain accepts signatures
    its own contracts cannot check. `unsigned` is excluded by the caller, since a
    protocol-constructed transaction carries no signature to pair in the first place."""
    out = []
    for n, rows in schemes(chains).items():
        for s, v, org in rows:
            # credit the row that DECLARED it, not every descendant that inherits it
            if org != s: continue
            if v.get("authorizes") == "protocol" and v.get("precompile") in (None, "none"):
                out.append((s, n, v))
    return out


# Curve / scheme families, for the cryptography axis. `pq` is empty and that is
# the finding: no row in this dataset carries a post-quantum scheme, in a
# precompile or as a transaction signer.
FAMILIES = {
    "secp256k1": ["secp256k1", "secp256k1_utxo_credential", "secp256k1_role_based",
                  "secp256k1_accountkey_public", "secp256k1_weighted_multisig",
                  "accountkey_nil", "accountkey_fail"],
    "secp256r1 (P-256)": ["secp256r1", "secp256r1_webauthn"],
    "BLS12-381": ["bls12_381", "bls"],
    "ed25519": ["ed25519"],
    "sr25519": ["sr25519"],
    "SM2": ["sm2"],
    "post-quantum": [],
    "other": ["multisig", "programmable_eip1271", "unsigned"],
}
PQ_NAMES = ["ml-dsa", "ml_dsa", "slh-dsa", "slh_dsa", "falcon", "dilithium",
            "sphincs", "lamport", "winternitz", "xmss", "kyber", "ml-kem"]


def entry_label(entries):
    """Display label for an address that several chains declare.

    Picking one chain's name made the column order decide what an address is
    called, and hid the dataset's headline finding: `0x64`-`0x69` are BSC's
    cross-chain precompiles AND Arbitrum's ArbSys family, `0x78` is Arbitrum's
    deposit type AND Kaia's Ethereum envelope. Every distinct name is shown,
    most-declared first, so a collision reads as a collision."""
    counts = {}
    for e in entries:
        if isinstance(e, dict) and e.get("name"):
            counts[e["name"]] = counts.get(e["name"], 0) + 1
    return " / ".join(sorted(counts, key=lambda n: (-counts[n], n)))


def eip_entry(chains, s, num):
    """(entry, origin_slug) for one EIP on one chain, resolved through a stack
    ancestor. (None, None) when no row declares it.

    Shared by the Markdown matrix and the site so the two cannot disagree about
    what "OP Mainnet has EIP-4844" means when only the OP Stack row says so."""
    e = (chains[s].get("eips") or {}).get(num)
    if e is not None:
        return e, s
    up = chains[s]["lineage"].get("upstream")
    if up in chains and is_stack(chains[up]):
        e = (chains[up].get("eips") or {}).get(num)
        if e is not None:
            return e, up
    return None, None


def eip_status(chains, s, num):
    """Rendered status for an EIP cell. `?` means NOT RECORDED — never silently
    render an unverified fact as a positive claim."""
    e, org = eip_entry(chains, s, num)
    if e is None:
        return ("inherited" if chains[s]["chain"]["role"] == "baseline" else "unrecorded"), None
    st = e.get("status", "inherited")
    return ("unrecorded" if st == "unrecorded" else st), org


def all_eips(chains):
    """Every EIP key any row declares, integers first."""
    ks = {k for c in chains.values() for k in (c.get("eips") or {}) if k != "note"}
    return sorted(ks, key=lambda x: (isinstance(x, str), x))


def tx_auth(chains, s):
    """A chain's effective authorization set, resolving stack inheritance.

    Returns (fields, schemes, origin). OP Mainnet, World Chain and opBNB state only
    their own deltas — `optimism` declares nothing but a note saying so — and reading
    the raw row makes it look as though NOTHING can authorize a transaction on OP
    Mainnet. Inheritance is override-by-key, the same rule the address sections use."""
    c = chains[s]
    own = c.get("tx_authorization") or {}
    up = (c.get("lineage") or {}).get("upstream")
    base = (chains[up].get("tx_authorization") or {}) if (up in chains and is_stack(chains[up])) else {}

    fields, origin = {}, {}
    for k in ("key_binding", "signers_per_tx", "src", "src_live"):
        if k in own:    fields[k], origin[k] = own[k], s
        elif k in base: fields[k], origin[k] = base[k], up
    schemes = {}
    for n, v in (base.get("schemes") or {}).items():
        schemes[n], origin[n] = v, up
    for n, v in (own.get("schemes") or {}).items():
        schemes[n], origin[n] = v, s
    fields["note"] = own.get("note")
    fields["inherited_note"] = base.get("note") if base else None
    return fields, schemes, origin


# --------------------------------------------------------------------------
# pq_tx: post-quantum transactions and accounts
# --------------------------------------------------------------------------

PQ_TX_KEYS = ["tx_format", "address_remap", "classical_key", "key_exposure", "pq_verifier"]

# Where a `native` verifier lives. EVM rows have precompiles; other machines expose the
# same thing as a syscall (Solana), an opcode (Bitcoin script, the AVM) or a host function.
PQ_VERIFIER_FORMS = ["precompile", "syscall", "opcode", "host-function", "instruction"]

# tx_authorization entries that authorize a transaction without being a signature
# scheme a user holds: deposits, system senders, cross-chain origins. They are not a
# second scheme, so they do not make the envelope anything but `fixed`.
PQ_NONSIG = {"unsigned", "unsigned_remasc", "system_unsigned", "system_address",
             "protocol_system_address", "l1_message_queue", "xcm_origin"}

# EIP-7702 states under which an EOA can point its address at code today.
_SETCODE_LIVE = {"inherited", "added", "modified"}


def is_pq_scheme(name):
    n = str(name).lower()
    return any(p in n for p in PQ_NAMES)


def _pq_derived(chains, s):
    """The pq_tx answers that follow mechanically from facts the row already cites in
    `tx_authorization` and `eips.7702`. Derived, never stored, the way throughput is:
    storing them would be 140 copies of one sentence, each free to drift from the
    `tx_authorization` entry it restates.

    Only the unambiguous cases derive. A `declared` binding, a second user-held scheme,
    or an unrecorded 7702 status leaves the key underived, so the row has to say."""
    fields, sch, _ = tx_auth(chains, s)
    kb = fields.get("key_binding")
    prot = [n for n, v in sch.items() if isinstance(v, dict)
            and v.get("authorizes") == "protocol" and n not in PQ_NONSIG]
    k1 = sch.get("secp256k1") or {}
    cite = {x: k1[x] for x in ("src", "src_live", "src_doc") if k1.get(x)}
    out = {}

    def put(key, verdict, note, ev=cite):
        out[key] = dict(verdict=verdict, note=note, _derived=True, **ev)

    if any(is_pq_scheme(n) for n in prot):
        put("tx_format", "pq-native",
            "A post-quantum scheme authorizes transactions at the protocol level "
            "(tx_authorization).")
    elif kb == "account_code":
        put("tx_format", "account-code",
            "The account's own code is the authentication rule (tx_authorization "
            "key_binding: account_code), so a post-quantum verifier in account code "
            "works with no fork, at bytecode cost.")
    elif kb == "derived" and prot and all(n.startswith("secp256k1") for n in prot):
        put("tx_format", "fixed",
            "secp256k1 is the only user-held scheme that authorizes a transaction "
            "(tx_authorization), and the envelope's signature is the y_parity/r/s "
            "triple. A post-quantum signature needs a new transaction type.")
    if kb == "derived":
        st, _ = eip_status(chains, s, 7702)
        if st in _SETCODE_LIVE:
            put("address_remap", "delegate",
                "EIP-7702 is live: an address can point at code that verifies a "
                "post-quantum signature, and keeps its address. The secp256k1 key that "
                "signed the delegation keeps full authority alongside it.")
        elif st == "removed":
            put("address_remap", "new-address",
                "EIP-7702 is not live and the address is the key's hash, so a "
                "post-quantum key means a new address (a smart account) and moving "
                "the funds to it.")
        put("classical_key", "permanent",
            "The address is the hash of a secp256k1 key (key_binding: derived), and no "
            "protocol path disables that key: it can always sign a transaction for "
            "its own address.")
        put("key_exposure", "on-first-spend",
            "The address is a hash of the key, so the key is hidden until the account "
            "first signs. Any signature reveals it (ecrecover), and the account then "
            "holds its remaining balance behind a published key for as long as it is "
            "used.")
    pq = [(n, v) for n, v in sch.items() if is_pq_scheme(n) and isinstance(v, dict)
          and str(v.get("precompile", "none")) != "none"]
    if pq:
        n, v = pq[0]
        ev = {x: v[x] for x in ("src", "src_live", "src_doc") if v.get(x)}
        put("pq_verifier", "native",
            "; ".join(f"{m} at {w.get('precompile')}" for m, w in pq)
            + " (tx_authorization). Contracts can verify it; see tx_format for "
              "whether a transaction can.", ev)
        out["pq_verifier"]["form"] = "precompile"
    elif sch or fields.get("key_binding"):
        put("pq_verifier", "none",
            "No post-quantum scheme in tx_authorization has a verifier at any "
            "address: a contract can check one only in bytecode.", {})
    return out


def pq_tx(chains, s):
    """A row's effective pq_tx answers: {key: (entry, origin)}.

    Precedence is stated, then inherited from a stack ancestor, then derived. `origin`
    is the slug that stated it, or "derived" for an answer computed from the row's own
    tx_authorization / eips facts. Initiatives are not here — see `pq_initiatives`.

    A ledger derives nothing: the rules above read EVM facts (the y_parity/r/s envelope,
    EIP-7702), and a ledger states all five answers itself (SCHEMA.md, "Ledgers")."""
    out = ({} if is_ledger(chains[s]) else
           {k: (v, "derived") for k, v in _pq_derived(chains, s).items()})
    for t in reversed(_stack_chain(chains, s)):
        for k, v in (chains[t].get("pq_tx") or {}).items():
            if k in PQ_TX_KEYS and isinstance(v, dict):
                out[k] = (v, t)
    return out


def pq_initiatives(chains, s):
    """{id: (entry, origin)} — things presented as for post-quantum, at any stage.
    Inherited from stack ancestors by id, descendant wins, like every keyed section."""
    out = {}
    for t in reversed(_stack_chain(chains, s)):
        for k, v in ((chains[t].get("pq_tx") or {}).get("initiatives") or {}).items():
            if isinstance(v, dict):
                out[k] = (v, t)
    return out


# --------------------------------------------------------------------------
# crypto_migration: what the protocol itself rests on, layer by layer
# --------------------------------------------------------------------------

CM_LAYERS = ["consensus", "proofs", "data", "network", "control"]


def _stack_chain(chains, s):
    """`s` and then its stack ancestors, nearest first. A ledger has none: no ledger is
    a `role: stack` row, so a family member inherits nothing from its head."""
    out, up = [s], (chains[s].get("lineage") or {}).get("upstream")
    while up in chains and is_stack(chains[up]) and up not in out:
        out.append(up)
        up = (chains[up].get("lineage") or {}).get("upstream")
    return out


def crypto_layers(chains, s):
    """A row's effective layers: {layer: (entry, origin)}. Stated beats inherited from a
    stack ancestor, which beats derived. `origin` is a slug, or "derived".
    A ledger derives nothing; it states every layer."""
    out, c = {}, chains[s]
    if is_ledger(c):
        return {k: (v, s) for k, v in (c.get("crypto_migration") or {}).items()
                if k in CM_LAYERS and isinstance(v, dict) and v.get("verdict")}
    cite = lambda d: {x: d[x] for x in ("src", "src_live", "src_doc") if d.get(x)}
    pr = c.get("proofs") or {}
    st = pr.get("state_transition") or {}
    if st.get("verdict") in ("consensus", "fault", "none"):
        out["proofs"] = (dict(verdict="none", **cite(st), note=(
            f"The state transition is backed by `{st['verdict']}` (proofs), so nothing "
            "is accepted on the strength of a proof.")), "derived")
    blob, _ = eip_status(chains, s, 4844)
    e, _ = eip_entry(chains, s, 4844)
    ev = cite(e) if isinstance(e, dict) else {}
    if blob == "inherited" and len(_stack_chain(chains, s)) == 1:
        out["data"] = (dict(verdict="classical", primitives=["kzg"], **ev, note=(
            "The chain accepts blob transactions (EIP-4844), whose KZG commitments rest "
            "on BLS12-381 pairings.")), "derived")
    elif blob == "removed" and (pr.get("settlement") or {}).get("verdict") == "self":
        out["data"] = (dict(verdict="none", **ev, note=(
            "No blob transactions, and the chain settles to itself: it publishes no data "
            "behind a commitment.")), "derived")
    for t in reversed(_stack_chain(chains, s)):
        for k, v in (chains[t].get("crypto_migration") or {}).items():
            if k in CM_LAYERS and isinstance(v, dict) and v.get("verdict"):
                out[k] = (v, t)
    return out


def crypto_initiatives(chains, s):
    """{(layer, id): (entry, origin)}, inherited from stack ancestors by key."""
    return {(k, i): (e, t)
            for t in reversed(_stack_chain(chains, s))
            for k, v in (chains[t].get("crypto_migration") or {}).items()
            if k in CM_LAYERS and isinstance(v, dict)
            for i, e in (v.get("initiatives") or {}).items() if isinstance(e, dict)}


def settles_to(chains, s):
    """The slug of the row this chain settles to, or None if it settles itself or to a
    layer that has no row. Read from `proofs.settlement`, nearest statement first."""
    for t in _stack_chain(chains, s):
        v = ((chains[t].get("proofs") or {}).get("settlement") or {}).get("verdict")
        if v:
            return v if v in chains and v != s else None
    return None


def _baseline_set(chains):
    """The raw chains/ethereum/chain.yaml `opcodes.baseline_set.opcodes` map.

    Each value is either a plain name string (a frontier-era opcode, present at
    every baseline fork) or a `{name, fork}` mapping (fork = the mainnet fork that
    introduced it, so the grid can gate it out of older chains)."""
    return ((chains.get("ethereum", {}).get("opcodes") or {})
            .get("baseline_set") or {}).get("opcodes") or {}


def baseline_opcodes(chains):
    """The mainnet instruction set at the baseline fork: {"0x01": "ADD", ...}.

    Recorded in chains/ethereum/chain.yaml from the pinned jump table. Without it an
    opcode grid can only show deltas, and every row is divergent by construction —
    there is no way to render "this chain has ADD, unremarkably"."""
    return {op: (v if isinstance(v, str) else (v or {}).get("name", ""))
            for op, v in _baseline_set(chains).items()}


def baseline_opcode_forks(chains):
    """{"0x1e": "osaka", ...} — the mainnet fork that introduced each fork-gated
    baseline opcode. Only the tagged (`{name, fork}`) entries appear here; plain
    string entries are frontier-era and never gated."""
    return {op: v["fork"] for op, v in _baseline_set(chains).items()
            if isinstance(v, dict) and v.get("fork")}


# Mainnet fork order, oldest first. Used to sort and group rows by the fork they
# claim equivalence to; index in this list IS the recency ranking.
MAINNET_FORKS = ["frontier", "homestead", "tangerine", "spurious", "byzantium",
                 "constantinople", "petersburg", "istanbul", "muir", "berlin",
                 "london", "arrow", "gray", "paris", "shanghai", "cancun",
                 "prague", "osaka", "amsterdam"]


def fork_rank(name):
    """Recency of a mainnet fork; higher is newer. Unknown names sort oldest."""
    try: return MAINNET_FORKS.index(str(name).strip().lower())
    except ValueError: return -1


def last_fork_time(chains, s):
    """The most recent dated fork activation on a chain, or None.

    Many rows have no dated timeline at all — Arbitrum gates on ArbOS version and
    Polygon on block number — so this is genuinely absent rather than zero."""
    tl = (chains[s].get("forks") or {}).get("timeline") or []
    ts = [e.get("activation_time") for e in tl
          if isinstance(e, dict) and isinstance(e.get("activation_time"), int)]
    return max(ts) if ts else None


def by_baseline(chains):
    """[(fork, [slug, ...]), ...] — newest mainnet fork first, and within a fork the
    chain with the most recent dated activation first. Undated rows follow, in the
    standard display order."""
    groups = {}
    for s in order(chains):
        groups.setdefault(str(chains[s].get("baseline_fork", "—")).lower(), []).append(s)
    out = []
    for fork in sorted(groups, key=lambda f: -fork_rank(f)):
        rows = groups[fork]
        dated = sorted((s for s in rows if last_fork_time(chains, s)),
                       key=lambda s: -last_fork_time(chains, s))
        undated = [s for s in rows if not last_fork_time(chains, s)]
        out.append((fork, dated + undated))
    return out


# Codebase roots for the code-lineage view. A chain's client is a fork of one of
# these, possibly through an intermediate fork that is itself a row here.
CODEBASES = {
    "go-ethereum": "go-ethereum", "op-geth": "go-ethereum", "geth": "go-ethereum",
    "hyperledger-besu": "hyperledger-besu", "besu": "hyperledger-besu",
    "reth": "reth", "op-reth": "reth",
}


def code_parent(chains, s):
    """(parent, kind) for the code-lineage graph.

    kind is "row" when the parent is another chain in this dataset (opBNB's client is
    a fork of op-geth, which IS the op-stack row) and "codebase" when it is an
    upstream project with no row of its own."""
    c = chains[s]
    if s == "ethereum":
        return None, None
    up = c["lineage"].get("upstream")
    txt = " ".join(str(x) for x in [c["lineage"].get("fork_of"),
                                    (c.get("client") or {}).get("built_on"),
                                    (c.get("client") or {}).get("name")] if x).lower()
    # a client shared with, or forked from, another row's client
    if "op-geth" in txt and up != "ethereum":
        return "op-stack", "row"
    if (c.get("client") or {}).get("shared_with") in chains:
        return c["client"]["shared_with"], "row"
    for key, root in CODEBASES.items():
        if key in txt:
            return root, "codebase"
    if documented(c):
        return None, None
    return "independent", "codebase"


def refuse_in_github_actions(tool):
    """GitHub Actions must not contact any live network, mainnet or testnet
    (CONTRIBUTING.md, "Automation"). Every tool that makes an RPC call starts here."""
    if os.environ.get("GITHUB_ACTIONS"):
        sys.exit(f"{tool}: refusing to run under GitHub Actions, which must not contact "
                 "any live network. See CONTRIBUTING.md, \"Automation\".")
