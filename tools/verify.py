#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Re-extract facts from the pinned clones and diff them against chain.yaml.

The dataset's whole claim is "from source, not docs" — but facts reach chain.yaml
by a human reading a file once. This closes that loop: it re-reads the source and
reports both directions of drift.

  MISSING  declared in chain.yaml, not found in source  (transcription error)
  UNLISTED found in source, not declared in chain.yaml  (coverage gap — worse)

Rows with `chain.evidence: documented` have no client to clone, so there is nothing
to re-extract; they are reported SKIP and are not drift. Every row also gets a
provenance tally (src / src_live / src_doc / none), because the aggregate tables
merge the three kinds and the mix is invisible there by design.

Exit 1 on any drift. Run after `tools/clone.sh`.

`--no-clones` drops every check that reads source and keeps the ones that read
chain.yaml alone. That is what CI runs, because the clones are 6.1 GiB; it is a
weaker gate by definition, and says so in its output. See SITE.md.
"""
import argparse, datetime, json, pathlib, re, subprocess, sys, yaml

ROOT = pathlib.Path(__file__).resolve().parent.parent


def sh_out(*cmd):
    """stdout of a command, or None if it failed. Only used by checks that have
    already established a clone exists; CI's --no-clones never reaches them."""
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout if r.returncode == 0 else None
MAINNET_STD = set(range(0x01, 0x12)) | {0x100}   # 0x01-0x11 plus P256VERIFY

# Chains whose BASE precompiles come from a dependency rather than this repo:
# coreth/subnet-evm consume ava-labs/libevm, so 0x01-0x11 are not in the tree.
# cronos joins them for a different reason: its EVM is `evmos/ethermint`
# replaced onto crypto-org-chain's fork, and go-ethereum itself is replaced
# onto crypto-org-chain/go-ethereum, so 0x01-0x11 are in neither of its clones.
# The rest take the table from a crate or module that is not cloned: revm for arc, rollkit
# and tempo, libevm through coreth for flare, go-ethereum for injective.
EXTERNAL_BASE = {"avalanche-c", "avalanche-subnet", "cronos", "arc", "flare", "injective",
                 "rollkit", "tempo"}

def rowdir(slug):
    """A row's directory: `ledgers/<slug>` for a non-EVM ledger, `chains/<slug>` otherwise.
    Slugs are unique across the two (check_ledgers), so the lookup cannot be ambiguous."""
    d = ROOT / "ledgers" / slug
    return d if (d / "ledger.yaml").exists() else ROOT / "chains" / slug


def rowfile(slug):
    d = rowdir(slug)
    return d / ("ledger.yaml" if d.parent.name == "ledgers" else "chain.yaml")


def repo(slug, chain=None):
    """The clone holding this row's evidence. Rows may carry companion repos, and
    rows with client.shared_with borrow their ancestor's clone.

    With no `chain` the row's own chain.yaml is read for it. Falling back to the
    first clone alphabetically instead was a trap that only stayed quiet because
    every row with an extractor happened to sort its client first: mantle sorts
    mantle-v2 before op-geth, linea sorts besu before the monorepo, and an
    extractor for either would have silently read the wrong tree."""
    if chain is None:
        f = rowfile(slug)
        if f.exists(): chain = yaml.safe_load(f.read_text())
    if chain:
        shared = chain.get("client", {}).get("shared_with")
        if shared: slug = shared
    d = rowdir(slug) / "repos"
    if not d.exists(): return None
    dirs = [p for p in d.iterdir() if p.is_dir()]
    if chain:
        want = chain["client"]["repo"].rstrip("/").split("/")[-1]
        for p in dirs:
            if p.name == want: return p
    return next(iter(sorted(dirs)), None)

def text(slug, rel, chain=None):
    p = repo(slug, chain)
    f = p / rel if p else None
    return f.read_text(errors="replace") if f and f.exists() else ""

def block(s, start, end="\n}"):
    i = s.find(start)
    if i < 0: return ""
    j = s.find(end, i)
    return s[i:j if j > 0 else len(s)]

def go_addrs(s):
    """Parse geth-style address literals into ints."""
    out = set()
    for m in re.finditer(r"BytesToAddress\(\[\]byte\{([^}]*)\}\)", s):
        parts = [p.strip() for p in m.group(1).split(",") if p.strip()]
        try: out.add(int("".join(f"{int(p, 0):02x}" for p in parts), 16))
        except ValueError: pass
    for m in re.finditer(r'HexToAddress\("(0x[0-9a-fA-F]+)"\)', s):
        out.add(int(m.group(1), 16))
    return out

# ---- extractor protocol ---------------------------------------------------
class ExtractError(Exception):
    """An extractor could not establish what it asserts. Raised, not returned,
    because a thin "this client does not override upstream" extractor has no
    address set of its own to disagree with — its entire content is the
    assertion, so a silent empty set would read as `precompiles ok (0 in
    source)` and be worse than no extractor at all."""

class Found:
    """An extraction: `addrs` is every address the dispatch table answers at,
    `dead` the subset that is present as an address but does not WORK.

    The two are not the same question and chain.yaml already distinguishes them.
    Scroll's Galileo map holds `&ripemd160hashDisabled{}` at 0x03; Linea's Besu
    holds a stock RIPEMD160 but the block's trace limit for it is 0, so a call
    to it can never be included. Both are `tombstoned`/`removed` rows that must
    still be FOUND at their address (or they'd read MISSING), and neither may
    count towards base_map's `present`, which means functionally present."""
    def __init__(self, addrs, dead=()):
        self.addrs, self.dead = set(addrs), set(dead)

def unpack(r):
    return (r.addrs, r.dead) if isinstance(r, Found) else (set(r), set())

def companion(slug, name):
    """A named clone in this row's repos/ — for rows whose evidence is split
    across repos (sei's vendored geth, linea's Besu)."""
    d = ROOT / "chains" / slug / "repos" / name
    if not d.is_dir(): raise ExtractError(f"{slug}: no companion clone {name}/")
    return d

# ---- go / geth ------------------------------------------------------------
def go_map(s, name):
    """The literal behind `var <name> = ...`, following `var A = B` aliases.
    op-geth writes `var PrecompiledContractsMantleArsia = PrecompiledContractsMantleLimb`,
    so the name a chain.yaml cites is not always the name of the literal."""
    seen = set()
    while name not in seen:
        seen.add(name)
        m = re.search(rf"^var {re.escape(name)}\s*=\s*(\w+)\s*$", s, re.M)
        if not m: break
        name = m.group(1)
    b = block(s, f"var {name} = ")
    if not b: raise ExtractError(f"no map literal named {name}")
    return b

def go_named_entries(blk, names):
    """address -> implementation type, for a map keyed by named address constants
    rather than literals (coreth's `nativeasset.NativeAssetCallAddr: makePrecompile(
    &nativeasset.DeprecatedContract{})`)."""
    out = {}
    for m in re.finditer(r"(?:\w+\.)?(\w+):\s*[\w.]*\(?&(?:\w+\.)?(\w+)\{", blk):
        if m.group(1) in names: out[names[m.group(1)]] = m.group(2)
    return out

def go_map_entries(blk):
    """address -> implementation type, for a geth-style map literal. The type is
    how a tombstone announces itself (`&blake2FDisabled{}`)."""
    out = {}
    for m in re.finditer(r"(common\.(?:Bytes|Hex)ToAddress\([^)]*\)):\s*&?(\w+)", blk):
        a = go_addrs(m.group(1))
        if a: out[next(iter(a))] = m.group(2)
    return out

# geth carries a Verkle/UBT switch arm on every fork ladder. It is not on any
# mainnet schedule and aliases an older map (Berlin), so taking the first arm
# blindly would report sei as a Berlin chain. Skip the unscheduled arms only.
GETH_UNSCHEDULED = {"IsVerkle", "IsUBT"}

def geth_live_fork(s):
    """The fork whose map the client selects at its newest scheduled rule, read
    from the switch rather than from a name someone typed into chain.yaml."""
    for fn in ("activePrecompiledContracts", "ActivePrecompiles",
               "ActivePrecompiledContracts"):
        b = block(s, f"func {fn}(")
        for rule, fork in re.findall(
                r"case rules\.(\w+):\s*\n\s*return Precompiled(?:Contracts|Addresses)(\w+)", b):
            if rule not in GETH_UNSCHEDULED: return fork
    raise ExtractError("no fork arm in the precompile switch")

def geth_active(s):
    """(entries, fork) for the map this client selects at its newest fork."""
    fork = geth_live_fork(s)
    return go_map_entries(go_map(s, f"PrecompiledContracts{fork}")), fork

# ---- besu -----------------------------------------------------------------
BESU_REGISTRY = ("evm/src/main/java/org/hyperledger/besu/evm/precompile/"
                 "MainnetPrecompiledContracts.java")
BESU_ADDRESS = "datatypes/src/main/java/org/hyperledger/besu/datatypes/Address.java"

def besu_registry(root, fork):
    """Every address `populateFor<fork>` puts in the registry, following the
    call chain (populateForCancun -> populateForIstanbul -> ...)."""
    reg, adr = root / BESU_REGISTRY, root / BESU_ADDRESS
    if not reg.exists() or not adr.exists():
        raise ExtractError(f"{root.name} is not a Besu tree")
    names = {m.group(1): int(m.group(2), 16) for m in re.finditer(
        r"public static final Address (\w+) = Address\.precompiled\((0x[0-9a-fA-F]+)\)",
        adr.read_text(errors="replace"))}
    s, out, todo, seen = reg.read_text(errors="replace"), set(), [fork], set()
    while todo:
        f = todo.pop()
        if f in seen: continue
        seen.add(f)
        b = block(s, f"static void populateFor{f}(", "\n  }")
        if not b: raise ExtractError(f"Besu has no populateFor{f}")
        for m in re.finditer(r"registry\.put\(\s*(?:Address\.)?(\w+)", b):
            if m.group(1) in names: out.add(names[m.group(1)])
        todo += re.findall(r"populateFor(\w+)\(registry", b)
    return out

BESU_FORKS = ["Frontier", "Homestead", "Byzantium", "Constantinople", "Istanbul",
              "Berlin", "London", "Shanghai", "Cancun", "Prague", "Osaka"]

def besu_genesis_fork(cfg):
    """Newest fork the genesis file activates. Besu's built-in chain files carry
    `<fork>Block` / `<fork>Time` keys, so the ladder is in the tree, not in a note."""
    live = None
    for f in BESU_FORKS:
        if any(k.lower() in (f.lower() + "block", f.lower() + "time") for k in cfg):
            live = f
    if live is None: raise ExtractError("genesis activates no known fork")
    return live

# ---- rust -----------------------------------------------------------------
def rust_prod(p):
    """A .rs file with its inline `#[cfg(test)] mod tests` cut off. Every reth
    fork keeps its precompile-override tests next to the code that does not
    override anything; counting those as overrides would fail every check."""
    s = p.read_text(errors="replace")
    i = s.find("#[cfg(test)]")
    return s[:i] if i >= 0 else s

def no_local_override(src, stock, mutators):
    """Assert a vendored-EVM client leaves the upstream precompile table alone:
    `stock` (the upstream constructor) is called, and no `mutators` token appears
    in production code anywhere except on that same line.

    This is the whole extractor for a client that adds nothing. It cannot see
    what upstream's table CONTAINS — that lives in a crate, not in the clone —
    so it verifies the only thing the clone can answer: that nothing here
    changes it. When that stops being true the assertion fails loudly rather
    than the address set quietly staying right for the wrong reason."""
    hits = []
    for f in sorted(src.rglob("*.rs")):
        for n, line in enumerate(rust_prod(f).splitlines(), 1):
            if stock in line: hits.append(("stock", f, n))
            elif any(m in line for m in mutators): hits.append(("override", f, n))
    if not any(k == "stock" for k, _, _ in hits):
        raise ExtractError(f"upstream constructor `{stock}` is gone — this client "
                           f"no longer builds its precompiles from the stock table")
    bad = [f"{f.relative_to(src)}:{n}" for k, f, n in hits if k == "override"]
    if bad:
        raise ExtractError("local precompile override in production code: "
                           + ", ".join(bad[:4]))

# ---- c# / nethermind ------------------------------------------------------
def cs_ladder(d):
    """Nethermind names its fork files `NN_Name.cs`, so the ladder order is in
    the filenames. -> [(NN, name, path)], oldest first."""
    out = []
    for p in sorted(d.glob("*.cs")):
        n, _, rest = p.name.partition("_")
        if n.isdigit() and rest: out.append((int(n), rest[:-3], p))
    return out

def cs_flags(ladders, upto):
    """EIP flags in force at rung `upto`, applying each fork's `spec.IsEipNEnabled`
    deltas in ladder order. A chain ladder (GnosisForks) is applied after the
    mainnet delta at the same rung, which is the order NamedGnosisReleaseSpec
    itself uses: `base.Apply(spec)` first, then the chain's overrides."""
    flags, steps = {}, []
    for rank, d in enumerate(ladders):
        steps += [(n, rank, p) for n, _, p in cs_ladder(d) if n <= upto]
    for _, _, p in sorted(steps, key=lambda t: (t[0], t[1])):
        for m in re.finditer(r"spec\.(Is\w+Enabled)\s*=\s*(true|false)",
                             p.read_text(errors="replace")):
            flags[m.group(1)] = m.group(2) == "true"
    return flags

def cs_eval(expr, flags):
    """Evaluate a C# boolean guard over those flags. The guards in
    BuildPrecompilesCache are flag names joined by && / ||; anything richer is
    refused rather than guessed at."""
    e = re.sub(r"\b(Is\w+)\b", lambda m: str(bool(flags.get(m.group(1)))), expr)
    e = e.replace("&&", "and").replace("||", "or")
    if not re.fullmatch(r"[\s()]*(True|False)([\s()]*(and|or)[\s()]*(True|False))*[\s()]*", e):
        raise ExtractError(f"unparsed precompile guard: {expr!r}")
    return eval(e, {"__builtins__": {}}, {})

# ---- per-chain extractors: return the LIVE precompile address set ----------
def ex_ethereum():
    return go_addrs(block(text("ethereum", "core/vm/contracts.go"),
                          "var PrecompiledContractsOsaka = "))
def ex_opstack():
    return go_addrs(block(text("op-stack", "core/vm/contracts.go"),
                          "var PrecompiledContractsJovian = "))
def ex_bnb():
    """The map the client selects at its newest fork, read from the switch. Naming
    Osaka here kept this checking Osaka's map for two weeks after Pasteur replaced
    it. Pasteur leaves 0x64/0x65 IN the map as `*Deprecated` stubs that return
    errors.New("deprecated") — tombstoned, the same shape as Scroll's `*Disabled`."""
    e, _ = geth_active(text("bnb", "core/vm/contracts.go"))
    return Found(e, {a for a, t in e.items() if t.endswith("Deprecated")})
def consts(s):
    """name -> int for `var Foo = common.BytesToAddress(...)` / HexToAddress(...)."""
    out = {}
    for m in re.finditer(r"(\w+)\s*=\s*common\.(?:Bytes|Hex)ToAddress\(([^\n]*?)\)\s*$",
                         s, re.M):
        a = go_addrs(m.group(0))          # feed the whole match, not a reconstruction
        if a: out[m.group(1)] = next(iter(a))
    return out

def resolve(blk, names):
    """Addresses in a map literal, whether written as literals or named constants."""
    a = go_addrs(blk)
    for n, v in names.items():
        if re.search(rf"\b{re.escape(n)}\s*:", blk): a.add(v)
    return a

def ex_avalanche_c():
    # avalanchego since the 2026-11-23 re-pin: coreth's surviving params live under
    # graft/coreth, and Warp's address moved from module.go to contract.go.
    # v1.15.4 folded graft/coreth/params into vms/evm/imp/cchain/cparams; the map is
    # now unexported and 0x0100 is a BytesToAddress literal rather than a named const.
    s = text("avalanche-c", "vms/evm/imp/cchain/cparams/rules.go")
    if s:
        granite = block(s, "precompiledContractsGranite = ")
    else:
        s = text("avalanche-c", "graft/coreth/params/hooks_libevm.go")
        granite = block(s, "var PrecompiledContractsGranite = ")
    na = text("avalanche-c", "graft/coreth/nativeasset/contract.go")
    names = consts(s) | consts(na)
    for nm, hexs in re.findall(r"(\w+)\s*=\s*common\.BytesToAddress\(\[\]byte\{([0-9a-fx, ]+)\}\)", s):
        names.setdefault(nm, int("".join("%02x" % int(x, 16) for x in hexs.replace(" ", "").split(",")), 16))
    a = resolve(granite, names)
    a |= go_addrs(na)
    a |= go_addrs(text("avalanche-c", "graft/coreth/precompile/contracts/warp/contract.go"))
    # the three native-asset addresses are still IN the live map, mapped to
    # `DeprecatedContract`, whose Run does nothing but return ErrExecutionReverted.
    # Reading only the addresses made a burned address look like a working one.
    dead = {addr for addr, impl in go_named_entries(granite, names).items()
            if impl == "DeprecatedContract"}
    return Found({x for x in a if x > 0xff or x in MAINNET_STD}, dead)

