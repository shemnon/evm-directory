# Arc — the same brief as Tempo, the opposite answer

Client pinned: `circlefin/arc-node` **v0.9.0**, commit
`69280c041718ae59a638fb4dd5744e70a12cf5b0`, Rust, built on reth **v2.8.1** through
Circle's mirror `circlefin/arc-reth` **tag v2.8.1-arc.3**. That tag is upstream v2.8.1
plus three backported upstream fixes and nothing Arc-specific; the previous pin used
`paradigmxyz/reth` v2.2.0 directly. Apache-2.0.

**Zero9 activated on mainnet at block 36507326 (2026-12-15 15:00 UTC).** See section 10.

**Mainnet (5042) is live, and has been since May 2026.** `https://rpc.mainnet.arc.io`
answers for chain 5042, with genesis dated 2026-05-12 and block 1 dated 2026-05-15. Circle
described a private mainnet in August and announced the public launch for 2026-09-16.
Live facts are from mainnet at block **36507326** (`0x22d0ebe`, the first Zero9 block,
2026-12-15), re-read there after the fork, unless they name another block or the testnet,
5042002. Measurements tied to particular accounts and transactions (the balance floor, the
two-log transfer, the miner payout) keep the 2026-11-04 blocks they were taken at.

**This row called itself prelaunch until 2026-11-04.** It watched
`https://rpc.arc.network`, a hostname that never resolved, and read that as a chain that
did not exist. Arc's docs had moved to `docs.arc.io` and published the real endpoint.
Replaying the row against mainnet then corrected four other claims, marked below: when
Zero7 and Zero8 activated, whether plain transfers emit EIP-7708 logs, the precompile
marker byte, and two code sizes.

Tempo and Arc were briefed as the same problem — *what happens to the EVM when the
gas asset is a 6-decimal stablecoin*. They answer it in opposite directions, and
having both rows is worth more than either alone.

- **Tempo deleted the native asset.** `value` is rejected at admission, `BALANCE`
  is permanently zero, gas is settled in a token precompile, and the base fee is
  denominated in a unit that is not any asset.
- **Arc kept the native asset and made it USDC.** `msg.value` works. `BALANCE`
  works. `CALL` with value works. `baseFeePerGas` is 18-decimal units of the coin.
  The EVM is untouched.

Arc's cost is not a missing feature. It is a **duplicated unit**.

---

## 1. The ERC-20 balance is a floored copy of the real one

The native coin is 18-decimal. The ERC-20 view of it — `NativeFiatToken` at
`0x3600…0000`, symbol `"USDC"` — reports **6 decimals**. Measured at the pinned
block, on three unrelated accounts:

| account | `eth_getBalance` | `USDC.balanceOf` |
|---|---:|---:|
| `0xd9153d9a…` (proposer) | 35131686861142866688282 | 35131686861 |
| `0x994d7313…` (recipient) | 92672261265336915910 | 92672261 |
| `0x8568d2a6…` (sender) | 13728503694425242822 | 13728503 |

The relationship is `balanceOf(a) == eth_getBalance(a) // 10^12` — **integer
division, exact in none of the three cases.** Minting happens in whole
microdollars (`totalSupply` does divide exactly: 1183563569272467 × 10¹²) but gas
refunds and priority fees are arbitrary wei, so live accounts accumulate
sub-microdollar dust that the token interface cannot see and cannot move.
`transfer`ring your entire ERC-20 balance does not empty your account, and any
reconciliation treating the ERC-20 view as authoritative will find unexplained
residue forever.

Nothing about this is in the pinned Rust. The 10¹² flooring lives in the
`NativeFiatToken` Solidity contract, whose **source is not in this repository** —
the client knows only its address, as a constant the precompiles compare `caller`
against. This finding is `src_live:` only, and that is recorded as such.

## 2. One transfer, two `Transfer` events, two different amounts

Transaction `0xfec9562d…` at block 29537465 is an ordinary ERC-20
`transfer(0x994d7313…, 92670043)` to `0x3600…0000`. Its receipt carries **two logs**:

```
log[0]  address 0xfffffffffffffffffffffffffffffffffffffffe   (EIP-7708 system address)
        Transfer(from, to)  data = 92,670,043,000,000,000,000
log[1]  address 0x3600000000000000000000000000000000000000   (the USDC ERC-20)
        Transfer(from, to)  data = 92,670,043
```

Same movement. Same topic hash. Two amounts, 10¹² apart. An indexer that
subscribes to the `Transfer` topic without filtering by address double-counts
every native movement on this chain *and* mis-scales one of the two copies.

