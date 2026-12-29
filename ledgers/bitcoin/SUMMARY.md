# Bitcoin

Pinned: Bitcoin Core `v32.2` at `361336edc54e2215eb48f2f0bbd8974327817145`
(released 2026-12-29). A ledger row: post-quantum axes only.

## Findings

**The format is already ready for a post-quantum signature.** Taproot shipped three
soft-fork hooks, and any one of them can carry a new scheme without a new transaction
format:

- In tapscript, a public key that is not 32 bytes is an unknown key type, and its check
  passes (`EvalChecksigTapscript`).
- Witness versions 2 to 16 are anyone-can-spend until defined (`VerifyWitnessProgram`).
- `OP_SUCCESSx` opcodes make a script succeed until defined (`IsOpSuccess`).

So `tx_format` is `scheme-field`, not `fixed`. A 2.4–3.3 KB ML-DSA signature fits in the
witness.

**The hard problem is the coins whose keys are already public.** No consensus rule
disables a key (`classical_key: permanent`), and an output cannot be re-keyed, only spent
(`address_remap: new-address`). Exposure depends on the output type (`key_exposure: mixed`):

- **At rest:** P2PK and P2TR keys are on chain while the coins sit. Taproot's output *is*
  its key.
- **On spend:** P2PKH, P2WPKH, P2SH and P2WSH reveal the key only when spent, and only a
  reused address leaves other coins exposed.

BIP-361 puts the at-rest and reused total above 34% of all bitcoin.

**The protocol below the accounts has almost nothing to migrate.**

- Consensus is proof of work over SHA-256d: `none`.
- No admin key remains: `control: none`. The alert key was retired in 2016.
- The one classical layer is the network. BIP-324's v2 transport agrees its keys by ECDH
  over secp256k1, so recorded traffic is readable later. It is unauthenticated, and v1
  plaintext is still accepted.

## Proposals (none scheduled)

| Proposal | What it does | Stage |
|---|---|---|
| BIP-360 P2MR | Taproot without the key path: new outputs hide their keys at rest | Draft |
| BIP-361 Legacy Signature Sunset | stops sending to vulnerable outputs, then gates ECDSA/Schnorr spends five years on | Draft |
| P2MR ML-DSA-65 (bips #2398) | FIPS 204 signatures in a P2MR leaf | open PR |
| BIP-363 SHRINCS (bips #2407) | hash-based, semi-stateful signature scheme | open PR |
| BIP-362 (bips #2294) | exposure classification for existing outputs, no consensus change | open PR |

## Re-verify

```
tools/clone.sh bitcoin
tools/verify.py bitcoin
```