def ex_avalanche_subnet():
    # avalanchego since the 2026-11-23 re-pin: subnet-evm is the graft/subnet-evm subtree.
    g = "graft/subnet-evm/"
    s = text("avalanche-subnet", g + "params/hooks_libevm.go")
    a = resolve(block(s, "var PrecompiledContractsGranite = "), consts(s))
    p = repo("avalanche-subnet")
    if p:
        for m in (p / "graft" / "subnet-evm" / "precompile" / "contracts").glob("*/module.go"):
            a |= go_addrs(m.read_text())
    return a
def ex_tron():
    s = text("tron", "actuator/src/main/java/org/tron/core/vm/PrecompiledContracts.java")
    return {int(m.group(2), 16) for m in
            re.finditer(r"(\w+Addr)\s*=\s*new DataWord\(\s*\"([0-9a-fA-F]{64})\"\s*\)", s)}
def ex_worldchain():
    return set()   # runs stock OP Stack execution; no precompiles of its own
def ex_optimism():
    return set()   # adds nothing; evidence is op-stack's
def ex_arbitrum():
    return go_addrs(text("arbitrum", "go-ethereum/core/types/arbitrum_signer.go"))
def ex_polygon():
    return go_addrs(block(text("polygon", "core/vm/contracts.go"),
                          "var PrecompiledContractsChicago = "))
def ex_opbnb():
    # this client stops at Fjord — that IS its live set
    return go_addrs(block(text("opbnb", "core/vm/contracts.go"),
                          "var PrecompiledContractsFjord = "))
def ex_base():
    """Rust: `pub const ADDRESS: Address = address!("..")`. The B-20 dynamic range is
    a predicate, not an address, so it is deliberately not enumerated here.

    TWO DIRECTORIES, not one: v1.4.2 split the EIP-8130 code into a shared
    `crates/common/eip8130` crate, and the NonceManager address literal went with it
    while its precompile wrapper kept only an alias (`pub const ADDRESS:
    Address = NonceManagerSlots::ADDRESS`). Scanning the precompiles crate alone
    reported 0x8130..aa01 as MISSING even though it is both declared and live.

    v1.7.0 deleted the EIP-8130 crate for EIP-8430: the NonceManager literal now
    lives in `crates/common/base-tx`, and the Activation registry's address is a
    crate-level `ACTIVATION_REGISTRY_ADDRESS` in `crates/common/precompile-abi`,
    written across two lines."""
    p = repo("base", {"client": {"repo": "https://github.com/base/base"}})
    out = set()
    if p:
        roots = [p / "crates" / "common" / "precompiles" / "src",
                 p / "crates" / "common" / "eip8130" / "src",
                 p / "crates" / "common" / "base-tx" / "src",
                 p / "crates" / "common" / "precompile-abi" / "src"]
        for root in roots:
            if not root.is_dir():
                continue
            for f in root.rglob("*.rs"):
                for m in re.finditer(r'pub const (?:ADDRESS|ACTIVATION_REGISTRY_ADDRESS): Address =\s*address!\("(0x)?([0-9a-fA-F]{40})"\)',
                                     f.read_text(errors="replace")):
                    out.add(int(m.group(2), 16))
    return out

# --- geth forks that keep their own fork ladder in core/vm/contracts.go -----
def ex_mantle():
    """op-geth fork. The live map is an ALIAS (`MantleArsia = MantleLimb`), which
    is why go_map follows aliases rather than taking the cited name literally."""
    e, _ = geth_active(text("mantle", "core/vm/contracts.go"))
    return set(e)

def ex_celo():
    """op-geth fork. Celo's own map is a SECOND registry (`PrecompiledCeloContracts*`,
    a different value type) consulted only after the ethereum/OP map misses, so it
    cannot shadow a mainnet address — but it is still live, and both are the set."""
    s = text("celo", "core/vm/contracts.go")
    e, _ = geth_active(s)
    cel2 = text("celo", "core/vm/celo_contracts.go")
    return set(e) | resolve(go_map(s, "PrecompiledCeloContractsCel2"), consts(cel2))

def ex_scroll():
    """l2geth fork. 0x03 and 0x09 are IN the live map, as `*Disabled` stubs: the
    address answers, the call burns the gas and errors. That is `tombstoned`, not
    absent, and only the implementation type says so."""
    e, _ = geth_active(text("scroll", "core/vm/contracts.go"))
    return Found(e, {a for a, t in e.items() if t.endswith("Disabled")})

def ex_sei():
    """Two clones: the vendored geth fork supplies the base map (its ladder tops
    out at Prague — no Osaka arm, hence no 0x0100 from the base), and sei-chain
    supplies thirteen Cosmos-module precompiles, installed by
    ActivePrecompiledContracts only where the base map has no entry."""
    g = (companion("sei", "go-ethereum") / "core/vm/contracts.go").read_text(errors="replace")
    e, _ = geth_active(g)
    s = text("sei", "precompiles/setup.go")
    names, retired_pkgs, pkg_of = {}, set(), {}
    for f in sorted((repo("sei") / "precompiles").glob("*/*.go")):
        if f.name.endswith("_test.go"): continue
        t = f.read_text(errors="replace")
        for m in re.finditer(r'(\w+Address)\s*=\s*"(0x[0-9a-fA-F]{40})"', t):
            names[m.group(1)] = int(m.group(2), 16)
            pkg_of[m.group(1)] = f.parent.name
        # v6.8 retired three precompiles in place: the address stays registered,
        # every method reverts with a fixed Err<Name>PrecompileRetired reason.
        if re.search(r"\bErr\w*PrecompileRetired\s*=\s*errors\.New\(", t):
            retired_pkgs.add(f.parent.name)
    regd = [m for m in re.findall(r"ecommon\.HexToAddress\(\w+\.(\w+)\)",
                                  block(s, "func GetCustomPrecompiles(", "\n}")) if m in names]
    custom = {names[m] for m in regd}
    if not custom: raise ExtractError("sei: GetCustomPrecompiles resolved to nothing")
    dead = {names[m] for m in regd if pkg_of[m] in retired_pkgs}
    return Found(set(e) | custom, dead)

# --- vendored EVMs that override nothing -----------------------------------
def ex_berachain():
    """bera-reth builds its precompiles with the stock revm constructor and never
    touches the result, so the live set IS upstream's at the configured spec. The
    table is in the revm crate, not in this clone; what the clone can prove is
    that nothing here changes it, and that is what this asserts."""
    src = repo("berachain") / "src"
    no_local_override(src, "PrecompilesMap::from_static(Precompiles::new(",
                      ("precompiles_mut(", "apply_precompile", "PrecompilesMap::new"))
    return set(MAINNET_STD)

def ex_linea():
    """Linea's execution client is stock Besu (cloned as a companion at the pinned
    commit); the monorepo holds no precompile of its own. The divergence is not in
    the registry at all — it is the per-block trace limit, and a limit of ZERO makes
    a call to that precompile unincludable in any block. So the registry gives the
    addresses and trace-limits.mainnet.toml gives which of them are dead."""
    besu = companion("linea", "besu")
    cfg = json.loads((besu / "config/src/main/resources/linea-mainnet.json")
                     .read_text())["config"]
    addrs = besu_registry(besu, besu_genesis_fork(cfg))
    limits = text("linea", "linea-besu/package/linea-besu/config/trace-limits.mainnet.toml")
    if not limits: raise ExtractError("linea: no mainnet trace-limit file")
    dead = set()
    for key, a in LINEA_LIMIT.items():
        m = re.search(rf"^{key}\s*=\s*(\d+)", limits, re.M)
        if m and int(m.group(1)) == 0: dead.add(a)
    return Found(addrs, dead)

# One per address: the limit that counts CALLS to it. Zero means no block can
# contain a call to that precompile. Secondary limits (rounds, miller loops,
# LARGE_MODEXP) cap throughput within a call and are deliberately not here.
LINEA_LIMIT = {
    "PRECOMPILE_ECRECOVER_EFFECTIVE_CALLS": 0x01, "PRECOMPILE_SHA2_BLOCKS": 0x02,
    "PRECOMPILE_RIPEMD_BLOCKS": 0x03, "PRECOMPILE_MODEXP_EFFECTIVE_CALLS": 0x05,
    "PRECOMPILE_ECADD_EFFECTIVE_CALLS": 0x06, "PRECOMPILE_ECMUL_EFFECTIVE_CALLS": 0x07,
    "PRECOMPILE_ECPAIRING_FINAL_EXPONENTIATIONS": 0x08,
    "PRECOMPILE_BLAKE_EFFECTIVE_CALLS": 0x09,
    "PRECOMPILE_BLS_POINT_EVALUATION_EFFECTIVE_CALLS": 0x0a,
    "PRECOMPILE_BLS_G1_ADD_EFFECTIVE_CALLS": 0x0b,
    "PRECOMPILE_BLS_G1_MSM_EFFECTIVE_CALLS": 0x0c,
    "PRECOMPILE_BLS_G2_ADD_EFFECTIVE_CALLS": 0x0d,
    "PRECOMPILE_BLS_G2_MSM_EFFECTIVE_CALLS": 0x0e,
    "PRECOMPILE_BLS_PAIRING_CHECK_MILLER_LOOPS": 0x0f,
    "PRECOMPILE_BLS_MAP_FP_TO_G1_EFFECTIVE_CALLS": 0x10,
    "PRECOMPILE_BLS_MAP_FP2_TO_G2_EFFECTIVE_CALLS": 0x11,
    "PRECOMPILE_P256_VERIFY_EFFECTIVE_CALLS": 0x100,
}

def ex_hedera():
    """Java. Hedera's EVM is Besu-the-library, so the base map is one call:
    V0xxModule.providePrecompileContractRegistry populates the registry from
    MainnetPrecompiledContracts and adds nothing. Which module is live comes from
    the `evm.version` default, and the fork's membership from Besu itself — the
    clone next door at chains/linea/repos/besu, since hedera consumes Besu as a
    Maven artifact and has no Besu tree of its own.

    Two rungs of that are assertions rather than readings: the borrowed Besu is a
    different version from the pinned one (checked, below), and a change to
    populateForCancun's membership there would land here as drift to investigate.
    That is the intended failure mode. Everything ABOVE 0x0a on this chain is the
    system-account sink, which is a predicate, not an address list, and is carried
    as precompiles.dynamic_range."""
    cfg = text("hedera", "hedera-node/hedera-config/src/main/java/com/hedera/node/"
                         "config/data/ContractsConfig.java")
    m = re.search(r'ConfigProperty\(value = "evm\.version", defaultValue = "v(\d+)\.(\d+)"', cfg)
    if not m: raise ExtractError("hedera: no evm.version default in ContractsConfig")
    ver = f"v{int(m.group(1)):01d}{int(m.group(2)):02d}"
    mod = text("hedera", f"hedera-node/hedera-smart-contract-service-impl/src/main/java/"
                         f"com/hedera/node/app/service/contract/impl/exec/{ver}/"
                         f"{ver.upper()}Module.java")
    body = block(mod, "static PrecompileContractRegistry providePrecompileContractRegistry(",
                 "\n    }")
    if not body: raise ExtractError(f"hedera: no registry provider in {ver.upper()}Module")
    forks = re.findall(r"MainnetPrecompiledContracts\.populateFor(\w+)\(", body)
    extra = re.findall(r"\.put\(\s*(\w+)", body)
    if len(forks) != 1 or extra:
        raise ExtractError(f"hedera: {ver.upper()}Module no longer populates from one "
                           f"Besu fork alone (forks={forks}, puts={extra})")
    pin = text("hedera", "hiero-dependency-versions/build.gradle.kts")
    if not re.search(r'val besu = "[\d.]+"', pin):
        raise ExtractError("hedera: no Besu version pin to check the borrowed tree against")
    return besu_registry(companion("linea", "besu"), forks[0])

def sys_hedera():
    """Hedera's system contracts (HTS, exchange rate, PRNG, HAS, HSS, CLPR and its
    verifiers) are not in the Besu registry. They are one Dagger-provided map,
    ProcessorModule.provideHederaSystemContracts, which every V0xxModule hands to
    CustomMessageCallProcessor unfiltered, so that map is the set the chain dispatches.

    Its keys are constant names. They resolve against `public static final String`
    declarations only: AbstractNativeSystemContract has private byte[] constants with
    the same names, and `0x16C` is written in upper case. A name that resolves to more
    than one value is an error rather than a guess. The CLPR entries are in the map but
    halt unless `clpr.enabled` is set, which is why the row records them `pending`."""
    pm = text("hedera", "hedera-node/hedera-smart-contract-service-impl/src/main/java/com/"
                        "hedera/node/app/service/contract/impl/exec/processors/ProcessorModule.java")
    body = block(pm, "static Map<Address, HederaSystemContract> provideHederaSystemContracts(",
                 "\n    }")
    if not body: raise ExtractError("hedera: no provideHederaSystemContracts in ProcessorModule")
    names = re.findall(r"entry\(\s*Address\.fromHexString\((\w+)\)", body)
    if not names or len(names) != body.count("entry("):
        raise ExtractError(f"hedera: system contract map has {body.count('entry(')} entries, "
                           f"{len(names)} keyed by a constant name")
    want, values = set(names), {}
    for f in sorted((repo("hedera") / "hedera-node").rglob("*.java")):
        if "/src/test/" in f.as_posix(): continue
        s = f.read_text(errors="replace")
        for m in re.finditer(r'public static final String (\w+) = "(0x[0-9a-fA-F]+)"', s):
            if m.group(1) in want: values.setdefault(m.group(1), set()).add(int(m.group(2), 16))
    out = set()
    for n in want:
        v = values.get(n, set())
        if len(v) != 1: raise ExtractError(f"hedera: system contract key {n} resolves to {sorted(v)}")
        out |= v
    return out

# --- reimplementations -----------------------------------------------------
def ex_monad():
    """C++. `resolve_precompile` is a chain of CASE(addr, ...) macros under
    `if constexpr` revision gates, and `is_precompile` adds the two Monad
    contracts. Every gate in resolve_precompile is satisfied at the live
    revision (Monad is past Prague-equivalent and has EIP-7951), so the CASE
    list is the set; the two Monad addresses are gated on MONAD_FOUR and
    MONAD_NINE, both live, and resolve from `constexpr Address X{0x....}`."""
    r = repo("monad")
    eth = block((r / "category/execution/ethereum/precompiles.cpp").read_text(errors="replace"),
                "std::optional<PrecompiledContract> resolve_precompile(", "\n}")
    addrs = {int(m, 16) for m in re.findall(r"CASE\((0x[0-9a-fA-F]+),", eth)}
    if not addrs: raise ExtractError("monad: resolve_precompile has no CASE arms")
    mon = block((r / "category/execution/monad/monad_precompiles.cpp").read_text(errors="replace"),
                "bool is_precompile(", "\n}")
    names = {}
    for f in sorted(r.rglob("*.hpp")):
        # both spellings occur: `Address STAKING_CA{0x1000}` and
        # `Address RESERVE_BALANCE_CA = Address{0x1001}`
        for m in re.finditer(r"inline constexpr Address (\w+)\s*(?:=\s*Address)?\{(0x[0-9a-fA-F]+)\}",
                             f.read_text(errors="replace")):
            names[m.group(1)] = int(m.group(2), 16)
    for n in re.findall(r"address == (?:\w+::)?(\w+)", mon):
        if n in names: addrs.add(names[n])
    return addrs

def ex_zksync_era():
    """EraVM has no precompile map: the "precompiles" are Yul contracts DEPLOYED
    at those addresses by genesis. SYSTEM_CONTRACT_LIST is that genesis list, and
    the `precompiles/` source directory is what separates a precompile from an
    ordinary system contract in it. Addresses are H160 byte arrays, not literals.

    Nothing here reports the tombstoned 0x03/0x09/0x0a-0x11: those are absent by
    an ADDRESS-SPACE rule (kernel-space, below 2^16, with no deployed code), which
    is a predicate over the complement of this list rather than an entry in it."""
    r = repo("zksync-era")
    lst = block((r / "core/lib/types/src/system_contracts.rs").read_text(errors="replace"),
                "static SYSTEM_CONTRACT_LIST", "\n];")
    consts = {}
    for f in sorted((r / "core/lib/constants/src").glob("*.rs")):
        for m in re.finditer(r"pub const (\w+): Address = H160\(\[([^\]]*)\]\)",
                             f.read_text(errors="replace")):
            b = re.findall(r"0x[0-9a-fA-F]{2}", m.group(2))
            if len(b) == 20: consts[m.group(1)] = int("".join(x[2:] for x in b), 16)
    out = set()
    for path, name, addr in re.findall(
            r'\(\s*"([^"]*)",\s*\n\s*"(\w+)",\s*\n\s*(\w+),', lst):
        if path == "precompiles/" and addr in consts: out.add(consts[addr])
    if not out: raise ExtractError("zksync-era: no precompiles/ entries in SYSTEM_CONTRACT_LIST")
    return out