Arc adopts **EIP-7708** (native transfers emit ERC-20-shaped logs), which is not on
mainnet Ethereum, because when the native coin *is* a stablecoin you want native
movement to be indexable like a token. **Adoption is wider than this row used to say.**
The log comes from `SELFDESTRUCT`, the NativeCoinAuthority paths and
`before_frame_init`, so a plain value transfer to an EOA emits it too, as
`0x30569396…` at block 29537853 shows. Self-transfers do not.

## 3. The base fee lives in `extraData`

From the Zero5 hardfork, the header's `extraData` must be **exactly 8 bytes**, and
those bytes are the base fee the *child* block must use:

```rust
// crates/execution-validation/src/consensus.rs
fn arc_validate_extra_data_format(…)   // "invalid extra_data length {len}: must be 8 bytes"
let Some(expected_base_fee) = decode_base_fee_from_bytes(parent.extra_data()) else { … };
// … and the child's base_fee_per_gas must match exactly
```

Observed: `extraData = 0x00000004a817c800` = 20,000,000,000, and
`baseFeePerGas = 0x4a817c800` = the same number. A header field that mainnet leaves
free-form for client vanity strings is consensus-critical here, and the usual
"decode extraData as UTF-8 to identify the client" heuristic returns garbage.

## 4. The fee market: EMA-smoothed, fixed-point, and governed by a contract

Three changes to EIP-1559 at once:

1. The controller input is an **exponential moving average** of gas used,
   `(1-α)·G[t-1] + α·G[t]`, not the parent's raw figure — so the base fee tracks a
   trend rather than one block. `determine_ema_parent_gas_used`.
2. `max_change_denominator` and `elasticity_multiplier` are replaced by fixed-point
   `k_rate` and `inverse_elasticity_multiplier` against a scale of 10,000, letting
   the gas target be an arbitrary fraction of the gas limit instead of exactly half.
   `arc_calc_next_block_base_fee`.
3. The result is **bounded by `FeeParams` read out of a contract**.
   `retrieve_fee_params` calls ProtocolConfig at `0x3600…0001` from the system
   address, and the block gas limit comes from the same contract's storage. Probing
   the ERC-7201 gas-limit slot at the pinned block returns `0x1c9c380` = 30,000,000
   — exactly the header's `gasLimit`. ProtocolConfig is an **ERC-1967 proxy**, so
   the gas limit and the fee-market bounds are upgradeable by whoever holds the
   proxy admin, with no client release.

**Nothing is burned.** `reward_beneficiary` overrides EIP-1559 and credits the base fee
and the priority fee to the block's beneficiary. Three blocks near 29537893 confirm it: in
each one the miner's balance rose by exactly the sum of `gasUsed × effectiveGasPrice` over
its receipts, and no transaction in them touched the miner. So on Arc the base fee is
validator income in USDC, not a supply sink.

The base fee held flat at 20 gwei across the probed window, with `gasUsedRatio` between
0.008 and 0.034. Block use is far below any target, so that window does not test the
smoothing.

## 5. A blocklist that reaches into block validity

`NativeCoinControl` at `0x1800…0001` holds a blocklist, and its effects are not
confined to the precompile:

- **Pre-execution, per transaction.** `check_blocklist` rejects if the caller is
  blocklisted, or — when `value != 0` — if the recipient is. Before nonce, before
  execution.
- **Inside SELFDESTRUCT.** The Arc instruction checks both the executing address
  and the beneficiary and fails with `"Blocked address"`.
- **Per block.** `validate_beneficiary_not_blocklisted` SLOADs the *block
  proposer's* blocklist slot and **rejects the entire block** if it is set (Zero5+).
  A validator that gets blocklisted stops being able to produce valid blocks.

