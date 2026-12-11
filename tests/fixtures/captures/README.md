# Reference captures

Masked captures of real panels on firmware `spanos3/r202633` to `spanos3/r202645`; each capture's own tree records the release it was taken on. Every `*-tree-v1.json` here is byte-identical to the file of the same name under
`src/ebus_panel_sim/reference_captures/` in [electrification-bus/distribution-enclosure-simulator](https://github.com/electrification-bus/distribution-enclosure-simulator) at tag `v0.11.0` (commit `aef75165055ae9b6450a00acaf48a7d80d2926e9`), and is
distributed under that repository's MIT license. `LICENSE` here is that repository's `LICENSE` at the same commit, copied byte for byte.

**Never regenerated in-test, and never edited here.** No emitter release produces these files, so unlike the payloads under `tests/reference_payloads/` there is nothing to regenerate them from. `SHA256SUMS` pins every byte of the captures and of `LICENSE`,
and `tests/test_captures_unchanged.py` fails on a copy that differs from its pin, on a capture without a pin, on a pin without a file, and on any other file in this directory. The same check by hand: `shasum -a 256 -c SHA256SUMS`, run here.

**Format.** The emitter's `tree-v1`: per device, the parsed `$description` and the retained values split into `properties` and `numeric_properties`, every value the wire string as published. Identifiers, names, addresses and serial numbers are masked
upstream and are kept exactly as masked.

**Reading them.** `tests/reference_payloads/captures.py` parses a capture into a `CaptureTree`, replays it through the schema-1 adapter, and offers selectors by what a tree declares. Tests over the captures are properties over `CAPTURES`: they read the
values they expect from the capture they replay, and name no capture, device id or value.

**Following upstream.** Copy each capture from the new tag with `git show <tag>:src/ebus_panel_sim/reference_captures/<file>`, and `LICENSE` with `git show <tag>:LICENSE`, check each with `git hash-object` against `git rev-parse` of the same path, update
`SHA256SUMS` and the tag and commit above, and expect the capture tests to show what changed.