def ex_gnosis():
    """C#. Nethermind separates the IMPLEMENTATION map (EthereumPrecompileProvider,
    every precompile it can run) from the ACTIVE set (ReleaseSpec.BuildPrecompilesCache,
    gated per EIP), and only the second is this chain's answer — so both are read
    and intersected. The EIP flags come from walking the fork ladder to the newest
    rung GnosisSpecProvider actually schedules; the file-name prefixes ARE the
    ladder order.

    Limit: a fork at the head of the schedule that has not yet activated on
    mainnet would be counted. Gnosis's newest scheduled rung is Osaka, timestamped
    2026-04-14 and long since live."""
    n = repo("gnosis") / "src/Nethermind"
    impl = (n / "Nethermind.Blockchain/EthereumPrecompileProvider.cs").read_text(errors="replace")
    # `AddressAsKey X = Address.FromNumber(n)` through 2.2.x, `Address X = Precompile(n)` at 2.3.0
    addrs = {m.group(1): int(m.group(2), 0) for m in re.finditer(
        r"public static readonly (?:AddressAsKey|Address) (\w+) = (?:Address\.FromNumber|Precompile)\(([\dxa-fA-F]+)\)",
        (n / "Nethermind.Core/Precompiles/PrecompiledAddresses.cs").read_text(errors="replace"))}
    names = {}
    # TWO DIRECTORIES: Nethermind 2.x left most precompiles in `Nethermind.Evm.Precompiles`
    # but moved IdentityPrecompile (0x04) into `Nethermind.Evm/Precompiles`. Scanning only
    # the first dropped a Frontier precompile out of the active set and reported it as a
    # base-map mismatch, which is the one way this extractor can be wrong and look right.
    # 2.3.0 split each precompile into a partial class with build-variant files (`X.std.cs`,
    # `X.zkevm.cs`, some under `std/`), each declaring Address either as `{ get; } =` or
    # `=> field ??=`. So key on the declared class name, not the file stem, and walk
    # subdirectories.
    for d in ("Nethermind.Evm.Precompiles", "Nethermind.Evm/Precompiles"):
        for f in sorted((n / d).rglob("*.cs")):
            t = f.read_text(errors="replace")
            c = re.search(r"\bclass (\w+)", t)
            m = re.search(r"public static Address Address (?:\{ get; \} =|=> field \?\?=) Address\.FromNumber\(([\dxa-fA-F]+)\)", t)
            if m and c: names.setdefault(c.group(1), int(m.group(1), 0))
            # or by reference into the shared table (IdentityPrecompile at 2.3.0)
            r = re.search(r"public static Address Address (?:\{ get; \} =|=> field \?\?=) PrecompiledAddresses\.(\w+);", t)
            if r and c and r.group(1) in addrs: names.setdefault(c.group(1), addrs[r.group(1)])
    runnable = {names[c] for c in re.findall(r"\[(\w+)\.Address\]", impl) if c in names}
    if not runnable: raise ExtractError("gnosis: EthereumPrecompileProvider resolved to nothing")

    spec = (n / "Nethermind.Specs/GnosisSpecProvider.cs").read_text(errors="replace")
    # `[T] = X.Instance` through 2.2.x; 2.3.0 writes Prague/Osaka as `[T] = new X { ... }`.
    # Missing the second form would silently pick Cancun as the newest rung.
    sched = re.findall(r"\]\s*=\s*(?:new\s+(\w+)|(\w+)\.Instance)", block(spec, "new ForkSchedule", "\n        },"))
    sched = [a or b for a, b in sched]
    if not sched: raise ExtractError("gnosis: no fork schedule")
    gf = n / "Nethermind.Specs/GnosisForks"
    rung = next((i for i, name, _ in cs_ladder(gf) if name == sched[-1]), None)
    if rung is None: raise ExtractError(f"gnosis: {sched[-1]} is not on the ladder")
    flags = cs_flags([n / "Nethermind.Specs/Forks", gf], rung)

    # `AddressAsKey X = Address.FromNumber(n)` through 2.2.x, `Address X = Precompile(n)` at 2.3.0
    body = block((n / "Nethermind.Specs/ReleaseSpec.cs").read_text(errors="replace"),
                 "public virtual FrozenSet<AddressAsKey> BuildPrecompilesCache()", "\n    }")
    def named(t): return {addrs[x] for x in re.findall(r"PrecompiledAddresses\.(\w+)", t) if x in addrs}
    active = named(block(body, "cache =", "];"))
    for m in re.finditer(r"if \(([^)]+)\)\s*(\{[^{}]*\}|[^\n]*)", body):
        if cs_eval(m.group(1), flags): active |= named(m.group(2))
    if not active: raise ExtractError("gnosis: BuildPrecompilesCache resolved to nothing")
    return active & runnable

# --- op-geth forks that never advanced the precompile ladder ---------------
def ex_blast():
    """op-geth fork, and the map that matters is the OLD one. blast-geth carries a
    modern params/config.go (Prague, Osaka, BPO) over a geth-1.13 core/vm/contracts.go
    whose ActivePrecompiles has no Prague or Osaka case, so
    PrecompiledContractsCancun IS the live set. The 0x0100 entry in it is Blast's own
    state-writing `blast` precompile, not P256VERIFY.

    Raises if a Prague/Osaka rung ever appears, because at that moment the Cancun map
    stops being the answer and every base-map claim on the row goes stale."""
    s = text("blast", "blast-geth/core/vm/contracts.go")
    if not s: raise ExtractError("blast: blast-geth/core/vm/contracts.go not found")
    body = block(s, "func ActivePrecompiles(rules params.Rules)")
    if "rules.IsPrague" in body or "rules.IsOsaka" in body:
        raise ExtractError("blast: ActivePrecompiles gained a Prague/Osaka rung — "
                           "PrecompiledContractsCancun is no longer the live set")
    a = go_addrs(block(s, "var PrecompiledContractsCancun = "))
    if not a: raise ExtractError("blast: no PrecompiledContractsCancun literal")
    return a


# --- java / rskj -----------------------------------------------------------
def rsk_heights(p):
    """fork name -> mainnet activation height, and rule -> height overrides, from
    config/main.conf. -1 means never."""
    cfg = (p / "rskj-core/src/main/resources/config/main.conf").read_text(errors="replace")
    heights = {k: int(v) for k, v in re.findall(
        r"(\w+)\s*=\s*(-?\d+)", block(cfg, "hardforkActivationHeights = {", "\n    }"))}
    over = {k.lower(): int(v) for k, v in re.findall(
        r"(\w+)\s*=\s*(-?\d+)", block(cfg, "consensusRules = {", "\n    }"))}
    if not heights: raise ExtractError("rootstock: no hardforkActivationHeights in main.conf")
    return heights, over


def ex_rootstock():
    """Java, and the live set is a function of TWO config files rather than of a map
    literal. `getContractForAddress` answers unconditionally for GENESIS_ADDRESSES
    and conditionally for CONSENSUS_ENABLED_ADDRESSES, each gated on a ConsensusRule;
    reference.conf maps a rule to a FORK NAME, config/main.conf maps a fork name to a
    mainnet BLOCK HEIGHT, and main.conf may additionally pin one rule to a height of
    its own. A height of -1 means never, which is how RSKIP144 (parallel execution)
    stays out of this set despite being fully implemented in the tree."""
    p = repo("rootstock")
    if p is None: raise ExtractError("rootstock: no clone")
    src = (p / "rskj-core/src/main/java/org/ethereum/vm/PrecompiledContracts.java"
           ).read_text(errors="replace")
    addr = {f"{m.group(1)}_ADDR": int(m.group(2), 16) for m in re.finditer(
        r'public static final String (\w+)_ADDR_STR = "([0-9a-fA-F]{40})"', src)}
    if not addr: raise ExtractError("rootstock: no *_ADDR_STR constants")

    genesis = [n for n in re.findall(r"(\w+_ADDR)\b",
                                     block(src, "GENESIS_ADDRESSES", "));"))]
    if not genesis: raise ExtractError("rootstock: GENESIS_ADDRESSES did not parse")
    gated = re.findall(r"SimpleEntry<>\((\w+_ADDR),\s*ConsensusRule\.(RSKIP\d+)\)",
                       block(src, "CONSENSUS_ENABLED_ADDRESSES", "\n    );"))
    if not gated: raise ExtractError("rootstock: CONSENSUS_ENABLED_ADDRESSES did not parse")

    ref = (p / "rskj-core/src/main/resources/reference.conf").read_text(errors="replace")
    rule_fork = {k.lower(): v for k, v in re.findall(
        r"(\w+)\s*=\s*([A-Za-z]\w*)", block(ref, "consensusRules = {", "\n        }"))}
    heights, over = rsk_heights(p)

    def live(rule):
        r = rule.lower()
        h = over.get(r)
        if h is None:
            h = heights.get(rule_fork.get(r, ""))
        return h is not None and h >= 0

    out = {addr[n] for n in genesis if n in addr}
    out |= {addr[n] for n, rule in gated if n in addr and live(rule)}
    if not out: raise ExtractError("rootstock: resolved to no live precompiles")
    return out


# --- geth forks that append a consensus-engine set to the fork ladder -------
def ex_core():
    """BSC fork. ActivePrecompiles selects PrecompiledContractsPrague (the newest
    rung CoreChainConfig reaches — there is no Osaka time) and then APPENDS the two
    Satoshi maps when rules.IsSatoshi, which holds on every Core network because
    CoreChainConfig sets a Satoshi block. The live set is the union of the three."""
    s = text("core", "core/vm/contracts.go")
    if not s: raise ExtractError("core: core/vm/contracts.go not found")
    a = go_addrs(block(s, "var PrecompiledContractsPrague = "))
    if not a: raise ExtractError("core: no PrecompiledContractsPrague literal")
    for n in ("PrecompiledContractsSatoshiHashPower", "PrecompiledContractsSatoshiPrague"):
        b = block(s, f"var {n} = ")
        if not b: raise ExtractError(f"core: no {n} literal")
        a |= go_addrs(b)
    return a


# --- cosmos: the assertion is that nothing is registered -------------------
def ex_cronos():
    """The three Cronos precompiles are DEFINED and NOT REGISTERED: app/app.go hands
    the EVM keeper an empty `[]evmkeeper.CustomContractFn{}`, and that slice is the
    only registration path in the tree. So the live custom set is empty and the base
    set comes from an unvendored go-ethereum fork (hence EXTERNAL_BASE).

    Returning the empty set is exactly the case the ExtractError docstring warns
    about — so the assertion is enforced instead of implied: if the slice ever stops
    being empty, or the call site disappears, this raises rather than reporting
    `precompiles ok (0 in source)`."""
    r = repo("cronos")
    if r is None: raise ExtractError("cronos: no clone")
    app = (r / "app/app.go").read_text(errors="replace")
    m = re.search(r"\[\]evmkeeper\.CustomContractFn\{([^}]*)\}", app)
    if m is None:
        raise ExtractError("cronos: no []evmkeeper.CustomContractFn{...} in app/app.go — "
                           "the registration site this row rests on has moved")
    if m.group(1).strip():
        raise ExtractError("cronos: CustomContractFn slice is no longer empty: "
                           + " ".join(m.group(1).split())[:90])
    return set()


def ex_zk_stack():
    """The template row shares the zksync-era clone by declaration
    (client.shared_with), so it shares its extraction too. Running the same
    extractor is the point: if the two ever disagreed, the row's claim that Era is
    this template's reference deployment would be false."""
    return ex_zksync_era()


# --- helpers for the second round of extractors ---------------------------------
def row(slug):
    return yaml.safe_load((ROOT / "chains" / slug / "chain.yaml").read_text())

def go_code(s):
    """Go source with whole-line comments removed. Taraxa's live map holds
    `//common.BytesToAddress([]byte{0x0a}): &kzgPointEvaluation{}`; reading that as an
    entry would report a deliberately disabled KZG as a working precompile."""
    return re.sub(r"^\s*//.*$", "", s, flags=re.M)

def rust_addr_consts(*dirs):
    """name -> address for `const NAME: Address = address!("...")`. Test constants are in
    here too and do no harm, because only names found at a registration site are looked up.
    Files are read whole: rust_prod cuts at the first #[cfg(test)], which in tempo's lib.rs
    is a `use` on line 60, ahead of everything that matters."""
    out = {}
    for d in dirs:
        for f in sorted(d.rglob("*.rs")):
            for n, a in re.findall(r'const (\w+): Address =\s*address!\("(?:0x)?([0-9a-fA-F]{40})"\)',
                                   f.read_text(errors="replace")):
                out[n] = int(a, 16)
    return out

def named(names, table, slug):
    """Resolve registration-site names through a constant table. An unresolved name
    raises, because dropping it would report a live precompile as absent."""
    bad = [n for n in names if n not in table]
    if bad: raise ExtractError(f"{slug}: no address constant for {', '.join(sorted(bad))}")
    return {table[n] for n in names}

def substrate_set(s):
    """A Frontier `PrecompilesAt` type: `PrecompileAt<AddressU64<N>, ...>` runs and
    `RemovedPrecompileAt<AddressU64<N>>` is a tombstone. The prefix anchors the match, so
    the `OnlyFrom<AddressU64<2056>>` caller filters inside an entry are not read as
    addresses. N is a literal or a named u64 constant."""
    s = re.sub(r"^\s*//.*$", "", s, flags=re.M)
    names = {n: int(v, 0) for n, v in re.findall(r"const (\w+): u64 = (0x[0-9a-fA-F]+|\d+)", s)}
    live, removed = set(), set()
    for kind, a in re.findall(r"\b(RemovedPrecompileAt|PrecompileAt)<\s*AddressU64<(\w+)>", s):
        v = int(a) if a.isdigit() else names.get(a)
        if v is None: raise ExtractError(f"unresolved precompile address constant {a}")
        (removed if kind == "RemovedPrecompileAt" else live).add(v)
    if not live: raise ExtractError("no PrecompileAt entries")
    return live, removed


# --- geth forks and vendored geth ------------------------------------------------
def ex_kaia():
    """geth-derived, with its own fork ladder. Its three precompiles sit in the same map
    as the base set, moved out of the 0x09-0x0b collision to 0x03fd-0x03ff."""
    # v3.0 moved the maps and ActivePrecompiledContracts from contracts.go to precompiles.go
    s = text("kaia", "blockchain/vm/precompiles.go") or text("kaia", "blockchain/vm/contracts.go")
    m = re.search(r"case rules\.\w+:\s*\n\s*(?:precompiledContracts =|return) (\w+)",
                  block(s, "func ActivePrecompiledContracts(", "\n}"))
    if not m: raise ExtractError("kaia: no fork arm in ActivePrecompiledContracts")
    return go_addrs(go_map(s, m.group(1)))

def ex_taiko():
    """taiko-geth's map is upstream's. What Taiko adds is per-call ZK gas accounting in
    evm.go, which changes the price of a call and not the set of addresses."""
    e, _ = geth_active(text("taiko", "core/vm/contracts.go"))
    return set(e)

def ex_artela():
    """Three clones. artela-evm's ladder tops out at Berlin whatever the row's fork claim
    says, and that Berlin map also holds Artela's 0x64-0x66. AspectCore is not in the map:
    x/evm's keeper recognises it through aspect-core's address."""
    e, _ = geth_active((companion("artela", "artela-evm") / "vm/contracts.go").read_text(errors="replace"))
    core = (companion("artela", "aspect-core") / "types/controller.go").read_text(errors="replace")
    m = re.search(r'aspectCoreAddr = common\.HexToAddress\("(0x[0-9a-fA-F]+)"\)', core)
    if not m: raise ExtractError("artela: no aspectCoreAddr in aspect-core")
    return set(e) | {int(m.group(1), 16)}

def ex_iota_evm():
    """The wasp emulator's chain config stops at Cancun, and the map is the replaced
    iotaledger/go-ethereum's. The config is what selects the rung, so it is asserted
    rather than assumed: a Prague time appearing there must move this row."""
    em = text("iota-evm", "packages/vm/core/evm/emulator/emulator.go")
    if "CancunTime:" not in em: raise ExtractError("iota-evm: emulator config has no CancunTime")
    if "PragueTime:" in em: raise ExtractError("iota-evm: emulator config now sets PragueTime")
    g = (companion("iota-evm", "go-ethereum") / "core/vm/contracts.go").read_text(errors="replace")
    return set(go_map_entries(go_map(g, "PrecompiledContractsCancun")))

def ex_sonic():
    """Tosca's adapter looks membership up in go-ethereum's map for the revision, so the
    base set is the Sonic go-ethereum fork's map at the row's baseline. EvmWriter is the
    entry in `StatePrecompiles`. The row's baseline picks the map, so moving the baseline
    moves this check with it."""
    fork = row("sonic")["baseline_fork"].capitalize()
    g = (companion("sonic", "go-ethereum") / "core/vm/contracts.go").read_text(errors="replace")
    a = set(go_map_entries(go_map(g, f"PrecompiledContracts{fork}")))
    cfg = text("sonic", "opera/vm_config.go")
    b = block(cfg, "StatePrecompiles: map[", "\n\t\t}")
    if "evmwriter.ContractAddress" not in b:
        raise ExtractError("sonic: EvmWriter is no longer in StatePrecompiles")
    w = text("sonic", "opera/contracts/evmwriter/evm_writer.go")
    return a | go_addrs("\n".join(l for l in w.splitlines() if "ContractAddress = " in l))