The SLOADs are **unmetered** — a documented choice ("Blocklist SLOADs are unmetered
— no extra gas is added for blocklist checks"), which matters for worst-case
block-validation cost modelling.

Then there is a **second, independent blocklist** — and at v0.8.1 it stopped being
node configuration. The `--arc.denylist.address` / `--arc.denylist.storage-slot`
flags are **gone**. `ArcChainSpec::denylist_address` resolves the address from the
chain id against four hardcoded constants, and the doc comment is explicit that
changing one takes "a change and a rebuild, not a CLI flag":

| network | Denylist address |
|---|---|
| localdev | `0x36059b61…34221` |
| devnet | `0x36061d38…e2993` |
| testnet | `0x360b451b…777757` |
| **mainnet** | **`0x3600…0004`** — "the next system-contract slot, deployed in genesis" |

An unrecognised chain id returns `None`, and the caller must reject that chain spec
at startup: **there is no denylist-free Arc node.** So this row's config-switchable
warning no longer applies — the divergence became network-wide and unavoidable rather
than per-operator, which is a stronger claim, not a weaker one.

It is deployed: `eth_getCode` on mainnet's address returns **1494 bytes** at genesis and
at the pinned block.

## 6. `msg.sender` is not proof of a signature (Zero7)

`CallFrom` at `0x1800…0003` is a **subcall precompile** — a category this dataset
has not carried. It is not in the precompile map at all; it lives in a separate
`SubcallRegistry` because it has to run a child EVM call and post-process the
result. Its interface is:

```solidity
function callFrom(address sender, address target, bytes calldata data)
    external returns (bool success, bytes memory returnData);
```

It executes `target` with `msg.sender == sender`. The guard is an allow-list of
**two hardcoded CREATE2 addresses compiled into the node**:

```rust
AllowedCallers::Only(HashSet::from([MEMO_ADDRESS, MULTICALL3_FROM_ADDRESS]))
```

Both are deployed on mainnet, from blocks 3087090 and 3087061, and CallFrom has answered
since Zero7 at block 20156410. This does not change *who authorizes a transaction* —
that is still one secp256k1 signature — but it does mean `msg.sender` inside a
called contract is not evidence that that address signed anything, which is an
assumption a great deal of Solidity rests on. The allow-list is in consensus code,
not on chain, so it cannot be inspected or changed from the chain.

## 7. The first post-quantum precompile in the dataset

`0x1800…0004`: `verifySlhDsaSha2128s(bytes vk, bytes message, bytes sig)` — FIPS 205
SLH-DSA-SHA2-128s, hash-based post-quantum signatures. It costs 230,000 base gas plus a
per-word message charge, and the doc comment calls it experimental. That comment also
says "Zero6-gated", but the provider registers it whatever the fork, at v0.8.2 and v0.9.0
(open PR #389 would add the gate back). Mainnet has had Zero6 since genesis, so nothing
there depends on it. It is `authorizes: never`, which is the
ordinary state of a verifier precompile — and worth stating precisely because the
Tempo row, written from the same brief, shows the *opposite* pairing on the same
axis (a scheme that authorizes with no verifier to match).

## 8. Zero7 and Zero8 activated on a running mainnet

`ARC_MAINNET_HARDFORKS` gives chain 5042 Zero3, Zero4, Osaka, Zero5 and Zero6 at genesis,
then Zero7 and Zero8 at the same timestamp, `1789052400` (2026-09-10 15:00 UTC). This row
used to read that as "active from the first block". **Mainnet was already past block 20
million.** The first block at that timestamp is **20156410**, and the change is visible
at exactly that height:

| Probe | Block 20156409 | Block 20156410 |
|---|---|---|
| `eth_call` to CallFrom, empty calldata | `OpcodeNotFound` | `unauthorized caller` |
| SELFDESTRUCT to a warmed target, 5,100 gas | fails | succeeds |
| DELEGATECALL to `storeGasValues` on 0x1800…0002, from the system caller | 2,619 gas | 2,819 gas |
| fee credited to a beneficiary that self-destructed in the tx | accepted | invalid tx |

The last three probes are specific to Zero8. Its SELFDESTRUCT handler counts a target
warmed earlier in the transaction as warm. A rejected delegatecall now pays the 200-gas
early-revert penalty; the revert reason, "Delegate call not allowed", is the same on both
sides, and a non-system caller ("Invalid caller") pays 2,819 at every height, which shows
the harness measures the penalty and nothing else. The beneficiary test uses
`blockOverrides` to make the coinbase a contract that the transaction creates and
self-destructs; from Zero8 on the call fails with "Cannot increase the balance of
selfdestructed account". Testnet took Zero8 alone at block 60260874, and shows all three
flips there. Two controls held at every height: an unwarmed target with 5,100 gas fails, and a
warmed target with 8,000 gas succeeds.

Both networks ran the same fork set from 2026-09-10 until testnet took Zero9 on
2026-12-07. Testnet reached Zero7 in June and Zero8 on 2026-09-03, so it is earlier rather
than different.

The activation *mechanism* is mixed too: Zero3/Zero4 by block; Zero5/Zero6 by block
on mainnet but by **timestamp** on testnet; Zero7+ by timestamp everywhere. The
client explains why — a block-based fork declared after a timestamp fork breaks
`ForkFilter`'s BTreeMap ordering and corrupts the EIP-2124 fork id — and
`is_arc_fork_active` has to OR both checks, "because a bare
`is_fork_active_at_block` silently returns false for timestamp-activated forks, so
the corresponding EVM/validation behaviour would never trigger."

## 9. `baseline_fork` is Osaka, and the client's own comments say Prague

The `ArcHardfork` enum annotates its variants "align to Ethereum Prague". The
schedule does not agree: `BASE_FORKS` stops at Prague and every network table then
inserts `EthereumHardfork::Osaka` — at `Timestamp(0)` for mainnet, at 1779890400 for
testnet — paired with Zero5. Confirmed on mainnet: P256VERIFY answers at `0x0100` with
EIP-7951 empty-on-invalid semantics, and the client asserts the negative case too
(`test_p256_precompile_not_available_with_prague`).

Source over comment, as usual.

## 10. Zero9: an Ed25519 verifier, and no EIP-8141

v0.9.0 adds Zero9: testnet at `1796655600` (2026-12-07 15:00 UTC, first block 76096618),
mainnet at `1797346800` (2026-12-15 15:00 UTC, **first block 36507326**). It changes three
things, none of them the envelope or the jump table:

| Change | Mainnet 36507325 | Mainnet 36507326 | Testnet 76096617 / 76096618 |
|---|---|---|---|
| `verifyEd25519` at 0x1800…0006, RFC 8032 test 1 | `OpcodeNotFound` | `true` | `StackUnderflow` / `true` |
| the same, identity-point key | — | `Small-order verifying key` | — |
| SLH-DSA call with a 31-byte key, 30,000 gas | out of gas | `Invalid verifying key length` | out of gas / `Invalid verifying key length` |
| value-bearing CREATE to a blocklisted address | included, frame reverts | invalid tx | source only |

`eth_getCode` at 0x1800…0006 returns `0xef` on both sides of the fork, since genesis
reserved the byte, so the code does not mark the activation.

The Ed25519 precompile uses ZIP-215 through `ed25519-consensus`, the crate Malachite uses
for validator signatures, and adds the consensus key-admission rule, so small-order keys
revert. It costs 25,000 base gas plus 22 per message word. It is the first time contracts
can check the curve Arc's validators sign with. It is classical, not post-quantum.

**EIP-8141 is not in the code.** Arc's post-quantum page says native wallet signing "will
likely implement EIP-8141 frame transactions once the EIP is finalized", with the roadmap
row marked "In progress". As of 2026-12-14:

- arc-node v0.9.0 and main have no 8141 transaction variant.
- `alloy-eip8141` appears in the lockfile only as a dependency of `alloy-eips`.
- Opcodes 0xaa and 0xb0–0xb3 are invalid on both networks.
- No PR or branch in arc-node, arc-reth or arc-foundry mentions 8141 or frame
  transactions; GitHub code search across `circlefin` finds only hex strings that happen
  to contain "8141".

The one new envelope type is **0x77, a protocol "system transaction"** that decodes but is
refused by both the txpool and the EVM handler, with no fork gate. It is groundwork for
something unannounced, and it is not a frame transaction.

## Smaller findings worth the line

- **`parentBeaconBlockRoot` is the parent block hash.** Not zero, not a beacon
  root. The EIP-4788 ring-buffer contract holds no code, so nothing consumes it,
  and no contract can read the value back. Anyone treating a non-zero value as
  evidence of a beacon chain is wrong here.
- **`eth_getCode` at an Arc precompile returns one byte, and the networks disagree.**
  Mainnet returns `0xef` and testnet `0x01`, each with `EXTCODESIZE == 1`, while the
  inherited Ethereum precompiles return `0x`. This row used to say `0x01` because only the
  testnet had been probed. Mainnet's genesis file writes `0xef` with nonce 1 across all 256
  addresses from `0x1800…0000` to `0x1800…00ff`, far more than the five in use. It is the
  same byte Tempo writes.
- **KZG works on a chain that rejects blobs**, exactly as on Tempo — `0x0a` is
  present and errors on garbage while `.no_eip4844()` keeps blob transactions out
  of the pool. Note the removal here is *weaker* than Tempo's: it is a mempool
  policy, not an envelope that lacks the variant.
- **No Arc-specific transaction type exists.** For a chain whose pitch is
  stablecoin payments, that is a real finding: no fee-payer type, no sponsored
  type, no batch type. Batching and sender-spoofing are ordinary transactions to
  the Multicall3From contract. 209 transactions across 50 blocks were `{0x0: 61,
  0x2: 148}`, with one `0x04` seen in the 430 blocks before that.
- **Receipts are stock.** No added fields, in contrast to Tempo's `feeToken` and
  `feePayer`.
- **The supply authority is one upgradeable contract.** The NativeCoinAuthority
  precompile refuses any caller other than `0x3600…0000`, and that address is a proxy
  whose `implementation()` returns `0xc6ad664a…`; its ERC-1967 slot is empty. Mint, burn, blocklist and the ERC-20 interface all sit behind one
  upgrade key.

## Not established here

- **The `NativeFiatToken` Solidity source.** Not in this repository. The 6-decimal
  ERC-20 view, the 10¹² flooring, and the mint/blocklist authorisation logic are
  established by live probe and by the precompile's `ALLOWED_CALLER_ADDRESS` check
  only — the contract itself is a black box with 1,798 bytes of runtime.
- **EIP-4895 withdrawal handling.** The list is empty with the empty-trie root, but
  unlike Tempo no active rejection was traced. `unrecorded`.
- **EIP-2930 (`0x01`).** Not observed in the scanned range and nothing in the client
  excludes it. `unrecorded` rather than assumed inherited.
- **EIP-7623.** Not traced. `unrecorded`.
- **The running version.** `web3_clientVersion` returns only `arc/v1` on both networks,
  so the pinned tag cannot be matched to what validators run — the gap Tempo's row was
  able to close.

## What this contradicts elsewhere in the dataset

- **"Stablecoin gas chain" is not one category.** Arc and Tempo share a pitch, a
  consensus family, a language and an execution client, and diverge completely on
  the question that matters. Any aggregate row that groups them will be wrong about
  one of them.
- **`eth_getCode` at a precompile depends on the network as well as the chain.** Arc
  writes `0xef` on mainnet and `0x01` on testnet. With Tempo's `0xef`, two of the newest
  rows in the dataset both write fake code at precompile addresses *as a marker*, not as an ABI stub — a different pattern
  from Flare/Sonic/Cosmos EVM/Moonbeam and one that a size heuristic cannot
  separate from a genuine one-byte contract.
- **Header `extraData` can be consensus data.** Any tool that reads it as a client
  identity string is wrong on this chain.

---

## Re-verify

```sh
cd /Volumes/TendiesTown/EVM-Directory/chains/arc/repos/arc-node
git rev-parse HEAD          # 69280c041718ae59a638fb4dd5744e70a12cf5b0
git describe --tags         # v0.9.0
grep -n 'reth-chainspec' Cargo.toml    # circlefin/arc-reth, tag = "v2.8.1-arc.3"

# 1/2. the native coin is 18-decimal; the ERC-20 view is a separate contract
grep -n -A3 'NATIVE_FIAT_TOKEN_ADDRESS' crates/precompiles/src/helpers.rs
grep -n 'ALLOWED_CALLER_ADDRESS' crates/precompiles/src/native_coin_authority.rs
grep -n '18 decimals' contracts/src/mocks/PrecompileCallCode.sol
ls contracts/src        # note: no NativeFiatToken.sol — the ERC-20 is not in this repo

# 2. EIP-7708 logs, and where they are (and are not) emitted
sed -n '/create_eip7708_transfer_log/,/^}/p' crates/evm/src/log.rs
grep -rn 'create_eip7708_transfer_log\|create_native_transfer_log' crates/evm/src crates/precompiles/src
grep -n 'fn before_frame_init\|amsterdam_eip7708_disabled' crates/evm/src/evm.rs

# 3. base fee in extraData
grep -n -A8 'fn encode_base_fee_to_bytes' crates/execution-config/src/gas_fee.rs
grep -n -B2 -A12 'fn arc_validate_extra_data_format' crates/execution-validation/src/consensus.rs

# 4. EMA smoothing, fixed-point 1559, contract-governed params
grep -n -A20 'fn determine_ema_parent_gas_used' crates/execution-config/src/gas_fee.rs
grep -n -A20 'fn arc_calc_next_block_base_fee' crates/execution-config/src/gas_fee.rs
grep -n 'BASE_FEE_CONFIG_MAINNET\|BASE_FEE_CONFIG_TESTNET\|block_gas_limit_config' \
     crates/execution-config/src/chainspec.rs
grep -n 'PROTOCOL_CONFIG_ADDRESS\|fn retrieve_fee_params\|fn determine_bounded_base_fee' \
     crates/execution-config/src/protocol_config.rs

# 5. the two blocklists
grep -n -A20 'fn check_blocklist' crates/evm/src/handler.rs
grep -n 'Blocklist SLOADs are unmetered' crates/evm/src/handler.rs
grep -n -A25 'fn validate_beneficiary_not_blocklisted' crates/evm/src/executor.rs
grep -n -A10 'fn denylist_address' crates/execution-config/src/chainspec.rs
grep -n 'DEFAULT_DENYLIST_ERC7201_BASE_SLOT\|ERR_DENYLISTED_ADDRESS' \
     crates/execution-config/src/addresses_denylist.rs

# 6. CallFrom and its two hardcoded callers
grep -n -A12 'fn build_subcall_registry' crates/evm/src/evm.rs
cat crates/execution-config/src/call_from.rs | tail -10

# 7. the post-quantum precompile
grep -n -A10 'interface IPQ' crates/pq-precompile/src/lib.rs   # moved crate in v0.8.0
grep -n -A6 'PQ_ADDRESS =>' crates/precompiles/src/precompile_provider.rs   # no Zero6 guard

# 10. Zero9: Ed25519 verifier, PQ length check first, CREATE blocklist; 0x77 refused
grep -n 'ZERO9' crates/execution-config/src/hardforks.rs
grep -n -A3 'fn ed25519_enabled' crates/precompiles/src/ed25519.rs
grep -n -B2 -A8 'zero9_active' crates/pq-precompile/src/lib.rs
grep -n -A4 'TxKind::Create if' crates/evm/src/handler.rs
grep -n 'system transactions are not supported' crates/evm/src/handler.rs
grep -rn -i 'eip8141' crates/ || echo 'no 8141 code'

# 8/9. two fork schedules; Osaka despite the "Prague" comments
sed -n '/pub static ARC_MAINNET_HARDFORKS/,/^});/p' crates/execution-config/src/hardforks.rs
sed -n '/pub static ARC_TESTNET_HARDFORKS/,/^});/p' crates/execution-config/src/hardforks.rs
grep -n 'align to Ethereum Prague' crates/execution-config/src/hardforks.rs
grep -n 'HARDFORK_.*_ACTIVATION_TESTNET' crates/execution-config/src/hardforks.rs
grep -n -A12 'fn is_arc_fork_active' crates/execution-config/src/hardforks.rs

# SELFDESTRUCT override; blobs off at the pool
grep -n -B6 -A10 'fn arc_network_selfdestruct_impl' crates/evm/src/opcode.rs
grep -n 'no_eip4844' crates/execution-txpool/src/pool.rs

# precompile addresses, as the contracts see them
cat contracts/src/Precompiles.sol | tail -10
grep -c '"code": "0xef"' assets/mainnet/genesis.json
```

```sh
# MAINNET (5042), read-only
RPC=https://rpc.mainnet.arc.io
B=0x1c2b665          # 29537893
call() { curl -s -X POST $RPC -H 'Content-Type: application/json' \
         -d "{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"$1\",\"params\":$2}"; echo; }

call eth_chainId '[]'                 # -> 0x13b2 (5042)
call web3_clientVersion '[]'          # -> "arc/v1" — no version detail, cannot match the tag
call eth_getBlockByNumber '["0x1",false]'   # timestamp 2026-05-15, so not prelaunch
tools/livecheck.py arc --deep         # the same identity and head checks, as a maintenance gate

# THE headline: the ERC-20 view is floor(native / 10^12), exact in none of these
for a in d9153d9a997626d812a18dd64ee1eb1d45454123 \
         994d73136cb37959e295b49d36c104f3e4b4ebd2 \
         8568d2a61b91a6166791efda9cb5e641c836d24d; do
  call eth_getBalance "[\"0x$a\",\"$B\"]"
  call eth_call "[{\"to\":\"0x3600000000000000000000000000000000000000\",
                   \"data\":\"0x70a08231000000000000000000000000$a\"},\"$B\"]"
done
# 35131686861142866688282 / 35131686861
#    92672261265336915910 / 92672261
#    13728503694425242822 / 13728503

call eth_call '[{"to":"0x3600000000000000000000000000000000000000","data":"0x313ce567"},"0x1c2b665"]' # 6
call eth_call '[{"to":"0x3600000000000000000000000000000000000000","data":"0x95d89b41"},"0x1c2b665"]' # "USDC"
call eth_call '[{"to":"0x3600000000000000000000000000000000000000","data":"0x18160ddd"},"0x1c2b665"]' # 6dp
call eth_call '[{"to":"0x1800000000000000000000000000000000000000","data":"0x18160ddd"},"0x1c2b665"]' # 18dp
#   the second is exactly the first x 10^12
call eth_call '[{"to":"0x3600000000000000000000000000000000000000","data":"0x5c60da1b"},"0x1c2b665"]' # implementation()

# one transfer, two Transfer logs, two amounts
call eth_getTransactionReceipt '["0xfec9562d882eff1d4a81abf85f5af06602a9ef055c159bf9ec05cb2b8a442b49"]'
#   log[0] address 0xfffffffffffffffffffffffffffffffffffffffe data 92670043e12
#   log[1] address 0x3600000000000000000000000000000000000000 data 92670043

# a plain value transfer to an EOA also emits the EIP-7708 log
call eth_getTransactionReceipt '["0x305693964cee8983d60a5cf8fa4d2dd0b14993b66e974ef5574694fe16a2ec08"]'

# header: extraData IS the next base fee; parentBeaconBlockRoot IS the parent hash
call eth_getBlockByNumber '["0x1c2b665",false]'
#   extraData 0x00000004a817c800 == baseFeePerGas 0x4a817c800 (20 gwei)
#   parentBeaconBlockRoot == parentHash;  gasLimit 0x1c9c380;  withdrawals []

# the gas limit really does come out of ProtocolConfig's storage
call eth_getStorageAt '["0x3600000000000000000000000000000000000001",
  "0x668f09ce856848ead6cb1ddee963f15ef833cea8958030868f867aec84385203","0x1c2b665"]'  # -> 0x1c9c380
call eth_getStorageAt '["0x3600000000000000000000000000000000000001",
  "0x360894a13ba1a3210667c828492db98dca3e2076cc3735a920a3ca505d382bbc","0x1c2b665"]'  # ERC-1967 impl

call eth_feeHistory '["0x4","0x1c2b665",[10,50]]'
call eth_gasPrice '[]'

# precompiles carry 0xef on mainnet; Ethereum's carry nothing
for a in 1800000000000000000000000000000000000000 1800000000000000000000000000000000000001 \
         1800000000000000000000000000000000000002 1800000000000000000000000000000000000003 \
         1800000000000000000000000000000000000004; do
  call eth_getCode "[\"0x$a\",\"$B\"]"; done                 # all -> 0xef
call eth_getCode '["0x0000000000000000000000000000000000000001","0x1c2b665"]'   # -> 0x
call eth_getCode '["0x0000000000000000000000000000000000000100","0x1c2b665"]'   # -> 0x
call eth_call '[{"to":"0x00000000000000000000000000000000000face8",
                 "data":"0x0000000000000000000000001800000000000000000000000000000000000000"},
                "0x1c2b665",{"0x00000000000000000000000000000000000face8":{"code":"0x5f353b5f5260205ff3"}}]'
#   EXTCODESIZE(NativeCoinAuthority) -> 1

# the precompiles answer
call eth_call '[{"to":"0x1800000000000000000000000000000000000001",
  "data":"0x8e204c430000000000000000000000000000000000000000000000000000000000000000"},"0x1c2b665"]'  # isBlocklisted(0x0) -> false
call eth_call '[{"to":"0x1800000000000000000000000000000000000002",
  "data":"0x805108150000000000000000000000000000000000000000000000000000000001c2b664"},"0x1c2b665"]' # getGasValues(parent)
call eth_call '[{"to":"0x1800000000000000000000000000000000000004","data":"0x"},"0x1c2b665"]'
#   -> revert "Input too short"  (PQ precompile is present)

# Zero7 and Zero8 activate at block 20156410 (0x1338ffa)
call eth_call '[{"to":"0x1800000000000000000000000000000000000003","data":"0x"},"0x1338ff9"]'  # OpcodeNotFound
call eth_call '[{"to":"0x1800000000000000000000000000000000000003","data":"0x"},"0x1338ffa"]'  # unauthorized caller

# Zero8: SELFDESTRUCT to a target warmed earlier in the transaction, with 5100 gas
A=0x00000000000000000000000000000000000000aa
BB=00000000000000000000000000000000000000bb
T=00000000000000000000000000000000000000cc
W=0x73${T}31505f5f5f5f5f73${BB}6113ecf15f5260205ff3
O="{\"$A\":{\"code\":\"$W\"},\"0x$BB\":{\"code\":\"0x73${T}ff\",\"balance\":\"0x1\"},\"0x$T\":{\"balance\":\"0x1\"}}"
call eth_call "[{\"to\":\"$A\",\"gas\":\"0x7a120\"},\"0x1338ff9\",$O]"   # -> 0 (child ran out of gas)
call eth_call "[{\"to\":\"$A\",\"gas\":\"0x7a120\"},\"0x1338ffa\",$O]"   # -> 1 (child succeeded)

# Zero8: a rejected DELEGATECALL pays the 200-gas early-revert penalty. The wrapper copies
# calldata, DELEGATECALLs 0x1800…0002 and returns (success, gas spent around the call).
D=0x00000000000000000000000000000000000c0de1
DC=0x3660006000375a60006000366000731800000000000000000000000000000000000002620186a0f45a820360205260005260406000f3
SG=$(cast calldata 'storeGasValues(uint64,(uint64,uint64,uint64))' 1 '(1,2,3)')
O="{\"$D\":{\"code\":\"$DC\"}}"
call eth_call "[{\"from\":\"0xfffffffffffffffffffffffffffffffffffffffe\",\"to\":\"$D\",\"data\":\"$SG\",\"gas\":\"0x1e8480\"},\"0x1338ff9\",$O]"  # -> (0, 0xa3b)
call eth_call "[{\"from\":\"0xfffffffffffffffffffffffffffffffffffffffe\",\"to\":\"$D\",\"data\":\"$SG\",\"gas\":\"0x1e8480\"},\"0x1338ffa\",$O]"  # -> (0, 0xb03)

# Zero8: a fee credited to a beneficiary that self-destructed in the tx is rejected.
# The factory CREATEs a child running PUSH1 0 SELFDESTRUCT; the coinbase is that child.
F=0x00000000000000000000000000000000000fac01
FC=0x626000ff6000526003601d6000f060005260206000f3
CH=$(cast compute-address $F --nonce 1 | awk '{print $NF}')
O="{\"$F\":{\"code\":\"$FC\",\"nonce\":\"0x1\"}}"
call eth_call "[{\"to\":\"$F\",\"gas\":\"0x1e8480\"},\"0x1338ff9\",$O,{\"coinbase\":\"$CH\"}]"  # -> child address
call eth_call "[{\"to\":\"$F\",\"gas\":\"0x1e8480\"},\"0x1338ffa\",$O,{\"coinbase\":\"$CH\"}]"  # -> Cannot increase the balance of selfdestructed account

# Osaka is live: P256VERIFY answers with EIP-7951 semantics; KZG present despite no blobs
call eth_call '[{"to":"0x0000000000000000000000000000000000000100","data":"0x'$(printf '00%.0s' {1..160})'"},"0x1c2b665"]'  # -> 0x
call eth_call '[{"to":"0x000000000000000000000000000000000000000a","data":"0x'$(printf '00%.0s' {1..192})'"},"0x1c2b665"]'  # -> PrecompileError

call eth_getCode '["0x522fAf9A91c41c443c66765030741e4AaCe147D0","0x1c2b665"]'   # Multicall3From — 3180 bytes
call eth_getCode '["0x5294E9927c3306DcBaDb03fe70b92e01cCede505","0x1c2b665"]'   # Memo — 1228 bytes
call eth_getCode '["0x3600000000000000000000000000000000000004","0x1c2b665"]'   # Denylist — 1494 bytes

# 4788 dead, 2935 alive, 7002/7251 absent
call eth_getCode '["0x000F3df6D732807Ef1319fB7B8bB8522d0Beac02","0x1c2b665"]'   # -> 0x
call eth_getCode '["0x0000F90827F1C53a10cb7A02335B175320002935","0x1c2b665"]'   # -> standard runtime
call eth_getCode '["0x00000961Ef480Eb55e80D19ad83579A64c007002","0x1c2b665"]'   # -> 0x
call eth_getCode '["0x0000BBdDc7CE488642fb579F8B00f3a590007251","0x1c2b665"]'   # -> 0x

# Zero9 (mainnet 2026-12-15 15:00 UTC); testnet first Zero9 block 76096618
T=https://rpc.testnet.arc.io
ED=$(cast calldata 'verifyEd25519(bytes,bytes,bytes)' \
  0xd75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a 0x \
  0xe5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e065224901555fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b)
cast call 0x1800000000000000000000000000000000000006 $ED --rpc-url $T --block 76096617   # StackUnderflow
cast call 0x1800000000000000000000000000000000000006 $ED --rpc-url $T --block 76096618   # true
cast call 0x1800000000000000000000000000000000000006 $ED --rpc-url $RPC --block 36507325 # OpcodeNotFound
cast call 0x1800000000000000000000000000000000000006 $ED --rpc-url $RPC --block 36507326 # true (mainnet Zero9)
PQ=$(cast calldata 'verifySlhDsaSha2128s(bytes,bytes,bytes)' 0x$(printf '11%.0s' $(seq 31)) 0x 0x22)
cast call 0x1800000000000000000000000000000000000004 $PQ --gas-limit 30000 --rpc-url $T --block 76096617  # out of gas
cast call 0x1800000000000000000000000000000000000004 $PQ --gas-limit 30000 --rpc-url $T --block 76096618  # Invalid verifying key length

# tx type census: 29537844..29537893 -> 209 txs, {0x0: 61, 0x2: 148}
for n in 1c2b65c 1c2b65d 1c2b65e 1c2b65f; do call eth_getBlockByNumber "[\"0x$n\",true]"; done
```
