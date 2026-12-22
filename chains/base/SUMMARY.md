# Base — precompiles that cannot be enumerated

**Chain ID 8453 · role: `fork` · upstream: [op-stack](../op-stack/SUMMARY.md) · baseline: Osaka**

Reference: [base/base `v1.7.0`](https://github.com/base/base) @ `05586284` — a
reth/op-reth-based client in Rust.

## First: the repo trap

`base/node` (68k stars, "Everything required to run your own Base node") is **Docker
packaging only**. It contains a `versions.env` pointing at the real client, `base/base`.
Reading the obvious repo would have produced a confidently empty row asserting Base
has no EVM divergence. It has more than any other OP-Stack descendant here.

## Base precompiles are not enumerable

This is the finding that breaks the dataset's own model. At the **Beryl** upgrade,
Base installs a `PrecompileLookup` (`crates/common/precompiles/src/lookup.rs`) that
resolves precompiles **by predicate over the address**, not from a fixed map:

```rust
pub fn from_address(address: Address) -> Option<Self> {
    let bytes = address.as_slice();
    if bytes[0] != 0xb2 || bytes[1..10] != [0u8; 9] { return None; }
    Self::from_discriminant(bytes[10])       // 0 = Asset, 1 = Stablecoin
}
```

Any address matching `0xb2` + nine zero bytes + a valid variant byte **is a
precompile** — roughly 2^72 addresses per variant, with the low bytes carrying token
identity. These are the B-20 native token precompiles.

Every other chain in this dataset has a precompile set you can list. Base has one you
can only *test membership in*. `PRECOMPILES.md` is an address-keyed table and is
structurally incapable of representing this; the row records a `dynamic_range` entry
with the predicate instead of pretending to enumerate. The same class of problem as
Arbitrum's Stylus: a chain diverging along an axis the schema has no column for.

Decompilers, tracers and static analysers that build a fixed precompile set are all
wrong on Base, and wrong *silently* — an unknown address looks like an ordinary
account.

## Five fixed precompiles, chain-ID-prefixed

| Address | Name |
|---|---|
| `0x8453…0001` | Activation |
| `0x8453…0002` | Policy |
| `0x8130…aa01` | Nonce (2D nonces; EIP-8430's `NONCE_MANAGER_ADDRESS`) |
| `0x8130…aa02` | TxContext |
| `0xB20F…0000` | B20Factory |

Base uses **its own chain ID (8453) as the address prefix** — a placement convention
no other chain here uses. Collision-free by construction, but only if everyone adopts
it, and BSC/Arbitrum/opBNB demonstrate that nobody has.

## Native account abstraction: EIP-8130 out, EIP-8430 in

**At v1.7.0 the EIP-8130 code is deleted.** Until v1.5.4 this section described Base's
enshrined EIP-8130: a closed set of native authenticators (secp256k1, raw P-256 and
WebAuthn P-256) behind the `0x79` type, and a Keystore that bound new keys to an existing
account. Base's docs said in October 2026 that it would ship **EIP-8430, "Base
Transactions"**, in Everest instead, and v1.7.0 does exactly that. The type byte, `0x79`,
and the Everest gate are unchanged; what sits behind them is a different transaction.

EIP-8430 at v1.7.0 brings 2D nonces with a **nonce-free mode** (replay protection by a
validity window of at most 30 s on chain), batched **call phases**, an optional **payer**
with its own signature domain, and one 7702-style **delegation** per transaction. Sender,
payer and replay-id digests are domain-separated by `0x7900`, `0x7901` and `0x7902`.

**It authenticates with secp256k1 only.** `sender_auth` is a bare 65-byte `r||s||v`, or
`K1_AUTHENTICATOR || r || s || v` for a named sender, and the named address must be the one
the signature recovers to. Any other authenticator is rejected. So the binding is back to
mainnet's `derived` on every path, and **the P-256 and WebAuthn signers this row used to
record are gone** — no longer pending, deleted. Tempo is now the dataset's example of
P-256 authorizing a transaction in the client.

**Cobalt went live on mainnet on 2026-09-30 18:00 UTC** and installed the two support
precompiles, NonceManager at `0x8130…aa01` and TxContext at `0x8130…aa02`. Both keep their
addresses under EIP-8430, so the infrastructure is callable on mainnet while `0x79` is not
submittable: *"Base transactions are gated behind Everest"*.

Everest also carries **gas-limit billing**: once it activates, every transaction is charged
for its full gas limit rather than the gas it used. It has no date.

**For post-quantum purposes this is a step back.** EIP-8130 had a scheme set its EIP said
would grow to post-quantum signers, and a key registry. EIP-8430 keeps the 20-byte
authenticator slot but fills it with secp256k1 alone and has no registry, so it neither
adds a post-quantum signer nor lets an account retire its key. Base's post-quantum roadmap
(native NIST verification and account migration targeted for Q1 2027) has not said what
replaces it. See the `pq_tx` section.

Base also supports EIP-7702, so two account-abstraction mechanisms will coexist once
Everest activates.

## Its own fork line

Beyond the OP Stack sequence (Bedrock → Jovian), Base has **Azul, Beryl, Cobalt, Denim,
Everest** plus the **Zenith** gate. `zombie` is gone: Zenith replaced it as the
never-activating gate.

| Upgrade | Mainnet | What it is |
|---|---|---|
| Azul | 2026-05-28 18:00 UTC | first Base-specific upgrade; Osaka pricing for MODEXP/P256VERIFY |
| Beryl | 2026-06-25 18:00 UTC | installs the dynamic B-20 precompile lookup |
| **Cobalt** | **2026-09-30 18:00 UTC** | NonceManager + TxContext precompiles, builder tx extensions. **Not** the `0x79` type |
| **Denim** | **2026-11-05 18:00 UTC, block 53556127** (Sepolia since 2026-10-21) | 200ms blocks, gas parameters scaled 10×, `BaseTime` predeploy, B-20 V3 |
| Everest | `None` on every network | declared since v1.5.1, still unscheduled at v1.7.0; holds EIP-8430 (`0x79`) and gas-limit billing |
| Zenith | `Never` | gate for future features; held EIP-8130's Keystore until v1.7.0 deleted it. Not runtime-activatable |

Base is **absent from the superchain-registry mainnet configs** in this snapshot —
unlike OP Mainnet and World Chain, whose activation timestamps are published there.
So fork *order* is verified from the `BaseUpgrade` enum, but timestamps are runtime
configuration and are not recorded rather than guessed.

## Denim: 200ms blocks and a clock that stays in seconds

**Live on mainnet since block 53556127**, the first block at or after 2026-11-05 18:00 UTC.
The last 2s block, 53556126, is stamped 1793901599. From 53556127 on, the gas limit is 40,000,000 and
the BaseTime deposit sits at `tx[1]`. Over the 100,000 blocks to 55270259, `block.timestamp`
advanced 20,000s and `BaseTime.timestampMs()` advanced 20,000,000ms: 200ms per block exactly.

`block.timestamp` does not gain precision. Blocks 53556127 to 53556131 all report
1793901601, five to a second. Three things follow:

- **Time is not block count.** Five blocks share one timestamp, and code holding block-count
  constants written for 2s blocks runs ten times faster.
- **`tx[1]` is now a system deposit.** Every block calls `setTimestampMillisPart` on
  `BaseTime` at `0x4200…0030`, ahead of user transactions.
- **`BaseTime` is wrong during `tx[0]`.** The client says so: 200ms behind within a second,
  800ms ahead at rollover.

At the first Denim block the gas limit is divided by 10 and the EIP-1559 denominator
multiplied by 10, and mainnet did exactly that. The gas limit went from 400,000,000 to
40,000,000. The Holocene `extraData` denominator went from 100 to 1000, with elasticity 5 and
the Jovian minimum base fee of 5,000,000 wei both unchanged. The first base-fee step after
the boundary, +8,447 wei on 21,516,598 gas used, is what denominator 1000 predicts.
`BaseTime.timestampMs()` reverts with "Proxy: implementation not initialized" at 53556126
and answers 1793901601000 at 53556127.

**PREVRANDAO now repeats for 60 blocks, not five or six.** It is still the L1 origin's
RANDAO mix, shared by every L2 block in one 12s L1 epoch, and an epoch now holds 60 Denim
blocks.

## Contrast with OP Mainnet

Same upstream, same OP Stack, and OP Mainnet's delta file is **empty**. Base
reimplements the EVM layer in Rust, adds five fixed precompiles plus an unbounded
dynamic range, native AA with its own tx type, and four bespoke forks. "Runs the OP
Stack" constrains a chain far less than it sounds like it does.

## Re-verify

```
git clone --depth 1 --branch v1.7.0 https://github.com/base/base
sed -n '60,80p' crates/common/precompiles/src/b20_factory/variant.rs   # the predicate
sed -n '1,50p'  crates/common/precompiles/src/lookup.rs                # BerylLookup
grep -rn "pub const ADDRESS: Address" crates/common/precompiles/src/*/storage.rs
sed -n '1,20p'  crates/common/consensus/src/transaction/tx_type.rs     # 0x79
grep -n K1_AUTHENTICATOR crates/common/consensus/src/transaction/base_tx/constants.rs  # the only authenticator
```