def ex_taraxa():
    """The first arm of the rules switch in evm.go names the map, and the DPoS and
    slashing contracts are registered on top of it at their hardforks. Comment lines are
    removed first, because KZG at 0x0a is commented out of the live map."""
    t = companion("taraxa", "taraxa-evm")
    evm = (t / "core/vm/evm.go").read_text(errors="replace")
    m = re.search(r"case rules\.\w+:\s*\n\s*self\.precompiles = copyPrecompiles\((\w+)\)", evm)
    if not m: raise ExtractError("taraxa: no fork arm in NewEVM's precompile switch")
    a = set(go_map_entries(block(go_code((t / "core/vm/contracts.go").read_text(errors="replace")),
                                 f"var {m.group(1)} = ")))
    hard = (t / "taraxa/state/state_transition/state_hardforks.go").read_text(errors="replace")
    for name, rel in (("dpos", "dpos/precompiled/dpos_contract.go"),
                      ("slashing", "slashing/precompiled/slashing_contract.go")):
        if f"{name}_contract.Register(" not in hard:
            raise ExtractError(f"taraxa: {name} contract is no longer registered")
        s = (t / "taraxa/state/contracts" / rel).read_text(errors="replace")
        h = re.search(rf'{name}_contract_address = .*FromHex\("(0x[0-9a-fA-F]+)"\)', s)
        if not h: raise ExtractError(f"taraxa: no {name}_contract_address")
        a.add(int(h.group(1), 16))
    return a

def ex_polygon_zkevm():
    """Dead chain, frozen tree. Elderberry is the last map it ran, because Durian never
    activated. Every entry carries an `enabled:` flag and `false` is a tombstone, the one
    thing the address list cannot show."""
    b = block(text("polygon-zkevm", "core/vm/contracts_zkevm.go"),
              "var PrecompiledContractsForkID8Elderberry = ")
    if not b: raise ExtractError("polygon-zkevm: no Elderberry map")
    live, dead = set(), set()
    for line in b.splitlines():
        a = go_addrs(line)
        if a: (dead if "enabled: false" in line else live).update(a)
    return Found(live | dead, dead)

# --- coreth and cosmos ------------------------------------------------------------
def ex_flare():
    """coreth, vendored under avalanchego/graft. Same shape as avalanche-c: the Granite
    map holds P256VERIFY and the three burned native-asset addresses as
    `DeprecatedContract`, Warp and (from Helicon) the P-chain gateway register
    themselves as modules, and the base comes from libevm."""
    p = "avalanchego/graft/coreth/"
    s, na = text("flare", p + "params/hooks_libevm.go"), text("flare", p + "nativeasset/contract.go")
    names = consts(s) | consts(na)
    g = block(s, "var PrecompiledContractsGranite = ")
    if not g: raise ExtractError("flare: no Granite map")
    # Warp and the P-chain gateway are dispatched by `RulesExtra.PrecompileOverride`
    # (Warp from Durango, the gateway from Helicon). Before AvalancheGo v1.15.3 each
    # registered itself as a module (`module.go`); upstream deleted the module registry,
    # and the address moved to the package's contract.go. The gateway is never in the
    # static Granite map, so reading only that map passed with it undeclared.
    def addr(pkg):
        d = p + "precompile/contracts/" + pkg + "/"
        mod = text("flare", d + "module.go")
        m = re.search(r'ContractAddress = common\.HexToAddress\("(0x[0-9a-fA-F]+)"\)',
                      mod or text("flare", d + "contract.go"))
        if not m: raise ExtractError("flare: no %s address" % pkg)
        if not mod and "addr == " + pkg + ".ContractAddress" not in block(s, "PrecompileOverride("):
            raise ExtractError("flare: %s not dispatched in PrecompileOverride" % pkg)
        return int(m.group(1), 16)
    warp, pcg = addr("warp"), addr("pchaingateway")
    entries = go_named_entries(g, names)
    return Found(set(entries) | {warp, pcg},
                 {a for a, t in entries.items() if t == "DeprecatedContract"})

def ex_cosmos_evm():
    """`DefaultStaticPrecompiles` is the registration: each `With<X>Precompile` installs
    `<X>PrecompileAddress`. A constant with no With call, such as vesting at 0x0803, is
    defined and not installed. The base map is the vendored go-ethereum fork map that
    `With<Fork>Precompiles` copies: Osaka from v0.7.5 / v0.6.6 (which brings P256VERIFY at
    0x0100 and replaced the framework's own RIP-7212 contract), Prague before."""
    d = block(text("cosmos-evm", "precompiles/types/defaults.go"), "func DefaultStaticPrecompiles(", "\n}")
    base = re.search(r"\bWith(Prague|Osaka)Precompiles\(\)", d)
    if not base:
        raise ExtractError("cosmos-evm: the default set starts from neither Prague nor Osaka")
    names = {m.group(1): int(m.group(2), 16) for m in re.finditer(
        r'(\w+)PrecompileAddress\s*=\s*"(0x[0-9a-fA-F]{40})"', text("cosmos-evm", "x/vm/types/precompiles.go"))}
    a = named(re.findall(r"\bWith(\w+?)Precompile\(", d), names, "cosmos-evm")
    g = (companion("cosmos-evm", "go-ethereum") / "core/vm/contracts.go").read_text(errors="replace")
    return a | set(go_map_entries(go_map(g, "PrecompiledContracts" + base.group(1))))

def ex_injective():
    """Mothballed, so this reads the frozen pin. `NewEVM` installs whatever
    `CustomContractFn` returns, and each constructor's package holds its address. The base
    comes from the go-ethereum dependency. 0x68 has no source anywhere and is exempted by
    the mothball rule in main, not by anything here."""
    b = block(text("injective", "injective-chain/app/app.go"), "[]evmkeeper.CustomContractFn{", "\n\t\t},")
    pkgs = re.findall(r"return (\w+)pc\.New", b)
    if not pkgs: raise ExtractError("injective: CustomContractFn list resolved to nothing")
    out, root = set(), repo("injective") / "injective-chain/modules/evm/precompiles"
    for p in pkgs:
        s = "\n".join(f.read_text(errors="replace") for f in sorted((root / p).glob("*.go"))
                      if not f.name.endswith("_test.go"))
        a = go_addrs("\n".join(l for l in s.splitlines() if re.search(r"\w+ContractAddress\s*=", l)))
        if len(a) != 1: raise ExtractError(f"injective: {p}: expected one address, found {len(a)}")
        out |= a
    return out

# --- rust --------------------------------------------------------------------------
def ex_arc():
    """Stock revm table, lookup arms, and CallFrom through the subcall registry rather than
    the map. Only production code is read: `handle_unknown_precompile` and the panicking
    0xdead address are cfg(test)/integration. Zero7 gates CallFrom and is live. An arm
    guarded by `if <x>_enabled(hardfork_flags)` counts only once the fork its helper names
    is active in this row's timeline (v0.9.0's Ed25519 arm waits on Zero9)."""
    r = repo("arc") / "crates"
    pr = r / "precompiles/src"
    b = block((pr / "precompile_provider.rs").read_text(errors="replace"),
              "fn build_precompiles_map(", "\n    }")
    if "Precompiles::new(PrecompileSpecId::from_spec_id(spec))" not in b:
        raise ExtractError("arc: no longer built from the stock revm table")
    sub = block((r / "evm/src/evm.rs").read_text(errors="replace"), "fn build_subcall_registry(", "\n    }")
    arms = re.findall(r"^\s*(\w+_ADDRESS) => Some", b, re.M) + re.findall(r"registry\.register\(\s*(\w+),", sub)
    if not arms: raise ExtractError("arc: no precompile arms found")
    live = {f["name"] for f in row("arc")["forks"]["timeline"] if f.get("status") != "pending"}
    for name, helper in re.findall(r"^\s*(\w+_ADDRESS) if (\w+)\(hardfork_flags\) => Some", b, re.M):
        src = "\n".join(f.read_text(errors="replace") for f in pr.glob("*.rs"))
        m = re.search(r"fn " + helper + r"\([^)]*\)[^{]*\{\s*hardfork_flags\.is_active\(ArcHardfork::(\w+)\)\s*\}", src)
        if not m: raise ExtractError(f"arc: cannot read the fork behind {helper}")
        if m.group(1) in live: arms.append(name)
    return named(arms, rust_addr_consts(pr, r / "pq-precompile/src",
                                       r / "execution-config/src"), "arc")

def ex_rollkit():
    """ev-reth installs its three precompiles with `apply_precompile` in the EVM factory.
    Which are switched on is chainspec config, and the row calls them optional."""
    r = companion("rollkit", "ev-reth") / "crates"
    names = set(re.findall(r"apply_precompile\(&(\w+)", rust_prod(r / "ev-revm/src/factory.rs")))
    if not names: raise ExtractError("rollkit: no apply_precompile sites")
    return named(names, rust_addr_consts(r / "ev-precompiles/src"), "rollkit")

def ex_tempo():
    """`SYSTEM_PRECOMPILES` pairs each fixed address with its activation fork, and
    `is_precompile` reads that table plus the `is_tip20()` predicate. An entry counts only
    if this row's timeline has its fork active, so a pending fork's precompile stays out.
    pathUSD is the first member of the predicate, the only member with a row of its own;
    the rest of the range is `dynamic_range`. Dispatch in `call_tempo` is ungated, so every
    name in the table must also have an arm there."""
    r = repo("tempo") / "crates"
    table = block((r / "contracts/src/precompiles/mod.rs").read_text(errors="replace"),
                  "pub const SYSTEM_PRECOMPILES:", "\n];")
    entries = re.findall(r"\((\w+), TempoHardfork::(\w+)\)", table)
    if not entries: raise ExtractError("tempo: SYSTEM_PRECOMPILES has moved")
    gate = block((r / "primitives/src/address.rs").read_text(errors="replace"),
                 "    fn is_precompile(&self, spec: TempoHardfork) -> bool {", "\n    }")
    if "self.is_tip20()" not in gate or "SYSTEM_PRECOMPILES" not in gate:
        raise ExtractError("tempo: is_precompile no longer reads the table and the TIP-20 predicate")
    calls = block((r / "precompiles/src/lib.rs").read_text(errors="replace"), "fn call_tempo", "\n    }")
    missing = [n for n, _ in entries if n not in calls]
    if missing: raise ExtractError(f"tempo: no call_tempo arm for {', '.join(missing)}")
    live = {f["name"].lower() for f in row("tempo")["forks"]["timeline"] if f.get("status") != "pending"}
    names = {"PATH_USD_ADDRESS"} | {n for n, fork in entries if fork == "Genesis" or fork.lower() in live}
    return named(names, rust_addr_consts(r / "contracts/src/precompiles", r / "hardfork/src"), "tempo")

def ex_conflux():
    """`new_builtin_map` inserts by number, plus the BLS loop and P256VERIFY. Both spaces
    run the same map, differing only at 0x01. P256VERIFY_ADDRESS is re-exported from
    revm_precompile, so its value is not in this tree: the name is the EIP-7951 constant."""
    r = repo("conflux") / "crates/execution/executor/src"
    b = block((r / "machine/mod.rs").read_text(errors="replace"), "fn new_builtin_map(", "\n}")
    a = {int(n) for n in re.findall(r"from_low_u64_be\((\d+)\)", b)}
    if "build_bls12_builtin_map()" in b:
        c = dict(re.findall(r"pub const (\w+_ADDRESS): u64 = (0x[0-9a-fA-F]+);",
                            (r / "builtin/bls12_381/consts.rs").read_text(errors="replace")))
        m = block((r / "builtin/bls12_381/mod.rs").read_text(errors="replace"), "pub fn build_bls12_builtin_map(", "\n}")
        for n in re.findall(r"\b(\w+_ADDRESS)\b", m):
            if n not in c: raise ExtractError(f"conflux: no value for {n}")
            a.add(int(c[n], 16))
    if "from_low_u64_be(P256VERIFY_ADDRESS)" in b: a.add(0x100)
    if not a: raise ExtractError("conflux: new_builtin_map resolved to nothing")
    return a

def ex_megaeth():
    """Starts from op-revm's Isthmus table, whose contents are in a crate, and replaces two
    entries at existing addresses. What the clone can prove is that nothing else is
    extended. `DynPrecompilesBuilder` is an embedder hook with no caller in this tree."""
    s = rust_prod(repo("megaeth") / "crates/mega-evm/src/evm/precompiles.rs")
    b = block(s, "pub fn mini_rex()", "\n}")
    if "op_revm::precompiles::isthmus().clone()" not in b:
        raise ExtractError("megaeth: mini_rex no longer starts from Isthmus")
    ext = re.findall(r"\.extend\(\s*\[([^\]]*)\]", b)
    # v1.7.3+ (revm 40) swapped upstream's OSAKA modexp for its own frozen copy,
    # `modexp::OSAKA_LEGACY`, same address and schedule, so frozen specs keep their semantics.
    if [" ".join(x.split()) for x in ext] not in (
            ["revm::precompile::modexp::OSAKA, kzg_point_evaluation::KZG_POINT_EVALUATION"],
            ["modexp::OSAKA_LEGACY, kzg_point_evaluation::KZG_POINT_EVALUATION"]):
        raise ExtractError(f"megaeth: mini_rex extends something new: {ext}")
    return set(MAINNET_STD)

# --- substrate ---------------------------------------------------------------------
def ex_autonomys():
    live, removed = substrate_set(text("autonomys", "domains/primitives/evm-precompiles/src/lib.rs"))
    return Found(live | removed, removed)

def ex_moonbeam():
    live, removed = substrate_set(text("moonbeam", "runtime/moonbeam/src/precompiles.rs"))
    return Found(live | removed, removed)


EXTRACT = {"ethereum": ex_ethereum, "op-stack": ex_opstack, "bnb": ex_bnb,
           "avalanche-c": ex_avalanche_c, "avalanche-subnet": ex_avalanche_subnet,
           "tron": ex_tron, "worldchain": ex_worldchain, "optimism": ex_optimism,
           "arbitrum": ex_arbitrum, "polygon": ex_polygon, "opbnb": ex_opbnb,
           "base": ex_base,
           "mantle": ex_mantle, "celo": ex_celo, "scroll": ex_scroll, "sei": ex_sei,
           "berachain": ex_berachain, "linea": ex_linea, "hedera": ex_hedera,
           "monad": ex_monad, "zksync-era": ex_zksync_era, "gnosis": ex_gnosis,
           "blast": ex_blast,
           "rootstock": ex_rootstock,
           "core": ex_core,
           "cronos": ex_cronos,
           "zk-stack": ex_zk_stack,
           "arc": ex_arc, "artela": ex_artela, "autonomys": ex_autonomys,
           "conflux": ex_conflux, "cosmos-evm": ex_cosmos_evm, "flare": ex_flare,
           "injective": ex_injective, "iota-evm": ex_iota_evm, "kaia": ex_kaia,
           "megaeth": ex_megaeth, "moonbeam": ex_moonbeam,
           "polygon-zkevm": ex_polygon_zkevm, "rollkit": ex_rollkit, "sonic": ex_sonic,
           "taiko": ex_taiko, "taraxa": ex_taraxa, "tempo": ex_tempo}

# Rows whose system contracts are a dispatch map in source, checked like precompiles.
SYSTEM_EXTRACT = {"hedera": sys_hedera}

# Rows whose clones register no precompile, so there is nothing for an extractor to read.
# Their evidence is live, and a stated reason is more use than a permanent "taken on trust".
NO_REGISTRATION_IN_SOURCE = {
    "plasma": "stock reth; eth_config enumerates the set from the client itself",
    "rise": "rise-node is configuration only; the set is measured live",
}

# A DIRECTORY, not a file list. The hand-maintained list of files failed open the
# same way the extension allowlist did: op-geth declares PostExecTxType = 0x7D in
# core/types/post_exec_tx.go, which was not on the list, so 0x7D was never reported
# UNLISTED and the coverage gap in op-stack's tx_types went unnoticed. Globbing the
# directory means a new type in a new file is caught by default.
TXTYPE_DIRS = {
    "ethereum": "core/types", "bnb": "core/types", "op-stack": "core/types",
    "polygon": "core/types", "opbnb": "core/types",
    "arbitrum": "go-ethereum/core/types",
    "avalanche-c": None, "avalanche-subnet": None, "tron": None, "worldchain": None,
    "optimism": None, "base": None,
    "blast": "blast-geth/core/types",
    # rootstock is Java and has no EIP-2718 envelope at all.
    "rootstock": None,
    "core": "core/types",
    # cronos keeps its transaction types in an unvendored go-ethereum fork.
    "cronos": None,
    # zk-stack has no EIP-2718 envelope of its own; EraVM defines the types.
    "zk-stack": None,
}
def ex_txtypes(slug, chain=None):
    d = TXTYPE_DIRS.get(slug)
    if not d: return set()
    r = repo(slug, chain)
    p = (r / d) if r else None
    if not p or not p.is_dir(): return set()
    out = set()
    for f in sorted(p.glob("*.go")):
        for m in re.finditer(r"TxType\s*=\s*(0x[0-9a-fA-F]+)",
                             f.read_text(errors="replace")):
            out.add(int(m.group(1), 16))
    return out

PROV_SECTIONS = ["precompiles", "tx_types", "system_contracts", "eips",
                 "non_evm_transactions", "system_transactions", "p2p", "proofs",
                 "block_metrics", "pq_tx", "crypto_migration"]


