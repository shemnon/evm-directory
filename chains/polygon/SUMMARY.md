# Polygon PoS — zero custom precompiles, eleven repriced ones

**Chain ID 137 · role: `fork` · upstream: go-ethereum · baseline: Prague**

Reference: [0xPolygon/bor `v2.13.1`](https://github.com/0xPolygon/bor) @ `697f18b4`.
Heimdall (consensus/checkpointing) is a separate component, not cloned.

## Salvador: a hard fork that took 70.49M POL out of five keys' control

Salvador (mainnet block 99034200, 2026-12-14; Amoy 54483500) changes no EVM rule. Its
whole content is a `BlockAlloc` entry, and Bor's `changeContractCodeIfNeeded` applies it
during block processing: five **externally owned accounts** named in the PIP on blocked
Polymarket/Binance-incident addresses get a 344-byte "Sweeper" runtime. Their balances are
untouched at the fork block (archive reads either side: 46.63M, 15.33M, 4.30M, 4.24M and
3.05 POL). Two methods: `RECOVERY()` returns a baked-in address, and `sweep()` sends
`SELFBALANCE` to it **with no caller check**. Two bytecode variants exist. The largest
account's points at `0xd9fd39103674cb061d64d9c3b73b878dbe610b80`, which is itself an EOA.
The other four point at the 171-byte contract `0x4df687032b087e3e922d7cbba38af4fbb026eedc`.
The largest balance was swept in an ordinary transaction at block 99157038
(2026-12-16 17:11 UTC). All five are empty now.

So the fork moved no value itself. What it did without a transaction was take spending
control away from five private keys, by turning their accounts into contracts (EIP-3607).
This is the same mechanism as Gnosis's Balancer fork, applied to more accounts and far more
value. The address list sits in chain config, not code, so a balance-write search of the
client (`tools/balancescan.py`) cannot see it. Re-pin note: v2.12.x and v2.13.1 change
no other consensus rule (v2.13.1 is explicitly "not a hardfork"); Hampi is still
unscheduled. No PQ code in this release.

## PIP-88: a systematic gas surcharge

Polygon adds **no precompile addresses**. It reprices eleven of mainnet's, at the same
addresses, with identical semantics. From `params/protocol_params.go:76-204`, with the
multipliers taken from the source's own comments:

| Precompile | Multiplier |
|---|---|
| BN256 add | ×3.6 (540 vs 150) |
| BN256 scalar mul | ×2.1 (12600 vs 6000) |
| BN256 pairing | ×1.5 base and per-point |
| BLS12-381 G1 add | ×2.8 |
| BLS12-381 G1 mul | ×6.1 (k=1) |
| BLS12-381 G2 add | ×2.7 |
| BLS12-381 G2 mul | ×6.4 (k=1) |
| BLAKE2F | **GFROUND 22 vs 1 — ×22 per round** |
| COLD_SLOAD | ×2.6 (5460 vs 2100) |
| COLD_SSTORE | ×1.4 |

Calls succeed, return identical results, and cost up to 22× more. Gas benchmarks, DoS
models and proof-cost estimates calibrated on mainnet are simply wrong here, and
nothing reverts to signal it.

This is the third distinct flavour of same-address divergence in the dataset: OP Stack
**caps inputs** (changing whether a call succeeds), Avalanche **omits features**
(changing what exists), Polygon **reprices** (changing only cost). The third is the
hardest to notice.

## `0x0a` is absent

The Chicago precompile set has no KZG point evaluation — the address is simply not in
the map. Contrast Avalanche, which *keeps* Cancun's blob machinery and pins blob gas
to zero. Two chains, both without blobs, two different absences.

## Two system-contract collisions with BSC

| Address | Polygon | BNB Smart Chain |
|---|---|---|
| `0x…1000` | **ValidatorContract** | **ValidatorContract** |
| `0x…1001` | StateReceiverContract | SlashContract |

`0x…1000` is called `ValidatorContract` on **both chains**, with different code and
different ABIs. That is the most confusing possible collision: an address-and-name
match that is not a behaviour match. Anything resolving contracts by name-plus-address
across chains gets it wrong in the direction of appearing correct.

At **Uburu** (block 96787900) the StateReceiver at `0x…1001` was replaced. Each
state-sync receiver now gets the gas set by an owner-controlled oracle
(`0x5e3a…2147`), live at **160,000**, where every receiver used to get a flat
5,000,000. The limit can change without a fork, up to the 5M cap.

## `0x7f` — the last type byte

`StateSyncTxType = 0x7f` (`core/types/transaction.go:54`) bridges L1 state into
Polygon. `0x7f` is the **final legal EIP-2718 type byte** — `0x80`+ collides with RLP
list prefixes — directly adjacent to OP Stack's `0x7e`.

Across the dataset the top of the type space is being consumed downward — Arbitrum
`0x78`, Base `0x79`, OP Stack `0x7e`, Polygon `0x7f` — while mainnet grows upward from
`0x04`. Two allocation frontiers moving toward each other, with no registry between them.

## Fork mapping: a fourth mechanism

Polygon gates Ethereum forks on **block numbers**: `ShanghaiBlock` 50523000,
`CancunBlock` 54876000, `PragueBlock` 73440256. Its own Bor forks are block-numbered
too — Jaipur, Delhi, Indore, Ahmedabad, Bhilai, Rio, Madhugiri(+Pro), Dandeli,
Lisovo(+Pro), Giugliano, Chicago, Valencia, Austin.

That makes four mechanisms across nine chains: OP Stack enforces timestamp equality,
Avalanche assigns timestamps, Arbitrum gates on ArbOS version, Polygon uses block
numbers. Any tool that assumes "fork activation is a timestamp" fails on two of them.

No `OsakaBlock` is set for mainnet — yet the **Chicago** set enables EIP-7823/7883
MODEXP and EIP-7951 P256VERIFY. Osaka-era precompile behaviour without the Osaka fork,
the same out-of-order adoption as Avalanche's Granite.

## The one transaction nobody signs, and its two disagreeing senders

Signing on Polygon is stock geth — secp256k1, one signer, `derived` key binding, and
PIP-88 touched none of it. Bor block sealing and Heimdall checkpoint signatures are
*consensus* signing: they authorize blocks and L1 checkpoints, never a transfer from a
Polygon account.

`StateSyncTx` (`0x7f`) is the exception, and it is the opposite of an exotic signature
scheme — it has **no signature at all**. `rawSignatureValues` returns `(0,0,0)` and
`setSignatureValues` *panics*, so the type cannot be signed even in principle. It is
built by the consensus engine inside `Bor.Finalize` from Heimdall-bridged L1 events.

The trap is that it has **two senders and they are different on purpose**:

| Where you look | `from` |
|---|---|
| `eth_getTransactionByHash` / explorers | `0x0000…0000` (zero address) |
| the EVM that actually executed it | `params.BorSystemAddress` = `0xffff…fffe` |

`eip2930Signer.Sender` special-cases the type and returns the zero address so downstream
tooling does not break; execution and `debug_` tracing use the system address. Neither
is backed by a key. Any reconciliation that trusts the RPC `from` for `0x7f` is
attributing bridged L1 value to the zero address.

## Re-verify

```
git clone --depth 1 --branch v2.13.1 https://github.com/0xPolygon/bor
sed -n '274,295p' core/vm/contracts.go        # Chicago set; note no 0x0a
sed -n '74,90p;190,206p' params/protocol_params.go   # PIP-88 multipliers
sed -n '405,440p' params/config.go            # mainnet blocks + system contracts
sed -n '49,55p' core/types/transaction.go     # StateSyncTx 0x7f
```
