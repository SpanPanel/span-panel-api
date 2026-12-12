# panelbench_startup_stream.json

Every publish PanelBench makes when it starts a panel, in the order it makes them: 760 messages, each a `topic` and a `payload`, all published retained. PanelBench 2.9.1 (commit `e7c2ee7`) with `ebus-panel-sim` 0.11.0 and `ebus-sdk` 0.22.0 started
`configs/ref_MAIN_32_TANDEMS.yaml`, whose serials are synthetic (`sim-32t-tandems-001`). The recording went through PanelBench's own `start_clone(engine, transport=…)` with a transport that appended each publish, then two `publish_tick`s.

- **Messages 0 to 284** are the tree being announced, and nothing else: `$state` and `$description` only. `ebus_sdk.Device` publishes `init`, an empty `$description` and `ready` when it is constructed, and a child cycles its parent through `init`, a
  `$description` and `ready` once per child added. So the root is `ready`, with nothing it declares left undescribed, at message 2, when its description declares no node and no child.
- **Messages 285 to 759** are the two ticks' values. The root's `info/model` is message 688 and the last device identity value (the inverter's `info/vendor-name`) message 727.

On the wire the announcement is one burst. Received live through mosquitto 2.1.4 by a subscriber attached before the panel started, each structural message followed the one before within 12 ms (most within 1 ms), and the 285 took 70 to 90 ms.

A broker that holds these retained replays them to a new subscriber one topic-tree subtree at a time, in the order each topic level was first created: a pre-order walk of the topic tree, each topic carrying its last payload. Publishing this stream retained
to mosquitto 2.1.4 and recording a fresh `ebus/5/#` subscriber gave exactly that walk, 507 messages, the MID's subtree last and its identity values after its `$description`. `tests/reference_payloads/startup_stream.py` derives the replay that way, and pins
this file's SHA-256.

It is never edited here. A new recording replaces it whole, with this note and the pin updated.