def _asserts_nothing(sec, v):
    """Entries that are exempt from the evidence rule because they make no claim.

    `status: unrecorded` is the general form — SCHEMA.md defines it as "deliberately
    not established". `block_metrics:` needs a second form with the same meaning in
    different clothes: an entry carrying neither `verdict:` nor `observed:` states no
    number, only prose about a cadence nobody could measure, and 13 rows are in that
    position because no endpoint answers for them. Counting those as missing
    citations would put a floor under the `none` bucket that no amount of work could
    remove, which is the precise failure the unrecorded/none split was introduced to
    prevent."""
    if v.get("status") == "unrecorded":
        return True
    return (sec == "block_metrics"
            and v.get("verdict") is None and v.get("observed") is None)

def provenance(c):
    """Tally how each fact in this row is evidenced. The generated tables merge
    source, docs and live probes without distinction (SCHEMA.md, 'Mixing in the
    aggregate tables'), so this counter is the only place the ratio is visible.

    `unrecorded` is counted apart from `none`, and the split is the point. A
    `status: unrecorded` row carries no evidence BY CONSTRUCTION — SCHEMA.md defines
    it as "deliberately not established", recorded so the aggregate tables render `?`
    instead of falling back to `inherited` and silently asserting mainnet equivalence.
    Folding those into `none` made a deliberate declaration indistinguishable from a
    missing citation, so the bucket could never be driven down and nobody could tell
    which part of it was real work. `none` now means only the second thing: a fact
    that asserts something and does not say how it is known."""
    t = {"src": 0, "src_live": 0, "src_doc": 0, "unrecorded": 0, "none": 0}
    for sec in PROV_SECTIONS:
        d = c.get(sec) or {}
        if not isinstance(d, dict): continue
        vals = list(d.values())
        if sec == "pq_tx":     # initiatives nest one level down, each its own fact
            vals = [v for k, v in d.items() if k != "initiatives"] + list(
                (d.get("initiatives") or {}).values())
        if sec == "crypto_migration":   # initiatives nest under each layer
            vals = [v for v in vals if isinstance(v, dict) and "verdict" in v] + [
                i for v in vals if isinstance(v, dict)
                for i in (v.get("initiatives") or {}).values()]
        for v in vals:
            if not isinstance(v, dict): continue
            for k in ("src", "src_live", "src_doc"):
                if k in v: t[k] += 1; break
            else: t["unrecorded" if _asserts_nothing(sec, v) else "none"] += 1
    return t

# An extension ALLOWLIST was the wrong design: every new chain brings a new language,
# and a citation in an unlisted one was silently accepted rather than checked. That hole
# was found twice — first .sol (25 op-stack citations), then .yul/.toml/.cpp/.hpp, which
# left 27 of Monad's 34 citations unverified. Match any dotted extension instead, so a
# new language is checked by default rather than trusted by default. Requiring the
# extension to start with a letter keeps version strings ("v1.2.3", "0.153.14") out.
CITE = re.compile(r"([\w./\-]+\.[a-z][a-z0-9]{0,5})(?::([\w.\-]+))?")
LINEREF = re.compile(r"^\d+(?:-\d+)?$")

def roots(slug, chain):
    """Every clone this row may cite: its own, plus companions. Citations may be
    written with a repo-name prefix (`optimism/packages/...`) to disambiguate which
    companion they mean, so each path is tried both as-is and with that prefix
    stripped against the matching clone."""
    shared = (chain.get("client") or {}).get("shared_with")
    out = []
    for sl in ([shared] if shared else []) + [slug]:
        d = rowdir(sl) / "repos"
        if d.exists(): out += [q for q in sorted(d.iterdir()) if q.is_dir()]
    return out

def resolve_cite(path, rs):
    """Path against any clone, honouring the repo-name-prefix convention.
    (Distinct from resolve() above, which resolves Go address constants.)"""
    for r in rs:
        if (r / path).exists(): return r / path
    head, _, rest = path.partition("/")
    for r in rs:
        if r.name == head and rest and (r / rest).exists(): return r / rest
    return None

def check_citations(raw, rs):
    """The evidence rule, actually enforced. `src:` must resolve to a real file AND
    its :suffix must check out — a symbol must appear in that file, a line number
    must be within it. File-existence alone let three bad citations through: a stale
    line number, a path relative to the wrong directory, and a sibling that was one
    directory up. Every path in a comma-separated citation is checked, not just the
    first, which is how the second of those survived.

    `rs=None` is the clone-less mode (`--no-clones`, used in CI): resolving a path
    needs the clone, so only the citation's SHAPE is checked — a line ref has to be
    a real range. That catches `:0` and `:120-90` without fetching 6 GiB of source;
    it cannot catch a path that does not exist or a line past EOF."""
    bad, nsym, nline, nopath = [], 0, 0, 0
    for m in re.finditer(r"(?<![_\w])src: (.+)", raw):
        found = CITE.findall(m.group(1))
        if not found: nopath += 1      # prose or a bare directory — nothing to resolve
        for path, ref in found:
            end = None
            if ref and LINEREF.match(ref):
                lo, _, hi = ref.partition("-")
                lo, end = int(lo), int(hi or lo)
                if lo < 1 or end < lo:
                    bad.append(f"BAD LINE  {path}:{ref} is not a line range"); continue
            if rs is None:             # no clones: shape is all that can be checked
                if end: nline += 1
                continue
            f = resolve_cite(path, rs)
            if f is None:
                bad.append(f"BAD SRC   {path} does not exist in any pinned clone"); continue
            if not ref: continue
            body = f.read_text(errors="replace")
            if end:
                n = body.count("\n") + 1
                if end > n:
                    bad.append(f"BAD LINE  {path}:{ref} is past EOF ({n} lines)")
                else: nline += 1
            elif re.search(rf"\b{re.escape(ref.split('.')[-1])}\b", body):
                nsym += 1
            else:
                bad.append(f"BAD SYM   '{ref}' does not appear in {path}")
    return bad, nsym, nline, nopath

def check_live(raw):
    """A live claim without a block height is unreproducible AND unverifiable."""
    return [f"UNPINNED  src_live has no block height: {m.group(1)[:60]}"
            for m in re.finditer(r"src_live: [\"']?([^\n\"']+)", raw)
            if "@" not in m.group(1)]

LIVE_STATES = {"prelaunch", "halted", "unreachable"}
DEAD_HOW = {"shutdown", "abandoned", "unrecorded"}
RECOURSE = {"claims", "migration", "none", "unrecorded"}

UPSTREAM_PROOFS = {"image-digest", "tag-identity", "source-diff"}


def check_upstream_unmodified(c):
    """Validate `client.upstream_unmodified:` against SCHEMA.md.

    The claim is "this chain runs a release, not a fork", which is cheap to assert
    and valuable only if it is earned — so the key must say HOW it was established,
    and it cannot coexist with a declared fork."""
    out = []
    u = (c.get("client") or {}).get("upstream_unmodified")
    if u is None:
        return out
    if not isinstance(u, dict):
        return ["BAD UPSTREAM  client.upstream_unmodified: must be a mapping"]
    by = u.get("verified_by")
    if by not in UPSTREAM_PROOFS:
        out.append(f"BAD UPSTREAM  verified_by: {by!r} is not one of "
                   f"{'/'.join(sorted(UPSTREAM_PROOFS))}")
    if not u.get("evidence"):
        out.append("NO EVIDENCE  client.upstream_unmodified without `evidence:` — "
                   "the claim has to be re-checkable without trusting this file")
    fo = (c.get("lineage") or {}).get("fork_of")
    if fo:
        out.append(f"CONTRADICTION  client.upstream_unmodified with "
                   f"lineage.fork_of: {fo!r} — a row cannot run an unmodified "
                   f"upstream client and be a fork of one")
    return out


# How a companion's commit gets decided. The first two mean the companion's OWN repo is
# not the authority, which is the whole reason this vocabulary exists — see SCHEMA.md.
PINNED_BY_HOWS = {"manifest", "submodule", "release-pair", "branch",
                  "reference", "authority", "unrecorded"}
PINNED_BY_NEEDS_PATH = {"manifest", "submodule"}


def check_pinned_by(slug, c, no_clones):
    """Validate `pinned_by:` on every companion and on `client.submodule`.

    The key answers "is this companion's movement drift, or noise?" and it is only
    worth anything if it cannot be hand-waved. So: `how:` is closed, `manifest` and
    `submodule` must name a `path:`, and — when a clone is present — THAT PATH MUST
    EXIST IN THE CLIENT TREE. A `pinned_by:` naming a file nobody can open would
    restore exactly the guessing the key was added to end (#50-#53).
    """
    out = []
    cl = c.get("client") or {}
    if not cl or (c.get("chain") or {}).get("evidence") == "documented":
        return out
    entries = [(k.get("name", "?"), k) for k in (cl.get("companion_repos") or [])]
    if cl.get("submodule"):
        entries.append((f"submodule:{cl['submodule'].get('name','?')}", cl["submodule"]))
    if not entries:
        return out

    croot = None
    if not no_clones:
        owner = cl.get("shared_with") or slug
        name = cl["repo"].rstrip("/").split("/")[-1]
        d = ROOT / "chains" / owner / "repos" / name
        croot = d if d.is_dir() else None

    for label, k in entries:
        pb = k.get("pinned_by")
        if pb is None:
            out.append(f"NO PINNED_BY  companion {label}: `pinned_by:` is required — "
                       f"without it nothing can tell drift from noise (SCHEMA.md)")
            continue
        if not isinstance(pb, dict):
            out.append(f"BAD PINNED_BY companion {label}: must be a mapping with `how:`")
            continue
        how = pb.get("how")
        if how not in PINNED_BY_HOWS:
            out.append(f"BAD PINNED_BY companion {label}: how: {how!r} is not one of "
                       f"{'/'.join(sorted(PINNED_BY_HOWS))}")
            continue
        path = pb.get("path")
        if how in PINNED_BY_NEEDS_PATH:
            if not path:
                out.append(f"NO PATH       companion {label}: how: {how} must name the "
                           f"`path:` in the client tree that sets the commit")
                continue
            if croot is not None:
                target = croot / path
                if how == "submodule":
                    # A gitlink is not a file on disk when the submodule is uncloned,
                    # so ask the index, which is where a 160000 entry actually lives.
                    ls = sh_out("git", "-C", str(croot), "ls-files", "-s", path)
                    if not (ls or "").startswith("160000"):
                        out.append(f"NO GITLINK    companion {label}: {path} is not a "
                                   f"160000 submodule entry in {croot.name}")
                elif not target.is_file():
                    out.append(f"NO MANIFEST   companion {label}: {path} does not exist "
                               f"in the {croot.name} clone")
        elif path:
            out.append(f"STRAY PATH    companion {label}: how: {how} takes no `path:` — "
                       f"a path here implies an authority this `how:` denies")
    return out


MOTHBALL_HOWS = {"source-withdrawn", "repo-gone", "unrecorded"}


def check_mothballed(c):
    """Validate `mothballed:` against SCHEMA.md.

    Runs in CI: chain.yaml alone, no clone and no network. The rules exist because
    each one is a way to make this key mean less than it says.

    - It is NOT a liveness word. A mothballed row describes a RUNNING chain whose
      source stopped being published, so `live: false` with `mothballed:` is two
      different claims wearing one key — use `dead:` for a chain that stopped.
    - `last_source_tag:` must equal `client.version`. The pin IS the last readable
      tree; if they differ, one of them is wrong and the row cannot say which.
    - It must not be paired with `evidence: documented`. `documented` means no
      public client ever existed; mothballed means one existed and was withdrawn.
      Claiming both says the facts were never source-backed, which throws away the
      pinned tree that still verifies them.
    - `source-withdrawn` and `repo-gone` both have to say WHEN, because without a
      `since:` the row cannot tell a reader which of its facts predate the loss."""
    ch, out = c["chain"], []
    mb = ch.get("mothballed")
    if mb is None:
        return out
    if not isinstance(mb, dict):
        return ["BAD MOTHBALL  mothballed: must be a mapping"]
    how = mb.get("how", "unrecorded")
    if how not in MOTHBALL_HOWS:
        out.append(f"BAD MOTHBALL  mothballed.how: {how!r} is not one of "
                   f"{'/'.join(sorted(MOTHBALL_HOWS))}")
    if ch.get("live") is False:
        out.append("CONTRADICTION  mothballed: with live: false — mothballing is "
                   "about the ROW's evidence, not the chain; a chain that stopped "
                   "takes `dead:` instead")
    if ch.get("evidence") == "documented":
        out.append("CONTRADICTION  mothballed: with evidence: documented — "
                   "`documented` means no public client ever existed, mothballed "
                   "means one existed and was withdrawn")
    if how in ("source-withdrawn", "repo-gone") and not mb.get("since"):
        out.append(f"NO SINCE  mothballed.how: {how} without `since:` — a reader "
                   f"cannot tell which facts predate the loss")
    # Probing is the ONLY evidence of what a mothballed chain now does, and
    # SCHEMA.md paces it at a four-week floor computed from this field. Without it
    # the cadence is unknowable and the row quietly stops being re-probed at all.
    if not (c.get("live_probe") or {}).get("observed_at"):
        out.append("NO PROBE DATE  mothballed: without live_probe.observed_at — "
                   "`src_live:` is the only evidence of what this chain now does, and "
                   "its four-week cadence is computed from that date")
    lst, pin = mb.get("last_source_tag"), (c.get("client") or {}).get("version")
    if lst and pin and lst != pin:
        out.append(f"MOTHBALL MISMATCH  last_source_tag: {lst!r} but "
                   f"client.version: {pin!r} — the pin is the last readable tree")
    return out


def check_liveness(c):
    """Validate `live_state:` and `dead:` against SCHEMA.md.

    Runs in CI: reads chain.yaml alone, needs neither a clone nor a network. Every
    rule here corresponds to a mistake that was actually made in this dataset.

    - Moonbeam carried `live: true` while its own SUMMARY.md established that the
      EVM had been switched off at the probed block. A row cannot say both.
    - `shutdown` asserts an INTENTION, and no probe returns one. It is the one
      place in this schema where `src_doc:` is the only admissible evidence.
    - `abandoned` has no last block by construction — the endpoints that could have
      named one were gone before anyone looked. It must instead bound the ending
      with a dark window, or it is a hunch wearing a schema key.
    - `abandoned` with a claims or migration recourse is self-contradictory: a
      recovery process is something an operator announces, and an operator who
      announced one did not stop answering."""
    ch, out = c["chain"], []
    st, mb = ch.get("live_state"), ch.get("dead")
    if st is not None and st not in LIVE_STATES:
        out.append(f"BAD STATE live_state: {st!r} is not one of "
                   f"{'/'.join(sorted(LIVE_STATES))}")
    if st and ch.get("live"):
        out.append(f"CONTRADICTION  live: true with live_state: {st} — "
                   f"live_state is only meaningful when live is false")
    if ch.get("live") is False and not st:
        out.append("NO STATE  live: false without a live_state — `prelaunch`, "
                   "`halted` and `unreachable` are three different situations "
                   "and a reader cannot tell which from `false` alone")
    if not isinstance(mb, dict):
        if mb is not None:
            out.append(f"BAD DEAD  dead: must be a mapping, got {type(mb).__name__}")
        return out
    if ch.get("live"):
        out.append("CONTRADICTION  dead: with live: true")
    if st == "prelaunch":
        out.append("CONTRADICTION  dead: with live_state: prelaunch — a chain that "
                   "never started cannot have ended")

    e, r = mb.get("how"), mb.get("recourse")
    if e not in DEAD_HOW:
        out.append(f"BAD HOW  dead.how: {e!r} is not one of "
                   f"{'/'.join(sorted(DEAD_HOW))}")
    if r is not None and r not in RECOURSE:
        out.append(f"BAD RECOURSE  dead.recourse: {r!r} is not one of "
                   f"{'/'.join(sorted(RECOURSE))}")

    if e == "shutdown":
        if not mb.get("src_doc"):
            out.append("UNEVIDENCED  dead.how: shutdown asserts an intention and "
                       "carries no src_doc: — intent is not probeable, so a document "
                       "is the only evidence there can be")
        if not mb.get("announced"):
            out.append("NO ANNOUNCEMENT  dead.how: shutdown without an announced: "
                       "date — a shutdown nobody dated was not scheduled")
        if not isinstance(mb.get("last_block"), int):
            out.append("NO LAST BLOCK  dead.how: shutdown without an integer "
                       "last_block: — someone was watching, so the height is knowable")
    elif e == "abandoned":
        a, b = mb.get("dark_after"), mb.get("dark_before")
        if not (a and b):
            out.append("UNBOUNDED  dead.how: abandoned without dark_after:/dark_before: "
                       "— it is established by bounding when the chain went dark; "
                       '"it seems dead" is not an observation')
        elif hasattr(a, "year") and hasattr(b, "year") and a > b:
            out.append(f"BAD WINDOW  dark_after: {a} is later than dark_before: {b}")
        if not mb.get("dark_evidence"):
            out.append("UNEVIDENCED  dead.how: abandoned with no dark_evidence: — the window "
                       "has to say what established it")
        if r in ("claims", "migration"):
            out.append(f"CONTRADICTION  dead.how: abandoned with recourse: {r} — a "
                       f"recovery process is announced by an operator, and an "
                       f"operator who announced one did not stop answering")
    return out


AUTHORIZES = {"protocol", "account_code", "never"}
KEY_BINDING = {"derived", "declared", "account_code"}

def check_tx_auth(c):
    """Validate the tx_authorization vocabulary. Exists because `authorizes: no` is a
    TRAP: YAML 1.1 parses a bare `no` as the boolean False, so the value silently loads
    as neither the string it looks like nor an error. The baseline row shipped with
    exactly that bug. The legal value is `never`."""
    out = []
    ta = c.get("tx_authorization")
    if not isinstance(ta, dict): return out
    kb = ta.get("key_binding")
    if kb is not None and kb not in KEY_BINDING:
        out.append(f"BAD AUTH  key_binding {kb!r} not in {sorted(KEY_BINDING)}")
    for name, v in (ta.get("schemes") or {}).items():
        if not isinstance(v, dict): continue
        a = v.get("authorizes")
        if isinstance(a, bool):
            out.append(f"BAD AUTH  {name}: authorizes is the BOOLEAN {a} — YAML 1.1 "
                       f"read a bare yes/no. Write `never` (unquoted is fine).")
        elif a is not None and a not in AUTHORIZES:
            out.append(f"BAD AUTH  {name}: authorizes {a!r} not in {sorted(AUTHORIZES)}")
        if "precompile" not in v and "verifier" not in v:
            out.append(f"BAD AUTH  {name}: no `precompile:` — state the paired "
                       f"verifier's address or `none`; the pairing is the point "
                       f"(a ledger states `verifier:` and `verifier_form:` instead)")
        if str(v.get("verifier", "none")) != "none" and v.get("verifier_form") not in PQ_FORMS:
            out.append(f"BAD AUTH  {name}: verifier {v.get('verifier')!r} needs a "
                       f"`verifier_form:` in {sorted(PQ_FORMS)}")
    return out

def declared(c, section):
    return {int(k, 16): v for k, v in (c.get(section) or {}).items()
            if isinstance(k, str) and k.startswith("0x") and isinstance(v, dict)}

def parse_present(spec):
    """`precompiles.base_map.present` -> set of ints. Mirrors model._parse_present."""
    if spec in (None, ""): return set()
    parts = spec if isinstance(spec, list) else str(spec).split(",")
    out = set()
    for p in parts:
        p = str(p).strip()
        if not p: continue
        if "-" in p[2:]:
            lo, hi = p.split("-", 1)
            out |= set(range(int(lo, 16), int(hi, 16) + 1))
        else:
            out.add(int(p, 16))
    return out

def check_operators(known):
    """operators.yaml names rows by slug. A misspelt slug silently drops the operator's
    disclosure from the chain page it was written for, so it is an error, not a skip."""
    f = ROOT / "operators.yaml"
    if not f.exists():
        return ["NO OPERATORS  operators.yaml is missing — CONTRIBUTING.md's disclosure "
                "has no data behind it"]
    out = []
    for a in ((yaml.safe_load(f.read_text()) or {}).get("operator") or {}).get("affiliations") or []:
        org = a.get("org", "?")
        if not isinstance(a.get("current"), bool):
            out.append(f"BAD OPERATOR  {org}: `current:` must be true or false")
        for s in a.get("chains") or []:
            if s not in known:
                out.append(f"BAD OPERATOR  {org}: no such row {s!r}")
    return out


PREVRANDAO_SOURCES = {"beacon-randao", "l1-randao", "consensus-randao", "difficulty",
                      "timestamp", "block-number", "constant", "nil", "unrecorded"}
PREVRANDAO_KNOWN_AT = {"execution", "proposal", "l1-epoch", "always"}


def check_prevrandao(c):
    """`opcodes.prevrandao` — how 0x44 gets its value. Required on every row: a chain
    with no block is still a chain whose 0x44 does something, and the interesting cell
    is the derivation, not the byte. Enumerated so the axis table stays comparable."""
    bad = []
    d = (c.get("opcodes") or {}).get("prevrandao")
    if d is None:
        return ["NO PREVRANDAO  opcodes.prevrandao is missing (how does 0x44 get its value?)"]
    if not isinstance(d, dict):
        return ["BAD PREVRANDAO  opcodes.prevrandao must be a mapping"]
    src = d.get("source")
    if src not in PREVRANDAO_SOURCES:
        bad.append(f"BAD PREVRANDAO  source: {src!r} not in {sorted(PREVRANDAO_SOURCES)}")
    k = d.get("known_at")
    if k not in PREVRANDAO_KNOWN_AT:
        bad.append(f"BAD PREVRANDAO  known_at: {k!r} not in {sorted(PREVRANDAO_KNOWN_AT)}")
    for f in ("value", "chooser", "note"):
        if not str(d.get(f) or "").strip():
            bad.append(f"BAD PREVRANDAO  `{f}:` is required and empty")
    if src != "unrecorded" and not any(d.get(x) for x in ("src", "src_live", "src_doc")):
        bad.append("BAD PREVRANDAO  no src / src_live / src_doc")
    return bad


PROOF_VOCAB = {
    "state_transition":   {"validity", "fault", "consensus", "none"},
    "proving_live":       {"live", "permissioned", "staged", "halted", "n/a"},
    "settlement":         {"self", "own-l1", "ethereum", "bnb", "celestia", "bitcoin",
                           "none"},
    "prover_constraints": {"binding", "lifted", "none"},
    "state_proof":        {"served", "partial", "absent"},
    "proof_root":         {"canonical", "deferred", "foreign-hash", "no-commitment"},
}

# A proof system that exists in a repo is not one adjudicating mainnet, and a chain
# whose own validators are the only attestation is not proving anything at all. These
# two pairings are the ones that would let a roadmap read as a fact, so they are the
# ones enforced rather than left to review.
PROVING_NA = {"consensus", "none"}


def check_proofs(c):
    """`proofs:` — what can be proven about this row, and to whom. Optional as a
    section (an absent key is "not established", which the grid renders `-`), but every
    key that IS present must use the axis vocabulary and say how it is known. Without
    the closed vocabulary the grid cannot compare rows, which is the only reason the
    axis is a grid rather than prose."""
    bad = []
    d = c.get("proofs")
    if d is None:
        return bad
    if not isinstance(d, dict):
        return ["BAD PROOFS  proofs: must be a mapping"]
    for k, v in d.items():
        if k not in PROOF_VOCAB:
            bad.append(f"BAD PROOFS  {k!r} is not a proofs question "
                       f"(want one of {sorted(PROOF_VOCAB)})")
            continue
        if not isinstance(v, dict):
            bad.append(f"BAD PROOFS  proofs.{k} must be a mapping"); continue
        verdict = v.get("verdict")
        if verdict not in PROOF_VOCAB[k]:
            bad.append(f"BAD PROOFS  proofs.{k}.verdict: {verdict!r} not in "
                       f"{sorted(PROOF_VOCAB[k])}")
        if not str(v.get("note") or "").strip():
            bad.append(f"BAD PROOFS  proofs.{k} has no `note:` — the verdict is one "
                       f"word and the mechanism is the fact")
        if not any(v.get(x) for x in ("src", "src_live", "src_doc")):
            bad.append(f"BAD PROOFS  proofs.{k} has no src / src_live / src_doc")
    # `proving_live` answers "is the proving live", so it is meaningless where nothing
    # is proven and required where something is. Both directions are caught: a `fault`
    # row that never says whether its proofs run is the exact gap this axis exists for.
    st = (d.get("state_transition") or {}).get("verdict")
    pl = (d.get("proving_live") or {}).get("verdict")
    if st in PROVING_NA and pl is not None and pl != "n/a":
        bad.append(f"BAD PROOFS  state_transition: {st} proves nothing, so "
                   f"proving_live must be `n/a`, not {pl!r}")
    if st in ("validity", "fault") and pl in (None, "n/a"):
        bad.append(f"BAD PROOFS  state_transition: {st} needs a proving_live that is "
                   f"not {pl!r} — whether the proofs actually run is the fact")
    return bad


PQ_VOCAB = {
    "tx_format":     {"pq-native", "scheme-field", "account-code", "fixed"},
    "address_remap": {"registry", "delegate", "new-address"},
    "classical_key": {"retirable", "permanent", "none"},
    "key_exposure":  {"at-rest", "on-spend", "on-first-spend", "mixed"},
    "pq_verifier":   {"native", "none"},
}
# Mirrors model.PQ_VERIFIER_FORMS: where a `native` verifier lives on this machine.
PQ_FORMS = {"precompile", "syscall", "opcode", "host-function", "instruction"}
PQ_STAGES = {"mainnet", "scheduled", "slated", "testnet", "devnet", "development",
             "proposed", "declined", "roadmap", "research"}
# Mirrors model.PQ_NAMES; verify.py stands alone, so the list is restated, not imported.
PQ_NAMES = ["ml-dsa", "ml_dsa", "slh-dsa", "slh_dsa", "falcon", "dilithium",
            "sphincs", "lamport", "winternitz", "xmss", "kyber", "ml-kem"]
PQ_KINDS = {"precompile", "tx-format", "key-type", "account", "wallet", "roadmap",
            "research"}


def check_pq_tx(c, chains=None):
    """`pq_tx:` — whether a post-quantum key can hold and move an account here. The
    four questions take a closed vocabulary so the grid compares rows; `initiatives:`
    takes a closed STAGE, because this axis deliberately admits testnet, devnet and
    proposal-stage work, and an unmarked stage is exactly how a roadmap reads as a fact.

    Two cross-checks against `tx_authorization`, which the derived answers read: a row
    may not state `pq_verifier: none` while tx_authorization lists a post-quantum scheme
    with a precompile, and may not state `tx_format: pq-native` without one that
    authorizes at the protocol level."""
    bad = []
    d = c.get("pq_tx")
    if d is None:
        return bad
    if not isinstance(d, dict):
        return ["BAD PQ_TX  pq_tx: must be a mapping"]
    for k, v in d.items():
        if k == "initiatives":
            continue
        if k not in PQ_VOCAB:
            bad.append(f"BAD PQ_TX  {k!r} is not a pq_tx question "
                       f"(want one of {sorted(PQ_VOCAB)} or initiatives)")
            continue
        if not isinstance(v, dict):
            bad.append(f"BAD PQ_TX  pq_tx.{k} must be a mapping"); continue
        if v.get("verdict") not in PQ_VOCAB[k]:
            bad.append(f"BAD PQ_TX  pq_tx.{k}.verdict: {v.get('verdict')!r} not in "
                       f"{sorted(PQ_VOCAB[k])}")
        if not str(v.get("note") or "").strip():
            bad.append(f"BAD PQ_TX  pq_tx.{k} has no `note:`")
        if not any(v.get(x) for x in ("src", "src_live", "src_doc")):
            bad.append(f"BAD PQ_TX  pq_tx.{k} has no src / src_live / src_doc")
        if k == "pq_verifier" and v.get("verdict") == "native" and v.get("form") not in PQ_FORMS:
            bad.append(f"BAD PQ_TX  pq_tx.pq_verifier is native, so it needs a `form:` in "
                       f"{sorted(PQ_FORMS)}")
    for i, v in ((d.get("initiatives") or {}).items()):
        if not isinstance(v, dict):
            bad.append(f"BAD PQ_TX  initiatives.{i} must be a mapping"); continue
        if v.get("stage") not in PQ_STAGES:
            bad.append(f"BAD PQ_TX  initiatives.{i}.stage: {v.get('stage')!r} not in "
                       f"{sorted(PQ_STAGES)}")
        if v.get("kind") not in PQ_KINDS:
            bad.append(f"BAD PQ_TX  initiatives.{i}.kind: {v.get('kind')!r} not in "
                       f"{sorted(PQ_KINDS)}")
        for f in ("name", "note"):
            if not str(v.get(f) or "").strip():
                bad.append(f"BAD PQ_TX  initiatives.{i} has no `{f}:`")
        if not any(v.get(x) for x in ("src", "src_live", "src_doc")):
            bad.append(f"BAD PQ_TX  initiatives.{i} has no src / src_live / src_doc")
        for mk, mv in (v.get("moves") or {}).items():
            if mk not in PQ_VOCAB or mv not in PQ_VOCAB[mk]:
                bad.append(f"BAD PQ_TX  initiatives.{i}.moves {mk}: {mv!r} is not a "
                           f"pq_tx question and verdict")
        if v.get("stage") == "mainnet" and v.get("moves"):
            bad.append(f"BAD PQ_TX  initiatives.{i} is live on mainnet, so what it "
                       f"moves is the current verdict, not a `moves:`")
    sch = (c.get("tx_authorization") or {}).get("schemes") or {}
    pq = {n: v for n, v in sch.items() if any(p in n.lower() for p in PQ_NAMES) and isinstance(v, dict)}
    if (d.get("pq_verifier") or {}).get("verdict") == "none" and any(
            str(v.get("precompile", v.get("verifier", "none"))) != "none" for v in pq.values()):
        bad.append("CONTRADICTION  pq_tx.pq_verifier: none, but tx_authorization lists "
                   "a post-quantum scheme with a verifier")
    if (d.get("tx_format") or {}).get("verdict") == "pq-native" and not any(
            v.get("authorizes") == "protocol" for v in pq.values()):
        bad.append("CONTRADICTION  pq_tx.tx_format: pq-native, but no post-quantum "
                   "scheme in tx_authorization authorizes at the protocol level")
    return bad


CM_LAYERS = {"consensus", "proofs", "data", "network", "control"}
CM_VERDICTS = {"classical", "hybrid", "post-quantum", "none"}
CM_CLASSICAL = {"secp256k1", "secp256r1", "secp384r1", "ed25519", "sr25519", "sm2", "rsa",
                "x25519", "bls12-381", "bn254", "kzg"}
CM_PQ = {"ml-dsa-44", "ml-dsa-65", "ml-dsa-87", "slh-dsa-sha2-128s", "slh-dsa-shake-128s",
         "fn-dsa-512", "fn-dsa-1024", "xmss", "ml-kem-768", "ml-kem-1024", "fri", "stark",
         # Pre-standard Falcon (NIST round 3, 2022) is listed apart from FN-DSA: FIPS 206
         # is not final, and the two are not guaranteed to be byte-compatible.
         "falcon-512", "falcon-1024"}
CM_TARGET = re.compile(r"\d{4}(-(H[12]|Q[1-4]|\d{2}(-\d{2})?))?")


def target_end(t):
    """The last day of a `target:` at whatever precision the project published it."""
    y, _, p = str(t).partition("-")
    y = int(y)
    if not p:
        return datetime.date(y, 12, 31)
    if len(p) == 5:
        return datetime.date(y, int(p[:2]), int(p[3:]))
    m = int(p[1]) * (6 if p[0] == "H" else 3) if p[0] in "HQ" else int(p)
    return (datetime.date(y + m // 12, m % 12 + 1, 1) - datetime.timedelta(days=1))


def passed_targets(c, today=None):
    """Published dates that have gone by on work not yet live. A prompt to re-read the
    source, never a failure: the gate must not go red because a day passed."""
    today = today or datetime.date.today()
    return [f"{layer}.{i}: target {v['target']} has passed, stage is still {v.get('stage')}"
            for layer, d in (c.get("crypto_migration") or {}).items() if isinstance(d, dict)
            for i, v in (d.get("initiatives") or {}).items()
            if isinstance(v, dict) and v.get("target")
            and CM_TARGET.fullmatch(str(v["target"])) and target_end(v["target"]) < today]


def check_crypto_migration(c):
    """`crypto_migration:` — the public-key cryptography the protocol itself rests on, by
    layer. The primitives are checked against the verdict, because that pairing is where a
    plan reads as a fact: a layer listing a post-quantum scheme beside a classical one that
    still suffices alone is `classical`, whatever the announcement says."""
    d, bad = c.get("crypto_migration"), []
    if d is None:
        return bad
    if not isinstance(d, dict):
        return ["BAD CRYPTO  crypto_migration: must be a mapping"]

    def prims(where, ps, verdict):
        if not isinstance(ps, list):
            bad.append(f"BAD CRYPTO  {where} must be a list"); return
        for p in set(map(str, ps)) - CM_CLASSICAL - CM_PQ:
            bad.append(f"BAD CRYPTO  {where}: {p!r} is not a known primitive")
        cl, pq = set(ps) & CM_CLASSICAL, set(ps) & CM_PQ
        if ((verdict == "classical" and not cl) or (verdict == "hybrid" and not (cl and pq))
                or (verdict == "post-quantum" and (cl or not pq))
                or (verdict == "none" and ps)):
            bad.append(f"CONTRADICTION  {where} {sorted(map(str, ps))} cannot be {verdict!r}")

    def evidence(where, v):
        if not str(v.get("note") or "").strip():
            bad.append(f"BAD CRYPTO  {where} has no `note:`")
        if not any(v.get(x) for x in ("src", "src_live", "src_doc")):
            bad.append(f"BAD CRYPTO  {where} has no src / src_live / src_doc")

    for k, v in d.items():
        if k not in CM_LAYERS:
            bad.append(f"BAD CRYPTO  {k!r} is not a layer (want one of {sorted(CM_LAYERS)})")
            continue
        if not isinstance(v, dict):
            bad.append(f"BAD CRYPTO  {k} must be a mapping"); continue
        # A layer may carry plans while its present state is not established.
        if "verdict" in v:
            if v["verdict"] not in CM_VERDICTS:
                bad.append(f"BAD CRYPTO  {k}.verdict: {v['verdict']!r} not in "
                           f"{sorted(CM_VERDICTS)}")
            prims(f"{k}.primitives", v.get("primitives") or [], v["verdict"])
            evidence(k, v)
        elif not v.get("initiatives"):
            bad.append(f"BAD CRYPTO  {k} has neither a verdict nor initiatives")
        for i, e in (v.get("initiatives") or {}).items():
            w = f"{k}.initiatives.{i}"
            if not isinstance(e, dict):
                bad.append(f"BAD CRYPTO  {w} must be a mapping"); continue
            if not str(e.get("name") or "").strip():
                bad.append(f"BAD CRYPTO  {w} has no `name:`")
            evidence(w, e)
            if e.get("stage") not in PQ_STAGES:
                bad.append(f"BAD CRYPTO  {w}.stage: {e.get('stage')!r} not in "
                           f"{sorted(PQ_STAGES)}")
            if "moves" in e:
                if e["moves"] not in CM_VERDICTS:
                    bad.append(f"BAD CRYPTO  {w}.moves: {e['moves']!r} not in "
                               f"{sorted(CM_VERDICTS)}")
                if e.get("stage") == "mainnet":
                    bad.append(f"BAD CRYPTO  {w} is live on mainnet, so what it moves is "
                               f"the current verdict, not a `moves:`")
            if "to" in e:
                prims(f"{w}.to", e["to"], e.get("moves"))
            if "target" in e:
                if not CM_TARGET.fullmatch(str(e["target"])):
                    bad.append(f"BAD CRYPTO  {w}.target: {e['target']!r} is not YYYY, "
                               f"YYYY-Hn, YYYY-Qn, YYYY-MM or YYYY-MM-DD")
                if e.get("stage") in ("mainnet", "scheduled"):
                    bad.append(f"BAD CRYPTO  {w} is {e['stage']}, so it needs an activation, "
                               f"not a `target:`")
    return bad


# --------------------------------------------------------------------------
# ledgers: non-EVM chains, post-quantum axes only (SCHEMA.md, "Ledgers")
# --------------------------------------------------------------------------

LEDGER_KEYS = {"chain", "client", "lineage", "tx_authorization", "pq_tx",
               "crypto_migration", "gotchas", "live_probe", "affiliated_contributions"}
LEDGER_PQ_KEYS = set(PQ_VOCAB)


def check_ledger(slug, c, evm_slugs):
    """The shape of a ledger row. A ledger carries the two post-quantum axes and the
    authorization facts they rest on, and nothing else: an EVM key on a ledger would be
    a column no grid can render. It derives nothing, so all five pq_tx answers and all
    five crypto_migration layers are stated.

    The evidence rule is the owner's (2026-12-29): an open-source chain pins its client
    to a commit like any EVM row, and `evidence: documented` is admitted ONLY for a chain
    whose source is closed, which the row has to say in `chain.closed_source:`."""
    bad = []
    if slug in evm_slugs:
        bad.append(f"BAD LEDGER  slug {slug!r} is also an EVM row in chains/")
    for k in sorted(set(c) - LEDGER_KEYS):
        bad.append(f"BAD LEDGER  {k!r} is not a ledger key (want {sorted(LEDGER_KEYS)})")
    ch = c.get("chain") or {}
    if ch.get("kind") != "ledger":
        bad.append("BAD LEDGER  chain.kind must be `ledger`")
    if ch.get("slug") != slug:
        bad.append(f"BAD LEDGER  chain.slug {ch.get('slug')!r} is not the directory {slug!r}")
    if not str(ch.get("name") or "").strip():
        bad.append("BAD LEDGER  chain.name is missing")
    rk = ch.get("rank")
    if rk is not None and not (isinstance(rk, dict) and isinstance(rk.get("position"), int)
                               and rk.get("as_of") and rk.get("src_doc")):
        bad.append("BAD LEDGER  chain.rank needs position (int), as_of and src_doc")
    cl = c.get("client") or {}
    if ch.get("evidence") == "documented":
        if not str(ch.get("closed_source") or "").strip():
            bad.append("BAD LEDGER  evidence: documented is only for closed source — "
                       "say why in chain.closed_source:, or pin the client")
    else:
        if ch.get("closed_source"):
            bad.append("BAD LEDGER  chain.closed_source on a row that pins a client")
        for f in ("name", "repo", "version"):
            if not cl.get(f):
                bad.append(f"BAD LEDGER  client.{f} is missing: open source must pin")
    ta = c.get("tx_authorization") or {}
    if not ta.get("key_binding") or not ta.get("schemes"):
        bad.append("BAD LEDGER  tx_authorization needs key_binding and schemes")
    pq = c.get("pq_tx") or {}
    for k in sorted(LEDGER_PQ_KEYS - set(pq)):
        bad.append(f"BAD LEDGER  pq_tx.{k} is not stated (a ledger derives nothing)")
    cm = c.get("crypto_migration") or {}
    for k in sorted(CM_LAYERS):
        if not (isinstance(cm.get(k), dict) and cm[k].get("verdict")):
            bad.append(f"BAD LEDGER  crypto_migration.{k} has no verdict "
                       f"(a ledger states every layer; `none` is an answer)")
    return bad


BM_KEYS = {"block_gas_limit", "tx_gas_limit", "gas_target", "block_time",
           "blob_count", "blob_gas_limit", "extras"}
BM_MUTABILITY = {"fixed", "adjustable", "governance", "config", "interleaved",
                 "unbounded"}

# Gas and counts are integers; only a measured cadence may be fractional, because
# dividing a timestamp delta by a block count does not land on a whole millisecond.
BM_INT_ONLY = {"block_gas_limit", "tx_gas_limit", "gas_target", "blob_count",
               "blob_gas_limit"}


def check_block_metrics(c):
    """`block_metrics:` — how much fits in a block and how often one arrives.

    Optional as a section, but every key present must use the axis vocabulary. Two
    rules here are not shared with the other keyed-question axes:

    EVIDENCE FOLLOWS THE NUMBER. An entry asserting a `verdict:` or an `observed:`
    must say how it is known. An entry with neither asserts no number at all — it
    carries only prose about a cadence nobody has measured — so there is nothing to
    cite, exactly as `status: unrecorded` is exempt elsewhere. Thirteen rows are in
    that position because no endpoint answers for them, and demanding a citation
    for a number they do not state would make the gate unpassable by construction.

    A NOTE IS REQUIRED ONLY WHERE THE NUMBERS SURPRISE. On most rows a note saying
    "30,000,000 gas per block" adds nothing to a cell that says 30,000,000. It is
    required in the three cases where the numbers mislead without it: the pair
    disagrees, the limit is interleaved between block classes, or the value is a
    sentinel rather than a capacity."""
    bad = []
    d = c.get("block_metrics")
    if d is None:
        return bad
    if not isinstance(d, dict):
        return ["BAD BLOCK_METRICS  block_metrics: must be a mapping"]
    for k, v in d.items():
        if k not in BM_KEYS:
            bad.append(f"BAD BLOCK_METRICS  {k!r} is not a block-metrics question "
                       f"(want one of {sorted(BM_KEYS - {'extras'})})")
            continue
        if k == "extras":
            if not isinstance(v, list):
                bad.append("BAD BLOCK_METRICS  extras: must be a list")
            else:
                for e in v:
                    if not isinstance(e, dict) or not str(e.get("name") or "").strip():
                        bad.append("BAD BLOCK_METRICS  every extras entry needs a `name:`")
                    elif not str(e.get("note") or "").strip():
                        bad.append(f"BAD BLOCK_METRICS  extras {e['name']!r} has no "
                                   f"`note:` — an extra exists BECAUSE it needs "
                                   f"explaining")
            continue
        if not isinstance(v, dict):
            bad.append(f"BAD BLOCK_METRICS  block_metrics.{k} must be a mapping")
            continue

        mut = v.get("mutability")
        if mut not in BM_MUTABILITY:
            bad.append(f"BAD BLOCK_METRICS  block_metrics.{k}.mutability: {mut!r} "
                       f"not in {sorted(BM_MUTABILITY)}")

        ver, obs = v.get("verdict"), v.get("observed")
        for field, val in (("verdict", ver), ("observed", obs)):
            if val is None:
                continue
            if not isinstance(val, (int, float)) or isinstance(val, bool):
                bad.append(f"BAD BLOCK_METRICS  block_metrics.{k}.{field}: {val!r} must "
                           f"be a number — a string cannot be compared across rows")
            elif k in BM_INT_ONLY and not isinstance(val, int):
                bad.append(f"BAD BLOCK_METRICS  block_metrics.{k}.{field}: {val!r} must "
                           f"be an integer; only block_time may be fractional")
            elif val < 0:
                bad.append(f"BAD BLOCK_METRICS  block_metrics.{k}.{field}: {val!r} "
                           f"is negative")

        # an observation is unreproducible without the height it was taken at, the
        # same rule SCHEMA.md's evidence section states for every src_live
        if obs is not None:
            if not isinstance(v.get("observed_at_block"), int):
                bad.append(f"BAD BLOCK_METRICS  block_metrics.{k} has `observed:` with "
                           f"no `observed_at_block:` — an unpinned observation is not "
                           f"evidence")
            if not str(v.get("observed_at") or "").strip():
                bad.append(f"BAD BLOCK_METRICS  block_metrics.{k} has `observed:` with "
                           f"no `observed_at:` date")

        if (ver is not None or obs is not None) and not any(
                v.get(x) for x in ("src", "src_live", "src_doc")):
            bad.append(f"BAD BLOCK_METRICS  block_metrics.{k} states a number with no "
                       f"src / src_live / src_doc")

        note = str(v.get("note") or "").strip()
        if not note:
            if ver is not None and obs is not None and ver != obs:
                bad.append(f"BAD BLOCK_METRICS  block_metrics.{k}: verdict {ver} and "
                           f"observed {obs} disagree and no `note:` says why — the "
                           f"disagreement IS the finding")
            elif mut in ("interleaved", "unbounded"):
                bad.append(f"BAD BLOCK_METRICS  block_metrics.{k}: mutability "
                           f"{mut!r} needs a `note:` — the number alone misleads")
    return bad


ISA_KINDS = {"register", "stack", "wasm"}
ISA_ROLES = {"primary", "beside-evm"}


def check_instruction_sets(c):
    """`non_evm_instruction_sets:` — a VM with no 256-entry byte table.

    `idx:` is checked contiguous from zero because it is this section's `op:`: the
    source's own discriminant, the stable key across protocol versions, and the only
    thing a future diff can align on. A gap means either a family was dropped from the
    row or the source grew one nobody recorded, and both are findings.

    `kernel_only:` and `static_forbidden:` are checked as SUBSETS of `instructions:`.
    A privilege list naming an instruction the family does not have renders as silently
    empty everywhere downstream, so it has to fail here or it fails nowhere."""
    bad = []
    d = c.get("non_evm_instruction_sets")
    if d is None:
        return bad
    if not isinstance(d, dict):
        return ["BAD ISA  non_evm_instruction_sets: must be a mapping"]
    for key, v in d.items():
        if not isinstance(v, dict):
            bad.append(f"BAD ISA  {key}: must be a mapping"); continue
        if v.get("kind") not in ISA_KINDS:
            bad.append(f"BAD ISA  {key}.kind: {v.get('kind')!r} not in {sorted(ISA_KINDS)}")
        if v.get("role") not in ISA_ROLES:
            bad.append(f"BAD ISA  {key}.role: {v.get('role')!r} not in {sorted(ISA_ROLES)}")
        if not str(v.get("note") or "").strip():
            bad.append(f"BAD ISA  {key} has no `note:`")
        if not any(v.get(x) for x in ("src", "src_live", "src_doc")):
            bad.append(f"BAD ISA  {key} has no src / src_live / src_doc")
        fams = v.get("families")
        if not isinstance(fams, list) or not fams:
            bad.append(f"BAD ISA  {key}.families must be a non-empty list"); continue
        seen = []
        for f in fams:
            if not isinstance(f, dict):
                bad.append(f"BAD ISA  {key}: a families entry is not a mapping"); continue
            idx, nm = f.get("idx"), f.get("name")
            if not isinstance(idx, int) or isinstance(idx, bool):
                bad.append(f"BAD ISA  {key}.{nm or '?'}: `idx:` must be an integer")
            else:
                seen.append(idx)
            ins = f.get("instructions")
            if not isinstance(ins, list) or not ins:
                bad.append(f"BAD ISA  {key}.{nm or idx}: `instructions:` must be a "
                           f"non-empty list"); continue
            have = set(ins)
            for field in ("kernel_only", "static_forbidden"):
                extra = set(f.get(field) or []) - have
                if extra:
                    bad.append(f"BAD ISA  {key}.{nm}: {field} names "
                               f"{sorted(extra)}, which "
                               f"{'is' if len(extra) == 1 else 'are'} not in this "
                               f"family's instructions")
            if not any(f.get(x) for x in ("src", "src_live", "src_doc")):
                bad.append(f"BAD ISA  {key}.{nm or idx} has no src / src_live / src_doc")
        if seen and sorted(seen) != list(range(len(seen))):
            bad.append(f"BAD ISA  {key}.families idx must be contiguous from 0; "
                       f"got {sorted(seen)}")
    return bad


def check_contributions(c):
    """`affiliated_contributions:` credits a correction on the chain page, so every entry
    must cite the public issue it came from — an uncited credit cannot be audited."""
    out = []
    for e in c.get("affiliated_contributions") or []:
        n = e.get("issue") if isinstance(e, dict) else None
        if not isinstance(n, int) or isinstance(n, bool) or n <= 0:
            out.append(f"BAD CONTRIB  {e!r}: needs a positive integer `issue:`")
    return out


# What a workflow may not mention. Lines that are comments are skipped, so a workflow can
# say why it does not do these things.
WORKFLOW_NETWORK = re.compile(
    r"livecheck|blockprobe|\beth_[a-zA-Z]+|\bweb3_[a-zA-Z]+|\bnet_version\b|\bjsonrpc\b|"
    r"\bcast\s+(?:call|block|chain-id|rpc|send)\b|--rpc-url|wss?://|\brpc\.", re.I)


def check_workflows_offline():
    """GitHub Actions must not contact any live network, mainnet or testnet
    (CONTRIBUTING.md, "Automation"). The tools refuse to run there; this catches a workflow
    that asks them to, or that makes the call itself."""
    out = []
    for p in sorted((ROOT / ".github" / "workflows").glob("*.y*ml")):
        for n, line in enumerate(p.read_text().splitlines(), 1):
            if line.lstrip().startswith("#"): continue
            if WORKFLOW_NETWORK.search(line):
                out.append(f"LIVE NETWORK  {p.name}:{n} reaches for a live network: {line.strip()}")
    return out


def main():
    ap = argparse.ArgumentParser(
        description="Re-extract facts from the pinned clones and diff them against "
                    "chain.yaml.",
        epilog="Run tools/clone.sh first. See SITE.md.")
    ap.add_argument("--no-clones", action="store_true",
                    help="skip every check that needs a pinned clone (source "
                         "extraction, base map, envelope, citation resolution) and "
                         "run only the checks that read chain.yaml alone")
    ap.add_argument("slugs", nargs="*", metavar="SLUG",
                    help="check only these rows (default: every row). Useful while "
                         "writing one; the evidence tally and the NO EXTRACTOR list "
                         "then describe only what was run, not the dataset")
    a = ap.parse_args()
    no_clones = a.no_clones
    only = set(a.slugs)
    known = {f.parent.name for f in (ROOT / "chains").glob("*/chain.yaml")}
    ledger_files = sorted((ROOT / "ledgers").glob("*/ledger.yaml"))
    unknown = only - known - {f.parent.name for f in ledger_files}
    if unknown:
        print(f"no such row: {', '.join(sorted(unknown))}")
        return 2

    problems = 0
    for b in check_workflows_offline():
        print(f"\n.github/workflows\n  {b}"); problems += 1
    totals = {"src": 0, "src_live": 0, "src_doc": 0, "unrecorded": 0, "none": 0}
    skipped, unextracted = [], []
    if no_clones:
        print("--no-clones: chain.yaml is checked against ITSELF, not against source.\n"
              "  running: pin presence, base-map/envelope declaration, opcode keys,\n"
              "  tx-authorization vocabulary, proofs vocabulary, pq_tx and crypto_migration\n"
              "  vocabulary, non-EVM instruction sets, citation shape, evidence tally,\n"
              "  operator slugs, contribution citations.")
    for b in check_operators(known):
        print(f"\noperators.yaml\n  {b}"); problems += 1
    for f in sorted((ROOT / "chains").glob("*/chain.yaml")):
        slug = f.parent.name
        if only and slug not in only: continue
        c = yaml.safe_load(f.read_text())
        cl = c.get("client") or {}
        documented = c["chain"].get("evidence") == "documented"

        prov = provenance(c)
        for k in totals: totals[k] += prov[k]
        tally = "  ".join(f"{k}={v}" for k, v in prov.items() if v)

        # opcode deltas must be keyed `op:` — the grid, the chain-page anchors and
        # the silent-divergence index all read that key and nothing else.
        for kind in ("added", "removed", "modified", "pending", "tombstoned"):
            for e in (c.get("opcodes") or {}).get(kind) or []:
                if isinstance(e, dict) and "op" not in e:
                    print(f"\n{slug}")
                    print(f"  BAD KEY  opcodes.{kind} entry "
                          f"'{e.get('name', e.get('opcode', '?'))}' has no `op:` key"
                          + (f" (found `opcode: {e['opcode']}`)" if "opcode" in e else ""))
                    problems += 1

        for b in check_prevrandao(c):
            print(f"\n{slug}\n  {b}"); problems += 1

        for b in check_proofs(c):
            print(f"\n{slug}\n  {b}"); problems += 1

        for b in check_pq_tx(c):
            print(f"\n{slug}\n  {b}"); problems += 1

        for b in check_crypto_migration(c):
            print(f"\n{slug}\n  {b}"); problems += 1
        for t in passed_targets(c):
            print(f"\n{slug}\n  TARGET PASSED  {t}  (re-read the source; not a failure)")

        for b in check_block_metrics(c):
            print(f"\n{slug}\n  {b}"); problems += 1

        for b in check_instruction_sets(c):
            print(f"\n{slug}\n  {b}"); problems += 1

        for b in check_contributions(c):
            print(f"\n{slug}\n  {b}"); problems += 1

        if documented:
            # No client exists to clone, so nothing can be re-extracted. This is a
            # declared footing, not a failure: a permanently-red build is one nobody
            # reads, which would degrade verification for the rows that CAN be checked.
            lp = c.get("live_probe") or {}
            at = lp.get("observed_at_block")
            for b in check_live(f.read_text()) + check_tx_auth(c) + check_liveness(c) + check_mothballed(c) + check_upstream_unmodified(c) + check_pinned_by(slug, c, no_clones):
                print(f"  {b}"); problems += 1
            print(f"\n{slug}  (documented — no public client)")
            print(f"  SKIP    nothing to re-extract"
                  + (f"; live probes pinned at block {at}" if at else ""))
            if not at and prov["src_live"]:
                print("  ! src_live present but live_probe.observed_at_block is unset "
                      "— unpinned live claims are not reproducible"); problems += 1
            print(f"  evidence  {tally or 'no facts recorded'}")
            skipped.append(slug)
            continue

        print(f"\n{slug}  ({cl.get('name', '?')} {cl.get('version', '?')})")

        if no_clones:
            # With no clone there is nothing to compare a pin against, so the pin is
            # checked for PRESENCE and shape. A row that declares no commit — or a
            # short one, or a branch name where a commit belongs — is unpinnable
            # evidence, and that IS catchable without the source.
            pin = cl.get("commit")
            if not re.fullmatch(r"[0-9a-f]{40}", str(pin or "")):
                print(f"  ! NO PIN  client.commit is {pin!r}, want a 40-hex commit")
                problems += 1
            else:
                print(f"  pin declared  {pin[:8]}  (no clone to compare against)")
        else:
            r = repo(slug, c)
            if r is None:
                print("  ! no clone — run tools/clone.sh"); problems += 1; continue
            head = subprocess.run(["git", "-C", str(r), "rev-parse", "HEAD"],
                                  capture_output=True, text=True).stdout.strip()
            if head != c["client"]["commit"]:
                print(f"  ! PIN MISMATCH: clone {head[:8]}, chain.yaml {c['client']['commit'][:8]}")
                problems += 1
            else:
                print(f"  pin ok  {head[:8]}")

        # --- every non-baseline row must declare its mainnet base sets, even the
        # ones with no extractor (the source cross-check below needs one; this
        # does not) ---
        if c["chain"].get("role") != "baseline":
            if (c.get("precompiles") or {}).get("base_map") is None:
                print("  ! NO BASE MAP — 0x01-0x11 coverage is not declared "
                      "(add precompiles.base_map)"); problems += 1
            if (c.get("tx_types") or {}).get("envelope") is None:
                print("  ! NO ENVELOPE — 0x00-0x04 coverage is not declared "
                      "(add tx_types.envelope)"); problems += 1

        # --- precompiles, both directions ---
        # A new row has no extractor until someone writes one. That is a real gap —
        # its precompile list is taken on trust — so it is reported loudly and
        # tallied at the end, but it is not drift: failing here would make the build
        # red for every new chain and block the work that closes the gap.
        ex = None if no_clones else EXTRACT.get(slug)
        if ex is None and not no_clones and slug in NO_REGISTRATION_IN_SOURCE:
            print(f"  no extractor, by design: {NO_REGISTRATION_IN_SOURCE[slug]}")
        elif ex is None and not no_clones:
            print("  ! NO EXTRACTOR — precompile list NOT cross-checked against source")
            unextracted.append(slug)
        sx = None if no_clones else SYSTEM_EXTRACT.get(slug)
        if sx is not None:
            # The same two directions as the precompile check, over `system_contracts:`.
            # Only rows with a dispatch map to read are in SYSTEM_EXTRACT: most rows'
            # system contracts are deployed bytecode with no registration site at all.
            try:
                sfound = set(sx())
            except ExtractError as e:
                print(f"  ! EXTRACTOR  {e}"); problems += 1; sfound = None
            if sfound is not None:
                sdec = declared(c, "system_contracts")
                gone = {a for a, v in sdec.items() if v.get("status") in ("removed", "tombstoned")}
                sexp = {a for a, v in sdec.items()
                        if a not in gone and not v.get("inherited_from")}
                bad = 0
                for a in sorted(sexp - sfound):
                    print(f"  MISSING  system contract 0x{a:x} declared but not in the source map"); bad += 1
                for a in sorted(sfound - set(sdec) - set(declared(c, "precompiles"))):
                    print(f"  UNLISTED system contract 0x{a:x} in the source map but not in chain.yaml"); bad += 1
                for a in sorted(gone & sfound):
                    print(f"  ALIVE    system contract 0x{a:x} declared "
                          f"{sdec[a]['status']} but still in the source map"); bad += 1
                problems += bad
                if not bad:
                    print(f"  system contracts ok  ({len(sfound)} in source, {len(sdec)} declared)")
        if ex is not None:
            # A thin "this client overrides nothing upstream" extractor has no set
            # of its own to disagree with, so it reports failure by raising. That
            # IS drift: the assertion the row rests on has stopped holding.
            try:
                found, dead = unpack(ex())
            except ExtractError as e:
                print(f"  ! EXTRACTOR  {e}"); problems += 1; found = None
        if ex is not None and found is not None:
            dec = declared(c, "precompiles")
            # a dynamic range is a predicate, not an address; nothing to enumerate
            dyn = (c.get("precompiles") or {}).get("dynamic_range")
            # entries a chain declares as removed/pending are expected NOT to be in source
            expect = {a for a, v in dec.items()
                      if v.get("status") in (None, "added", "modified", "inherited")
                      # inherited from a stack ancestor: verified in the ancestor's repo
                      and not v.get("inherited_from")
                      # a mothballed row's pin is frozen, so a precompile that arrived
                      # after the source went private can only be evidenced live
                      and not (c["chain"].get("mothballed") and not v.get("src"))}
            # `tombstoned` is deliberately NOT expected-in-source, because a chain
            # can kill an address two ways and they look opposite in the tree.
            # Scroll leaves 0x03 IN the map as `&ripemd160hashDisabled{}`; zkSync
            # kills 0x03 by leaving it OUT and reverting every kernel-space address
            # with no deployed code. Demanding presence made the second look like a
            # transcription error. What is actually forbidden is a tombstone the
            # source still runs, and that is checked below.
            if slug in EXTERNAL_BASE:
                expect = {a for a in expect if a not in set(range(0x01, 0x12))}
            missing = {a for a in expect if a not in found}
            # Some sources define precompiles and system contracts in one file (Arbitrum's
            # arbitrum_signer.go), so the extractor cannot tell the categories apart.
            # Check membership in either; category discipline is a review concern, not
            # something the extractor can adjudicate.
            elsewhere = set(declared(c, "system_contracts"))
            unlisted = {a for a in found if a not in dec and a not in elsewhere
                        and a not in MAINNET_STD}
            for a in sorted(missing):
                print(f"  MISSING  precompile 0x{a:02x} declared but not found in source"); problems += 1
            for a in sorted(unlisted):
                print(f"  UNLISTED precompile 0x{a:02x} in source but not in chain.yaml"); problems += 1
            # An address whose entry in source is a disabled stub, or whose
            # block-level limit is zero, is present but does not work. chain.yaml
            # has a word for that and it is not `inherited`.
            mislabelled = 0
            for a in sorted(dead):
                st = dec.get(a, {}).get("status")
                if st not in ("tombstoned", "removed"):
                    print(f"  DEAD     0x{a:02x} is present but non-functional in source; "
                          f"chain.yaml says status={st or 'inherited (implicit)'}")
                    problems += 1; mislabelled += 1
            # the other direction: a row may declare an address dead only if the
            # source either does not have it, or has it in a state that does not run
            for a in sorted(a for a, v in dec.items()
                            if v.get("status") in ("tombstoned", "removed")):
                if a in found and a not in dead:
                    print(f"  ALIVE    0x{a:02x} declared "
                          f"{dec[a]['status']} but source has a working implementation")
                    problems += 1; mislabelled += 1
            if not missing and not unlisted and not mislabelled:
                extra = "  +1 dynamic range (not enumerable)" if dyn else ""
                dx = f", {len(dead)} present-but-dead" if dead else ""
                print(f"  precompiles ok  ({len(found)} in source{dx}, "
                      f"{len(dec)} declared){extra}")

            # --- base map: cross-check `present` against the extracted map ---
            bm = (c.get("precompiles") or {}).get("base_map")
            BASE = set(range(0x01, 0x12))
            if (bm is not None and (found & BASE)
                  and slug not in EXTERNAL_BASE):
                want = parse_present(bm.get("present"))
                for a, v in dec.items():          # explicit base entries count as present
                    if a in BASE and v.get("status") in (None, "inherited", "modified"):
                        want.add(a)
                src_base = {a for a in found - dead if a in BASE}
                if bm.get("p256verify") is True or (
                        0x100 in dec and dec[0x100].get("status")
                        in (None, "inherited", "modified")):
                    want.add(0x100)
                if 0x100 in found - dead:
                    src_base.add(0x100)
                if want != src_base:
                    only_yaml = sorted(f"0x{a:02x}" for a in want - src_base)
                    only_src = sorted(f"0x{a:02x}" for a in src_base - want)
                    print(f"  BASE MAP mismatch: chain.yaml says present={only_yaml or '—'} "
                          f"extra, source has {only_src or '—'} extra"); problems += 1
                else:
                    print(f"  base map ok  ({len(src_base & BASE)}/17 base precompiles"
                          f"{', +P256VERIFY' if 0x100 in src_base else ''})")

            # --- tx types ---
            tf, td = ex_txtypes(slug, c), declared(c, "tx_types")
            if TXTYPE_DIRS.get(slug):
                texp = {a for a, v in td.items() if v.get("status") in (None, "added", "modified", "inherited")}
                tmiss = {a for a in texp if a not in tf}
                tunl = {a for a in tf if a not in td and a > 0x04}
                for a in sorted(tmiss):
                    print(f"  MISSING  tx type 0x{a:02x} declared but not in source"); problems += 1
                for a in sorted(tunl):
                    print(f"  UNLISTED tx type 0x{a:02x} in source but not in chain.yaml"); problems += 1
                if not tmiss and not tunl:
                    print(f"  tx types ok  ({len(tf)} in source)")

            # --- transaction envelope: cross-check `present` against the extracted types ---
            env = (c.get("tx_types") or {}).get("envelope")
            ENV = set(range(0x00, 0x05))
            if env is not None and TXTYPE_DIRS.get(slug) and (tf & ENV):
                want = parse_present(env.get("present"))
                for a, v in td.items():
                    if a in ENV and v.get("status") in (None, "inherited", "modified", "added"):
                        want.add(a)
                # present must have a code path; a byte in source but not `present` is
                # the `removed` story (defined, network rejects) and is not an error
                missing = sorted(f"0x{a:02x}" for a in want - (tf & ENV) - {0x00})
                if missing:
                    print(f"  ENVELOPE mismatch: declares {missing} present but no type "
                          f"byte for it in source"); problems += 1
                else:
                    print(f"  envelope ok  ({len(want)}/5 EIP-2718 types)")

        # --- evidence rule, enforced. `src_doc:`/`src_live:` deliberately point
        # OUTSIDE the clone, so they are checked for shape, not for existence.
        raw = f.read_text()
        bad, nsym, nline, nopath = check_citations(
            raw, None if no_clones else roots(slug, c))
        bad += check_live(raw) + check_tx_auth(c) + check_liveness(c) + check_mothballed(c) + check_upstream_unmodified(c) + check_pinned_by(slug, c, no_clones)
        for b in bad:
            print(f"  {b}"); problems += 1
        if not bad and (nsym or nline):
            # no_clones cannot confirm a symbol at all, so it says what it did do
            # rather than borrowing the wording of a check it did not run
            print(f"  citations shape ok  {nline} line ref(s) well-formed"
                  if no_clones else
                  f"  citations ok    {nsym} symbol(s) confirmed, "
                  f"{nline} line ref(s) in range"
                  + (f", {nopath} citing no path" if nopath else ""))
        print(f"  evidence  {tally}")

    # --- ledgers: the post-quantum axes only, under the same evidence rule ---
    for f in ledger_files:
        slug = f.parent.name
        if only and slug not in only: continue
        c = yaml.safe_load(f.read_text())
        cl = c.get("client") or {}
        prov = provenance(c)
        for k in totals: totals[k] += prov[k]
        tally = "  ".join(f"{k}={v}" for k, v in prov.items() if v)
        raw = f.read_text()
        bad = (check_ledger(slug, c, known) + check_pq_tx(c) + check_crypto_migration(c)
               + check_tx_auth(c) + check_live(raw) + check_liveness(c)
               + check_contributions(c))
        print(f"\nledgers/{slug}  "
              + ("(documented — closed source)" if c["chain"].get("evidence") == "documented"
                 else f"({cl.get('name', '?')} {cl.get('version', '?')})"))
        for t in passed_targets(c):
            print(f"  TARGET PASSED  {t}  (re-read the source; not a failure)")
        if c["chain"].get("evidence") == "documented":
            for b in bad:
                print(f"  {b}"); problems += 1
            print("  SKIP    closed source, nothing to re-extract")
            print(f"  evidence  {tally or 'no facts recorded'}")
            skipped.append(slug)
            continue
        pin = cl.get("commit")
        if not re.fullmatch(r"[0-9a-f]{40}", str(pin or "")):
            bad.append(f"! NO PIN  client.commit is {pin!r}, want a 40-hex commit")
        elif no_clones:
            print(f"  pin declared  {pin[:8]}  (no clone to compare against)")
        else:
            r = repo(slug, c)
            if r is None:
                bad.append("! no clone — run tools/clone.sh")
            else:
                head = subprocess.run(["git", "-C", str(r), "rev-parse", "HEAD"],
                                      capture_output=True, text=True).stdout.strip()
                if head != pin:
                    bad.append(f"! PIN MISMATCH: clone {head[:8]}, ledger.yaml {pin[:8]}")
                else:
                    print(f"  pin ok  {head[:8]}")
        cb, nsym, nline, nopath = check_citations(raw, None if no_clones else roots(slug, c))
        bad += cb
        for b in bad:
            print(f"  {b}"); problems += 1
        if not cb and (nsym or nline):
            print(f"  citations shape ok  {nline} line ref(s) well-formed" if no_clones
                  else f"  citations ok    {nsym} symbol(s) confirmed, "
                       f"{nline} line ref(s) in range")
        print(f"  evidence  {tally}")

    print(f"\n{'=' * 60}")
    tot = sum(totals.values())
    if tot:
        mix = "  ".join(f"{k} {v} ({100 * v // tot}%)" for k, v in totals.items() if v)
        print(f"evidence mix across {tot} facts:  {mix}")
        print("  the aggregate tables merge these without distinction — by design, and")
        print("  reversible, because provenance is retained per fact in chain.yaml.")
        print("  `unrecorded` is evidence-free on purpose (SCHEMA.md); `none` is not —")
        print("  every `none` is a claim with no stated way of knowing it.")
    if skipped:
        print(f"documented rows (not verifiable, not drift): {', '.join(skipped)}")
    if unextracted:
        print(f"! NO EXTRACTOR, precompiles unchecked: {', '.join(unextracted)}")
        print("  these rows' precompile lists are taken on trust — write an extractor")
    if only:
        print(f"! PARTIAL RUN: only {', '.join(sorted(only))}. The tally above is "
              f"not the dataset's.")
    if no_clones:
        print("! --no-clones: NOTHING here was checked against source. The pinned "
              "clones are\n  the only thing that can catch drift; run "
              "`tools/clone.sh && tools/verify.py` locally.")
    print('DRIFT: ' + str(problems) + ' problem(s)' if problems
          else 'clean — chain.yaml is internally consistent (source NOT checked)'
          if no_clones else 'clean — chain.yaml matches source')
    return 1 if problems else 0

if __name__ == "__main__":
    sys.exit(main())
